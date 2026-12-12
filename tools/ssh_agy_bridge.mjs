#!/usr/bin/env node
/**
 * Remote SSH AGY CLI -> Local Antigravity Pet telemetry bridge.
 *
 * Zero-dependency Node.js watcher meant to run on a remote SSH host where you
 * use `agy` (antigravity-cli). Forward port 18926 back to your local machine:
 *
 *   ssh -R 18926:127.0.0.1:18926 user@remote-host
 *
 * Then on the remote host:
 *
 *   node ssh_agy_bridge.mjs
 *
 * Options / environment variables:
 *   --url <url>        AGY_PET_BRIDGE_URL   (default: http://127.0.0.1:18926/api/v1/telemetry)
 *   --token <secret>   AGY_PET_BRIDGE_TOKEN (optional shared secret)
 *   --host <label>     AGY_PET_HOST_LABEL   (default: os.hostname())
 *   --interval <ms>    Poll interval in ms  (default: 2000)
 *   --root <dir>       Custom .gemini/antigravity-cli path (repeatable)
 *   --once             Collect and push once, then exit
 */

import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs';
import { homedir, hostname } from 'node:os';
import { join } from 'node:path';

const RUNNING_STATUS = 'CASCADE_RUN_STATUS_RUNNING';
const RUNNING_GRACE_MS = 120_000;
const HOOK_RUNNING_GRACE_MS = 20_000;

function parseArgs(argv) {
  const opts = {
    url: process.env.AGY_PET_BRIDGE_URL || 'http://127.0.0.1:18926/api/v1/telemetry',
    token: process.env.AGY_PET_BRIDGE_TOKEN || '',
    host: process.env.AGY_PET_HOST_LABEL || hostname(),
    intervalMs: 2000,
    roots: [],
    once: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--once') opts.once = true;
    else if (a === '--url' && argv[i + 1]) opts.url = argv[++i];
    else if (a === '--token' && argv[i + 1]) opts.token = argv[++i];
    else if (a === '--host' && argv[i + 1]) opts.host = argv[++i];
    else if (a === '--interval' && argv[i + 1]) opts.intervalMs = Math.max(500, Number(argv[++i]) || 2000);
    else if (a === '--root' && argv[i + 1]) opts.roots.push(argv[++i]);
  }
  if (opts.roots.length === 0) {
    const gemini = join(homedir(), '.gemini');
    for (const name of ['antigravity-cli', 'antigravity', 'antigravity-ide']) {
      const candidate = join(gemini, name);
      if (existsSync(join(candidate, 'brain')) || existsSync(join(candidate, 'sidecar_data'))) {
        opts.roots.push(candidate);
      }
    }
  }
  return opts;
}

function cleanTitle(raw) {
  let s = String(raw || '').trim();
  const m = s.match(/<USER_REQUEST>([\s\S]*?)<\/USER_REQUEST>/i);
  if (m) s = m[1].trim();
  s = s.replace(/\s+/g, ' ').trim();
  return s.slice(0, 80);
}

function parseIsoMs(raw) {
  if (!raw || typeof raw !== 'string') return 0;
  const trimmed = raw.replace(/(\.\d{3})\d+/, '$1');
  const ms = Date.parse(trimmed);
  return Number.isFinite(ms) ? ms : 0;
}

function toInt(val) {
  const n = Number(val);
  return Number.isFinite(n) && n > 0 ? Math.round(n) : 0;
}

function readActiveHook(root) {
  const p = join(root, 'sidecar_data', 'agy-pet', 'active_session.json');
  try {
    const st = statSync(p);
    const data = JSON.parse(readFileSync(p, 'utf8'));
    if (!data || typeof data !== 'object' || !data.conversationId) return null;
    const updatedMs = toInt(data.updatedMs) || Math.round(st.mtimeMs);
    if (Date.now() - updatedMs > 7200_000) return null;
    return { ...data, updatedMs };
  } catch {
    return null;
  }
}

function summarizeTranscript(cid, transcriptPath, mtimeMs, hook, host) {
  let text = '';
  try {
    text = readFileSync(transcriptPath, 'utf8');
  } catch {
    return null;
  }
  const lines = text.split(/\r?\n/);
  const records = [];
  for (const line of lines) {
    const t = line.trim();
    if (!t) continue;
    try {
      const obj = JSON.parse(t);
      if (obj && typeof obj === 'object') records.push(obj);
    } catch {
      // ignore malformed line
    }
  }
  if (records.length === 0) return null;

  // Skip pure system subagent transcripts.
  if (
    records[0].source === 'SYSTEM' &&
    records[0].type === 'SYSTEM_MESSAGE' &&
    !records.slice(0, 20).some((r) => r.source === 'USER_EXPLICIT')
  ) {
    return null;
  }

  let title = '';
  let currentModel = '';
  let inputSum = 0;
  let cacheSum = 0;
  let outputSum = 0;
  let latestContext = 0;
  let latestDecodeTps = null;
  let decodeOut = 0;
  let decodeSec = 0;
  let lastToolName = '';
  let lastCreatedMs = 0;

  for (const r of records) {
    if (!title && r.type === 'USER_INPUT' && r.content) {
      title = cleanTitle(r.content);
    }
    if (!currentModel && r.type === 'PLANNER_RESPONSE' && r.model) {
      currentModel = String(r.model);
    }
  }

  for (let i = 0; i < records.length; i++) {
    const r = records[i];
    const created = parseIsoMs(r.created_at);
    if (created > lastCreatedMs) lastCreatedMs = created;
    if (r.type !== 'PLANNER_RESPONSE') continue;
    if (r.model) currentModel = String(r.model);

    const calls = Array.isArray(r.tool_calls) ? r.tool_calls.filter((c) => c && c.name) : [];
    lastToolName = calls.length ? String(calls[calls.length - 1].name) : '';

    const inp = toInt(r.input_tokens);
    const cache = toInt(r.cache_read_tokens);
    const out = toInt(r.output_tokens);
    if (inp + cache + out === 0) continue;
    const think = toInt(r.thinking_tokens || r.thinkingOutputTokens);
    const resp =
      'response_tokens' in r
        ? toInt(r.response_tokens)
        : 'responseOutputTokens' in r
          ? toInt(r.responseOutputTokens)
          : Math.max(0, out - think);

    inputSum += inp;
    cacheSum += cache;
    outputSum += out;
    latestContext = inp + cache + resp;

    if (created && i + 1 < records.length) {
      const nxt = parseIsoMs(records[i + 1].created_at);
      const sec = nxt > created ? (nxt - created) / 1000 : 0;
      if (sec >= 0.5 && sec < 300 && out > 0) {
        const rate = out / sec;
        latestDecodeTps = rate;
        decodeOut += out;
        decodeSec += sec;
      }
    }
  }

  const now = Date.now();
  const lastRec = records[records.length - 1];
  const hookMatches = hook && hook.conversationId === cid;
  const hookMs = hookMatches ? toInt(hook.updatedMs) : 0;
  const updatedMs = Math.max(Math.round(mtimeMs), lastCreatedMs, hookMs);

  let status = 'IDLE';
  const fresh = now - mtimeMs <= RUNNING_GRACE_MS;
  if (fresh && lastRec) {
    const rType = String(lastRec.type || '');
    const rStatus = String(lastRec.status || '').toUpperCase();
    const hasTools = Array.isArray(lastRec.tool_calls) && lastRec.tool_calls.length > 0;
    if (
      rStatus === 'RUNNING' ||
      rStatus === 'PENDING' ||
      rStatus === 'IN_PROGRESS' ||
      rType === 'USER_INPUT' ||
      rType === 'GENERIC' ||
      (rType === 'PLANNER_RESPONSE' && hasTools)
    ) {
      status = RUNNING_STATUS;
    }
  }
  if (
    status !== RUNNING_STATUS &&
    hookMatches &&
    hook.hookEventName === 'PreInvocation' &&
    now - hookMs <= HOOK_RUNNING_GRACE_MS &&
    hookMs >= mtimeMs - 1000
  ) {
    status = RUNNING_STATUS;
  }

  const promptSum = inputSum + cacheSum;
  const cacheHitRatePct = promptSum > 0 ? (cacheSum / promptSum) * 100 : 0;
  const modelName = currentModel || (hookMatches && hook.modelName ? String(hook.modelName) : '');

  return {
    conversationId: cid,
    host,
    title: title || (hookMatches ? cleanTitle(hook.lastUserInput) : '') || `会话 ${cid.slice(0, 8)}`,
    status,
    modelName,
    lastStepModelLabel: modelName,
    latestDecodeTokPerSec: latestDecodeTps,
    avgDecodeTokPerSec: decodeSec > 0 ? decodeOut / decodeSec : null,
    cacheHitRatePct,
    contextUsedTokens: latestContext,
    cumulativeTotalTokens: inputSum + cacheSum + outputSum,
    latestToolName: status === RUNNING_STATUS ? lastToolName : '',
    updatedMs,
  };
}

function collectSessions(opts) {
  const sessions = [];
  const seen = new Set();

  for (const root of opts.roots) {
    const hook = readActiveHook(root);
    const brain = join(root, 'brain');
    if (existsSync(brain)) {
      const files = [];
      try {
        for (const entry of readdirSync(brain)) {
          const p = join(brain, entry, '.system_generated', 'logs', 'transcript.jsonl');
          try {
            const st = statSync(p);
            files.push({ cid: entry, path: p, mtimeMs: st.mtimeMs });
          } catch {
            // no transcript
          }
        }
      } catch {
        // unreadable brain dir
      }
      files.sort((a, b) => b.mtimeMs - a.mtimeMs);
      for (const f of files.slice(0, 6)) {
        if (seen.has(f.cid)) continue;
        const rec = summarizeTranscript(f.cid, f.path, f.mtimeMs, hook, opts.host);
        if (rec) {
          seen.add(f.cid);
          sessions.push(rec);
        }
      }
    }
    if (hook && !seen.has(hook.conversationId)) {
      const isPre = hook.hookEventName === 'PreInvocation' && Date.now() - hook.updatedMs <= HOOK_RUNNING_GRACE_MS;
      seen.add(hook.conversationId);
      sessions.push({
        conversationId: hook.conversationId,
        host: opts.host,
        title: cleanTitle(hook.lastUserInput) || '新对话',
        status: isPre ? RUNNING_STATUS : 'IDLE',
        modelName: String(hook.modelName || ''),
        contextUsedTokens: 0,
        cumulativeTotalTokens: 0,
        updatedMs: hook.updatedMs,
      });
    }
  }

  sessions.sort((a, b) => {
    const ra = a.status === RUNNING_STATUS ? 1 : 0;
    const rb = b.status === RUNNING_STATUS ? 1 : 0;
    if (ra !== rb) return rb - ra;
    return (b.updatedMs || 0) - (a.updatedMs || 0);
  });
  return sessions.slice(0, 8);
}

async function pushOnce(opts) {
  const sessions = collectSessions(opts);
  if (sessions.length === 0) return { ok: true, skipped: true };
  const headers = { 'Content-Type': 'application/json' };
  if (opts.token) headers['X-Agy-Pet-Token'] = opts.token;
  const res = await fetch(opts.url, {
    method: 'POST',
    headers,
    body: JSON.stringify({ host: opts.host, sessions }),
    signal: AbortSignal.timeout(2500),
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}`);
  }
  return await res.json();
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.once) {
    const out = await pushOnce(opts);
    process.stdout.write(`${JSON.stringify(out)}\n`);
    return;
  }
  let consecutiveErrors = 0;
  process.stderr.write(
    `[ssh-agy-bridge] watching ${opts.roots.join(', ') || '(none)'} -> ${opts.url} (host=${opts.host})\n`
  );
  // eslint-disable-next-line no-constant-condition
  while (true) {
    try {
      await pushOnce(opts);
      if (consecutiveErrors > 0) {
        process.stderr.write('[ssh-agy-bridge] reconnected to local pet bridge\n');
        consecutiveErrors = 0;
      }
    } catch (err) {
      consecutiveErrors++;
      if (consecutiveErrors === 1 || consecutiveErrors % 30 === 0) {
        process.stderr.write(`[ssh-agy-bridge] push failed (${consecutiveErrors}): ${err.message}\n`);
      }
    }
    await new Promise((r) => setTimeout(r, opts.intervalMs));
  }
}

await main();
