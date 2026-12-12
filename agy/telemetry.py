"""Read-only Antigravity token telemetry shared by the HUD bar and Token Meter.

Data sources, best first:

1. The local Antigravity language server (Connect JSON RPC).  The endpoint and
   its per-launch CSRF token are discovered from the user's own
   ``language_server`` process; nothing leaves 127.0.0.1.
2. ``hud_live.json`` written by the token-meter sidecar when it was updated
   within the last few seconds.
3. ``<appData>/brain/<conversation>/.system_generated/logs/transcript.jsonl``
   offline logs (no quota, approximate speed).

Everything in this module is plain Python so it can run on a worker thread and
be unit tested without Qt.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .ledger import UsageLedger, hash_account_id
from .milestone import (
    MilestoneEvent,
    extract_milestone_from_rpc_steps,
    milestone_from_dict,
    read_latest_milestone_from_transcript,
)

LS_SERVICE = "exa.language_server_pb.LanguageServerService"
HUD_LIVE_MAX_AGE_SECONDS = 15.0
PET_METER_MAX_AGE_SECONDS = 90.0
ACTIVE_HOOK_MAX_AGE_SECONDS = 7200.0
CLI_RUNNING_GRACE_MS = 120_000
CLI_HOOK_RUNNING_GRACE_MS = 20_000
RUNNING_STATUS = "CASCADE_RUN_STATUS_RUNNING"
_SPAWNED_SUBAGENT_RE = re.compile(
    r'Created the following subagent:\s*\{\s*"conversationId"\s*:\s*"([0-9a-f\-]{36})"',
    re.I,
)


# --------------------------------------------------------------------------
# data model
# --------------------------------------------------------------------------


DEFAULT_CONTEXT_LIMIT = 524_288  # 512k: Antigravity's default context window


@dataclass
class StepUsage:
    model_id: str
    model_label: str
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    response_tokens: int = 0
    created_ms: int = 0
    ttft_ms: float | None = None
    decode_tps: float | None = None
    e2e_tps: float | None = None
    duration_ms: float | None = None
    tool_calls: tuple[str, ...] = ()

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.output_tokens

    @property
    def context_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.response_tokens


@dataclass
class ConversationUsage:
    conversation_id: str
    title: str
    status: str = "CASCADE_RUN_STATUS_IDLE"
    last_modified_ms: int = 0
    is_subagent: bool = False
    account_id: str = ""
    steps: list[StepUsage] = field(default_factory=list)

    @property
    def running(self) -> bool:
        return RUNNING_STATUS in (self.status or "")


@dataclass
class QuotaWindow:
    kind: str  # "5h", "week" or "" (unknown window)
    name: str
    remaining_pct: float | None
    reset_time: str | None
    group: str = ""  # e.g. "Gemini Models" / "Claude and GPT models"


_FIVE_HOUR = re.compile(r"(?<!\d)5\s*h(?:ours?|rs?)?(?![a-z])|(?<!\d)5[-_ ]?hours?|five[-_ ]?hours?|PT5H|(?<!\d)18000s?(?!\d)|(?<!\d)5\s*小时", re.I)
_WEEK = re.compile(r"week|(?<!\d)7\s*d(?:ays?)?(?![a-z])|(?<!\d)7[-_ ]?days?|seven[-_ ]?days?|P7D|P1W|(?<!\d)604800s?(?!\d)|周|(?<!\d)7\s*天|七天", re.I)


def classify_window(*texts: str) -> str:
    joined = " ".join(t for t in texts if t)
    if _FIVE_HOUR.search(joined):
        return "5h"
    if _WEEK.search(joined):
        return "week"
    return ""


def parse_quota_buckets(raw: object) -> list[QuotaWindow]:
    out: list[QuotaWindow] = []
    for bucket in raw if isinstance(raw, list) else []:
        if not isinstance(bucket, dict) or bucket.get("disabled"):
            continue
        pct = bucket.get("remainingPct")
        out.append(
            QuotaWindow(
                kind=classify_window(str(bucket.get("window") or ""), str(bucket.get("name") or ""), str(bucket.get("description") or "")),
                name=str(bucket.get("name") or bucket.get("window") or ""),
                remaining_pct=float(pct) if isinstance(pct, (int, float)) else None,
                reset_time=bucket.get("resetTime") or None,
                group=str(bucket.get("group") or ""),
            )
        )
    return out


_THIRD_PARTY = ("claude", "gpt", "oss", "opus", "sonnet")


def _group_has_model(group: str, model_label: str) -> bool:
    """Does quota group ``group`` (its display name) cover ``model_label``?"""
    group, label = (group or "").lower(), (model_label or "").lower()
    if not group or not label:
        return False
    third_party = any(word in label for word in _THIRD_PARTY)
    if third_party:
        return any(word in group for word in ("claude", "gpt"))
    return "gemini" in group


@dataclass(frozen=True)
class SubagentInfo:
    conversation_id: str
    parent_conversation_id: str = ""
    title: str = ""
    model_label: str = ""
    form_id: str = ""


@dataclass
class LiveSnapshot:
    source: str
    conversation_id: str = ""
    title: str = ""
    status: str = ""
    selected_model_label: str = ""
    last_step_model_label: str = ""
    latest_decode_tps: float | None = None
    latest_e2e_tps: float | None = None
    latest_ttft_ms: float | None = None
    avg_decode_tps: float | None = None
    quota_remaining_pct: float | None = None
    quota_reset_time: str | None = None
    cache_hit_pct: float = 0.0
    context_used_tokens: int = 0
    context_limit_tokens: int = DEFAULT_CONTEXT_LIMIT
    cumulative_total_tokens: int = 0
    conversations: list[tuple[str, str]] = field(default_factory=list)
    fetched_at: float = field(default_factory=time.time)
    quota_windows: list[QuotaWindow] = field(default_factory=list)
    user_tier_name: str = ""
    account_id: str = ""
    available_update_version: str = ""
    available_update_sha: str = ""
    waiting_for_user: bool = False
    termination_reason: str = ""
    latest_tool_name: str = ""
    latest_tool_category: str = ""
    active_subagents: list[SubagentInfo] = field(default_factory=list)
    running_sessions_count: int = 0
    ai_comment_id: str = ""
    ai_comment_text: str = ""
    ai_comment_trigger: str = ""
    milestone: MilestoneEvent | None = None
    last_activity_ms: int = 0
    host_label: str = ""

    def quota_for(self, kind: str) -> tuple[float | None, str | None]:
        """Remaining % and reset time of the 5-hour (``"5h"``) or weekly window.

        Uses the per-window buckets when Antigravity reports them (the tightest
        bucket of that kind wins).  Otherwise the single per-model quota is
        placed by how far away its reset is: within ~5 h it is the 5-hour
        window, further away it is the weekly one.
        """
        matches = [w for w in self.quota_windows if w.kind == kind and w.remaining_pct is not None]
        # Models are grouped (Gemini / Claude and GPT), each group with its own
        # windows: use the group of the model in use.
        own = [w for w in matches if _group_has_model(w.group, self.model_for_form)]
        matches = own or matches
        if matches:
            tightest = min(matches, key=lambda w: w.remaining_pct)
            return tightest.remaining_pct, tightest.reset_time
        if any(w.kind for w in self.quota_windows) or self.quota_remaining_pct is None:
            return None, None
        target = parse_iso_ms(self.quota_reset_time)
        hours = (target - time.time() * 1000) / 3_600_000 if target else 0.0
        single_kind = "week" if hours > 5.2 else "5h"
        return (self.quota_remaining_pct, self.quota_reset_time) if kind == single_kind else (None, None)

    @property
    def running(self) -> bool:
        return RUNNING_STATUS in (self.status or "") or self.status.upper() == "RUNNING"

    @property
    def context_pct(self) -> float:
        if self.context_limit_tokens <= 0:
            return 0.0
        return self.context_used_tokens / self.context_limit_tokens * 100.0

    @property
    def display_rate(self) -> float | None:
        for value in (self.latest_decode_tps, self.avg_decode_tps):
            if value is not None and value > 0:
                return value
        return None

    @property
    def model_for_form(self) -> str:
        """The model the user is actually talking to right now."""
        if self.running and self.last_step_model_label:
            return self.last_step_model_label
        return self.selected_model_label or self.last_step_model_label


@dataclass
class ModelRow:
    label: str
    steps: int = 0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    response_tokens: int = 0
    avg_decode_tps: float | None = None
    peak_decode_tps: float | None = None
    avg_e2e_tps: float | None = None
    avg_ttft_ms: float | None = None
    share_pct: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.output_tokens

    @property
    def cache_hit_pct(self) -> float:
        prompt = self.input_tokens + self.cache_read_tokens
        return self.cache_read_tokens / prompt * 100.0 if prompt else 0.0


@dataclass
class MeterReport:
    source: str
    models: list[ModelRow]
    conversation_count: int
    active: ConversationUsage | None
    live: LiveSnapshot | None
    generated_at: float = field(default_factory=time.time)
    conversations: list[ConversationUsage] = field(default_factory=list)
    user_tier_name: str = ""
    account_id: str = ""
    available_update_version: str = ""
    accounts: list[tuple[str, str]] = field(default_factory=list)

    @property
    def grand_total(self) -> int:
        return sum(row.total_tokens for row in self.models)


# --------------------------------------------------------------------------
# small parsing helpers
# --------------------------------------------------------------------------


def to_int(value: object) -> int:
    try:
        number = float(value)  # LS sends int64 as strings
    except (TypeError, ValueError):
        return 0
    return int(round(number)) if number > 0 else 0


def parse_iso_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python < 3.11 cannot parse more than 6 fractional digits.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp() * 1000)


def prettify_model(raw: str) -> str:
    if not raw:
        return "未知模型"
    if raw.startswith("MODEL_"):
        if raw.startswith("MODEL_PLACEHOLDER_"):
            return "Model " + raw[len("MODEL_PLACEHOLDER_"):]
        words = raw[len("MODEL_"):].split("_")
        return " ".join(w if any(c.isdigit() for c in w) and len(w) <= 4 else w.capitalize() for w in words)
    if re.fullmatch(r"[a-z0-9.\-]+", raw):
        parts = raw.split("-")
        return " ".join(p.upper() if p in {"gpt", "oss"} else p.capitalize() for p in parts)
    return raw


_UNKNOWN_MODEL_LABELS = {"", "未知模型", "未知模型（离线日志）", "未选择模型", "unknown model"}


def infer_context_limit(*labels: str) -> int:
    """Best guess for the active model when the language server omits the window."""
    target = ""
    for label in labels:
        if isinstance(label, str):
            cleaned = label.strip().lower()
            if cleaned and cleaned not in _UNKNOWN_MODEL_LABELS:
                target = cleaned
                break
    if "claude" in target:
        return 200_000
    if "gpt-oss" in target or "120b" in target:
        return 131_072
    return DEFAULT_CONTEXT_LIMIT


_PBTXT_VIEW_BLOCK = re.compile(r"last_user_view_time\s*:\s*\{([^}]*)\}")
_PBTXT_SECONDS = re.compile(r"\bseconds\s*:\s*(\d+)")
_PBTXT_NANOS = re.compile(r"\bnanos\s*:\s*(\d+)")
_PBTXT_TITLE = re.compile(r'(?:^|\s)title\s*:\s*"((?:[^"\\]|\\.)*)"')


def _decode_pbtxt_string(raw: str) -> str:
    """Decode proto text-format string escapes (octal UTF-8 bytes or C-escapes)."""
    buf = bytearray()
    i = 0
    n = len(raw)
    escapes = {"n": 10, "r": 13, "t": 9, '"': 34, "'": 39, "\\": 92}
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                buf.append(escapes[nxt])
                i += 2
                continue
            if "0" <= nxt <= "7":
                j = i + 1
                while j < min(n, i + 4) and "0" <= raw[j] <= "7":
                    j += 1
                buf.append(int(raw[i + 1:j], 8) & 0xFF)
                i = j
                continue
            if nxt in ("x", "X") and i + 3 < n:
                try:
                    buf.append(int(raw[i + 2:i + 4], 16))
                    i += 4
                    continue
                except ValueError:
                    pass
        buf.extend(ch.encode("utf-8", errors="replace"))
        i += 1
    return buf.decode("utf-8", errors="replace").strip()


def parse_annotation_pbtxt(raw: bytes | str) -> tuple[int, str]:
    """Extract (last_user_view_time_ms, title) from an Antigravity ``.pbtxt``."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    view_ms = 0
    block_match = _PBTXT_VIEW_BLOCK.search(text)
    if block_match:
        block = block_match.group(1)
        sec_match = _PBTXT_SECONDS.search(block)
        if sec_match:
            nanos_match = _PBTXT_NANOS.search(block)
            nanos = int(nanos_match.group(1)) if nanos_match else 0
            view_ms = int(sec_match.group(1)) * 1000 + nanos // 1_000_000
    title_match = _PBTXT_TITLE.search(text)
    title = _decode_pbtxt_string(title_match.group(1)) if title_match else ""
    return view_ms, title


def _normalize_workspace(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    text = urllib.parse.unquote(value.strip())
    if text.lower().startswith("file:///"):
        text = text[8:]
    elif text.lower().startswith("file://"):
        text = text[7:]
    text = text.replace("\\", "/").rstrip("/")
    return text.lower()


def clean_title(text: str) -> str:
    match = re.search(r"<USER_REQUEST>([\s\S]*?)</USER_REQUEST>", text or "", re.I)
    source = match.group(1) if match else re.sub(r"<SYSTEM_MESSAGE>[\s\S]*?</SYSTEM_MESSAGE>", " ", text or "", flags=re.I)
    body = re.sub(r"<[^>]+>", " ", source)
    body = re.sub(r"\s+", " ", body).strip()
    return body[:48] + "…" if len(body) > 48 else body


def format_tokens(value: float) -> str:
    value = float(value or 0)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{value:.0f}"


def format_reset_countdown(iso: str | None, *, now_ms: int | None = None) -> str:
    target = parse_iso_ms(iso)
    if target is None or target <= 0:
        return ""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    minutes = (target - now_ms) / 60_000
    try:
        clock = datetime.fromtimestamp(target / 1000).strftime("%H:%M")
    except (OSError, OverflowError, ValueError):
        return ""
    if minutes <= 0:
        from app.i18n import tr

        return tr("reset.soon")
    rounded = int(minutes + 0.999)
    from app.i18n import tr

    if rounded >= 60:
        return tr("reset.hm", h=rounded // 60, m=rounded % 60, clock=clock)
    return tr("reset.m", m=rounded, clock=clock)


# --------------------------------------------------------------------------
# step parsing
# --------------------------------------------------------------------------


def user_input_title(raw: object) -> str:
    if not isinstance(raw, dict) or raw.get("type") != "CORTEX_STEP_TYPE_USER_INPUT":
        return ""
    user_input = raw.get("userInput") or {}
    items = user_input.get("items") or []
    joined = " ".join(str(item.get("text", "")) for item in items if isinstance(item, dict))
    return clean_title(joined or str(user_input.get("userResponse") or ""))


def parse_rpc_steps(trajectory: dict[str, Any], label_map: dict[str, str] | None = None) -> tuple[list[StepUsage], str]:
    """Parse ``GetCascadeTrajectory().trajectory`` into usage steps and a title."""
    steps: list[StepUsage] = []
    title = ""
    for raw in trajectory.get("steps") or []:
        title = title or user_input_title(raw)
        step = parse_rpc_step(raw, label_map)
        if step is not None:
            steps.append(step)
    return steps, title


def parse_rpc_step(raw: object, label_map: dict[str, str] | None = None) -> StepUsage | None:
    """One raw trajectory step -> usage, or None when it carries no tokens."""
    label_map = label_map or {}
    if True:
        if not isinstance(raw, dict):
            return None
        meta = raw.get("metadata") or {}
        usage = meta.get("modelUsage")
        if not isinstance(usage, dict):
            return None
        input_tokens = to_int(usage.get("inputTokens"))
        cache_tokens = to_int(usage.get("cacheReadTokens") or usage.get("cacheReadInputTokens"))
        output_tokens = to_int(usage.get("outputTokens"))
        if input_tokens + cache_tokens + output_tokens == 0:
            return None
        thinking = to_int(usage.get("thinkingOutputTokens"))
        response = (
            to_int(usage.get("responseOutputTokens"))
            if "responseOutputTokens" in usage
            else max(0, output_tokens - thinking)
        )
        model_id = str(usage.get("model") or meta.get("generatorModel") or "UNKNOWN_MODEL")
        created = parse_iso_ms(meta.get("createdAt"))
        first = parse_iso_ms(meta.get("viewableAt"))
        finished = parse_iso_ms(meta.get("finishedGeneratingAt")) or parse_iso_ms(meta.get("completedAt"))
        e2e_ms = finished - created if created and finished and finished > created else None
        ttft = first - created if created and first and first >= created else None
        decode_ms = finished - first if first and finished and finished - first >= 80 else None
        e2e_tps = output_tokens / (e2e_ms / 1000) if output_tokens and e2e_ms and e2e_ms >= 80 else None
        decode_tps = output_tokens / (decode_ms / 1000) if output_tokens and decode_ms else e2e_tps
        tools = tuple(
            str(call.get("name"))
            for call in ((raw.get("plannerResponse") or {}).get("toolCalls") or [])
            if isinstance(call, dict) and call.get("name")
        )
        return (
            StepUsage(
                model_id=model_id,
                model_label=label_map.get(model_id) or prettify_model(model_id),
                input_tokens=input_tokens,
                cache_read_tokens=cache_tokens,
                output_tokens=output_tokens,
                thinking_tokens=thinking,
                response_tokens=response,
                created_ms=created or 0,
                ttft_ms=ttft,
                decode_tps=decode_tps,
                e2e_tps=e2e_tps,
                duration_ms=float(e2e_ms) if e2e_ms is not None else None,
                tool_calls=tools,
            )
        )


def parse_transcript_lines(
    lines: Iterable[str],
    *,
    default_model: str = "",
    label_map: dict[str, str] | None = None,
) -> tuple[list[StepUsage], str]:
    """Parse an offline ``transcript.jsonl``.

    Only some lines carry ``model``; it is carried forward and, for the leading
    unlabelled lines, backward from the first labelled one.  Speed is estimated
    from the gap to the next log line, so it is a rough end-to-end figure.
    """
    records: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    title = ""
    for obj in records:
        if obj.get("type") == "USER_INPUT" and obj.get("content"):
            title = clean_title(str(obj["content"]))
            break
    first_model = next((str(o["model"]) for o in records if o.get("type") == "PLANNER_RESPONSE" and o.get("model")), default_model)
    current = first_model
    labels = label_map or {}
    steps: list[StepUsage] = []
    for index, obj in enumerate(records):
        if obj.get("type") != "PLANNER_RESPONSE":
            continue
        if obj.get("model"):
            current = str(obj["model"])
        input_tokens = to_int(obj.get("input_tokens"))
        cache_tokens = to_int(obj.get("cache_read_tokens"))
        output_tokens = to_int(obj.get("output_tokens"))
        if input_tokens + cache_tokens + output_tokens == 0:
            continue
        thinking_tokens = to_int(obj.get("thinking_tokens") or obj.get("thinkingOutputTokens"))
        if "response_tokens" in obj:
            response_tokens = to_int(obj.get("response_tokens"))
        elif "responseOutputTokens" in obj:
            response_tokens = to_int(obj.get("responseOutputTokens"))
        else:
            response_tokens = max(0, output_tokens - thinking_tokens)
        created = parse_iso_ms(obj.get("created_at"))
        rate = None
        duration_ms = None
        if created and index + 1 < len(records):
            nxt = parse_iso_ms(records[index + 1].get("created_at"))
            if nxt is not None:
                seconds = (nxt - created) / 1000
                if 0.5 <= seconds < 300:
                    duration_ms = seconds * 1000.0
                    if output_tokens:
                        rate = output_tokens / seconds
        tools = tuple(
            str(call.get("name"))
            for call in (obj.get("tool_calls") or [])
            if isinstance(call, dict) and call.get("name")
        )
        friendly = labels.get(current) if current else None
        steps.append(
            StepUsage(
                model_id=current or "UNKNOWN_MODEL",
                model_label=friendly or (prettify_model(current) if current else "未知模型（离线日志）"),
                input_tokens=input_tokens,
                cache_read_tokens=cache_tokens,
                output_tokens=output_tokens,
                thinking_tokens=thinking_tokens,
                response_tokens=response_tokens,
                created_ms=created or 0,
                decode_tps=rate,
                e2e_tps=rate,
                duration_ms=duration_ms,
                tool_calls=tools,
            )
        )
    return steps, title


# --------------------------------------------------------------------------
# aggregation
# --------------------------------------------------------------------------


def summarize_conversation(
    conversation: ConversationUsage,
    *,
    source: str,
    selected_model_label: str = "",
    quota: tuple[float | None, str | None] = (None, None),
    quota_windows: list[QuotaWindow] | None = None,
    conversations: list[tuple[str, str]] | None = None,
    user_tier_name: str = "",
    account_id: str = "",
) -> LiveSnapshot:
    steps = conversation.steps
    input_sum = sum(s.input_tokens for s in steps)
    cache_sum = sum(s.cache_read_tokens for s in steps)
    output_sum = sum(s.output_tokens for s in steps)
    decode_out = 0.0
    decode_seconds = 0.0
    for step in steps:
        if step.decode_tps and step.output_tokens:
            decode_out += step.output_tokens
            decode_seconds += step.output_tokens / step.decode_tps
    latest = steps[-1] if steps else None
    prompt = input_sum + cache_sum
    last_label = latest.model_label if latest else ""
    limit_labels = (last_label, selected_model_label) if (conversation.running and last_label) else (selected_model_label, last_label)
    return LiveSnapshot(
        source=source,
        conversation_id=conversation.conversation_id,
        title=conversation.title,
        status=conversation.status,
        selected_model_label=selected_model_label or last_label,
        last_step_model_label=last_label,
        latest_decode_tps=latest.decode_tps if latest else None,
        latest_e2e_tps=latest.e2e_tps if latest else None,
        latest_ttft_ms=latest.ttft_ms if latest else None,
        avg_decode_tps=decode_out / decode_seconds if decode_seconds > 0 else None,
        quota_remaining_pct=quota[0],
        quota_reset_time=quota[1],
        quota_windows=list(quota_windows or []),
        cache_hit_pct=cache_sum / prompt * 100.0 if prompt else 0.0,
        context_used_tokens=latest.context_tokens if latest else 0,
        context_limit_tokens=infer_context_limit(*limit_labels),
        cumulative_total_tokens=input_sum + cache_sum + output_sum,
        conversations=list(conversations or []),
        user_tier_name=user_tier_name,
        account_id=account_id or conversation.account_id,
        last_activity_ms=max(conversation.last_modified_ms, latest.created_ms if latest else 0),
    )


def snapshot_from_hud_live(payload: dict[str, Any], *, pinned_id: str = "", source: str = "hud_live") -> LiveSnapshot | None:
    convs = payload.get("conversations") if isinstance(payload.get("conversations"), list) else []
    chosen = None
    if pinned_id:
        chosen = next((c for c in convs if isinstance(c, dict) and c.get("conversationId") == pinned_id), None)
    chosen = chosen or payload.get("active")
    if not isinstance(chosen, dict):
        return None

    def num(key: str) -> float | None:
        value = chosen.get(key)
        return float(value) if isinstance(value, (int, float)) else None

    status = str(chosen.get("status") or "")
    is_running = RUNNING_STATUS in status or status.upper() == "RUNNING"
    selected_label = str(chosen.get("selectedModelLabel") or payload.get("selectedModelLabel") or "")
    last_step_label = str(chosen.get("lastStepModelLabel") or "")
    limit_labels = (last_step_label, selected_label) if is_running else (selected_label, last_step_label)

    raw_subagents = payload.get("activeSubagents") if isinstance(payload.get("activeSubagents"), list) else []
    subagents = [
        SubagentInfo(
            conversation_id=str(item.get("conversationId") or ""),
            parent_conversation_id=str(item.get("parentConversationId") or ""),
            title=str(item.get("title") or ""),
            model_label=str(item.get("modelLabel") or ""),
            form_id=str(item.get("formId") or ""),
        )
        for item in raw_subagents
        if isinstance(item, dict) and item.get("conversationId")
    ]
    ai_raw = payload.get("aiComment") if isinstance(payload.get("aiComment"), dict) else {}
    chosen_cid = str(chosen.get("conversationId") or "")
    raw_milestone = chosen.get("milestone")
    if raw_milestone is None and (not pinned_id or chosen_cid == str(payload.get("activeConversationId") or "")):
        raw_milestone = payload.get("milestone")
    milestone = milestone_from_dict(raw_milestone)

    return LiveSnapshot(
        source=source,
        conversation_id=chosen_cid,
        title=str(chosen.get("title") or ""),
        status=status,
        selected_model_label=selected_label,
        last_step_model_label=last_step_label,
        latest_decode_tps=num("latestDecodeTokPerSec"),
        latest_e2e_tps=num("latestE2eTokPerSec"),
        latest_ttft_ms=num("latestTtftMs"),
        avg_decode_tps=num("avgDecodeTokPerSec"),
        quota_remaining_pct=num("quotaRemainingPct"),
        quota_reset_time=chosen.get("quotaResetTime"),
        cache_hit_pct=num("cacheHitRatePct") or 0.0,
        context_used_tokens=int(num("contextUsedTokens") or 0),
        # Older sidecars always sent a guessed 1M; only trust a reported window.
        context_limit_tokens=(
            int(num("contextLimitTokens") or 0)
            if chosen.get("contextLimitSource") == "ls" and num("contextLimitTokens")
            else infer_context_limit(*limit_labels)
        ),
        cumulative_total_tokens=int(num("cumulativeTotalTokens") or 0),
        quota_windows=parse_quota_buckets(payload.get("quotaBuckets")),
        user_tier_name=str(payload.get("userTierName") or chosen.get("userTierName") or ""),
        account_id=str(payload.get("accountId") or ""),
        available_update_version=str(payload.get("availableUpdateVersion") or ""),
        available_update_sha=str(payload.get("availableUpdateSha") or ""),
        waiting_for_user=bool(chosen.get("waitingForUser") or payload.get("waitingForUser")),
        termination_reason=str(chosen.get("terminationReason") or payload.get("terminationReason") or ""),
        latest_tool_name=str(chosen.get("latestToolName") or payload.get("latestToolName") or ""),
        latest_tool_category=str(chosen.get("latestToolCategory") or payload.get("latestToolCategory") or ""),
        active_subagents=subagents,
        running_sessions_count=int(payload.get("runningSessionsCount") or (1 if is_running else 0)),
        ai_comment_id=str(ai_raw.get("id") or ""),
        ai_comment_text=str(ai_raw.get("text") or ""),
        ai_comment_trigger=str(ai_raw.get("trigger") or ""),
        milestone=milestone,
        last_activity_ms=max(
            to_int(chosen.get("lastUserInputMs")) or (parse_iso_ms(chosen.get("lastUserInputTime")) or 0),
            parse_iso_ms(chosen.get("lastModifiedTime")) or 0,
            to_int(chosen.get("lastUserViewMs")) or (parse_iso_ms(chosen.get("lastUserViewTime")) or 0),
        ),
        conversations=[
            (str(c.get("conversationId")), str(c.get("title") or c.get("conversationId", "")[:8]))
            for c in convs
            if isinstance(c, dict) and c.get("conversationId")
        ],
    )


def build_model_rows(conversations: Iterable[ConversationUsage]) -> list[ModelRow]:
    rows: dict[str, ModelRow] = {}
    decode: dict[str, list[tuple[int, float]]] = {}
    e2e: dict[str, list[tuple[int, float]]] = {}
    ttft: dict[str, list[float]] = {}
    for conversation in conversations:
        for step in conversation.steps:
            row = rows.setdefault(step.model_label, ModelRow(label=step.model_label))
            row.steps += 1
            row.input_tokens += step.input_tokens
            row.cache_read_tokens += step.cache_read_tokens
            row.output_tokens += step.output_tokens
            row.thinking_tokens += step.thinking_tokens
            row.response_tokens += step.response_tokens
            if step.decode_tps and step.output_tokens:
                decode.setdefault(row.label, []).append((step.output_tokens, step.decode_tps))
            if step.e2e_tps and step.output_tokens:
                e2e.setdefault(row.label, []).append((step.output_tokens, step.e2e_tps))
            if step.ttft_ms is not None:
                ttft.setdefault(row.label, []).append(step.ttft_ms)

    def weighted(samples: list[tuple[int, float]]) -> float | None:
        tokens = sum(t for t, _ in samples)
        seconds = sum(t / r for t, r in samples if r > 0)
        return tokens / seconds if seconds > 0 else None

    grand = sum(row.total_tokens for row in rows.values()) or 1
    for label, row in rows.items():
        row.avg_decode_tps = weighted(decode.get(label, []))
        row.peak_decode_tps = max((r for _, r in decode.get(label, [])), default=None)
        row.avg_e2e_tps = weighted(e2e.get(label, []))
        samples = ttft.get(label, [])
        row.avg_ttft_ms = sum(samples) / len(samples) if samples else None
        row.share_pct = row.total_tokens / grand * 100.0
    return sorted(rows.values(), key=lambda r: r.total_tokens, reverse=True)


# --------------------------------------------------------------------------
# language server discovery
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LsEndpoint:
    port: int
    csrf_token: str = field(repr=False)


def _csrf_from_cmdline(cmdline: list[str]) -> str | None:
    for index, arg in enumerate(cmdline):
        if arg.startswith("--csrf_token"):
            if "=" in arg:
                return arg.split("=", 1)[1]
            if index + 1 < len(cmdline):
                return cmdline[index + 1]
    return None


class LanguageServerClient:
    def __init__(self, *, timeout: float = 4.0) -> None:
        self.timeout = timeout
        self.endpoint: LsEndpoint | None = None
        self._next_discovery_at = 0.0

    def rpc(self, method: str, body: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        endpoint = self.endpoint or self.discover()
        if endpoint is None:
            raise ConnectionError("Antigravity 语言服务未运行")
        try:
            return self._post(endpoint, method, body or {}, timeout or self.timeout)
        except (OSError, ValueError, urllib.error.URLError) as error:
            self.endpoint = None
            raise ConnectionError(str(error)) from error

    @staticmethod
    def _post(endpoint: LsEndpoint, method: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{endpoint.port}/{LS_SERVICE}/{method}",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-codeium-csrf-token": endpoint.csrf_token},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    def discover(self) -> LsEndpoint | None:
        now = time.monotonic()
        if now < self._next_discovery_at:
            return None
        self._next_discovery_at = now + 10.0
        try:
            import psutil
        except ImportError:
            return None
        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                if "language_server" not in (proc.info.get("name") or "").lower():
                    continue
                token = _csrf_from_cmdline(proc.info.get("cmdline") or [])
                if not token:
                    continue
                ports = sorted(
                    {c.laddr.port for c in proc.net_connections(kind="tcp") if c.status == psutil.CONN_LISTEN}
                )
            except (psutil.Error, OSError):
                continue
            for port in ports:
                candidate = LsEndpoint(port, token)
                try:
                    reply = self._post(candidate, "GetUserStatus", {}, 1.5)
                except (OSError, ValueError, urllib.error.URLError):
                    continue
                if isinstance(reply, dict) and "userStatus" in reply:
                    self.endpoint = candidate
                    self._next_discovery_at = 0.0
                    return candidate
        return None


# --------------------------------------------------------------------------
# collector
# --------------------------------------------------------------------------


def classify_tool_category(tool_name: str) -> str:
    name = (tool_name or "").lower()
    if not name:
        return ""
    if any(k in name for k in ("run_command", "command_status", "send_command", "terminal", "shell", "bash")):
        return "terminal"
    if any(k in name for k in ("edit", "write", "replace", "create", "delete", "patch")):
        return "edit"
    if any(k in name for k in ("search", "grep", "find", "glob", "web")):
        return "search"
    if any(k in name for k in ("subagent", "swarm", "workflow")):
        return "subagent"
    if any(k in name for k in ("read", "view", "list", "outline")):
        return "read"
    return "tool"


def parse_transcript_activity(
    lines: Iterable[str],
    *,
    mtime_ms: int,
    hook: dict[str, Any] | None = None,
    conversation_id: str = "",
    now_ms: int | None = None,
) -> tuple[str, str, str, int]:
    """Infer live status (RUNNING/IDLE), latest tool name/category, and activity timestamp from a CLI transcript."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    last_record: dict[str, Any] | None = None
    last_tool_name = ""
    last_created_ms = 0
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        last_record = obj
        created = parse_iso_ms(obj.get("created_at")) or 0
        if created > last_created_ms:
            last_created_ms = created
        if obj.get("type") == "PLANNER_RESPONSE":
            calls = [
                str(c.get("name"))
                for c in (obj.get("tool_calls") or [])
                if isinstance(c, dict) and c.get("name")
            ]
            if calls:
                last_tool_name = calls[-1]
            else:
                last_tool_name = ""

    hook_ms = 0
    hook_event = ""
    if hook and (not conversation_id or str(hook.get("conversationId") or "") == conversation_id):
        hook_ms = to_int(hook.get("updatedMs"))
        hook_event = str(hook.get("hookEventName") or "")

    activity_ms = max(mtime_ms, last_created_ms, hook_ms)
    status = "IDLE"
    fresh_transcript = mtime_ms > 0 and (now - mtime_ms) <= CLI_RUNNING_GRACE_MS
    if last_record is not None and fresh_transcript:
        rec_type = str(last_record.get("type") or "")
        rec_status = str(last_record.get("status") or "").upper()
        has_tools = bool(last_record.get("tool_calls"))
        if (
            rec_status in ("RUNNING", "PENDING", "IN_PROGRESS")
            or rec_type in ("USER_INPUT", "GENERIC")
            or (rec_type == "PLANNER_RESPONSE" and has_tools)
        ):
            status = RUNNING_STATUS
    if (
        status != RUNNING_STATUS
        and hook_event == "PreInvocation"
        and hook_ms > 0
        and (now - hook_ms) <= CLI_HOOK_RUNNING_GRACE_MS
        and hook_ms >= mtime_ms - 1000
    ):
        status = RUNNING_STATUS

    tool_name = last_tool_name if status == RUNNING_STATUS else ""
    return status, tool_name, classify_tool_category(tool_name), activity_ms


def default_app_data_root() -> Path:
    return Path.home() / ".gemini" / "antigravity"


def default_extra_app_data_roots(primary: Path | None = None) -> list[Path]:
    """Discover sibling Antigravity data roots (e.g. ``antigravity-cli``, ``antigravity-ide``)."""
    base = (primary or default_app_data_root()).resolve()
    parent = base.parent
    candidates: list[Path] = []
    for name in ("antigravity-cli", "antigravity-ide"):
        path = parent / name
        if path.is_dir():
            candidates.append(path)
    env_extra = os.environ.get("AGY_EXTRA_APP_DATA_DIRS", "").strip()
    if env_extra:
        for chunk in env_extra.split(os.pathsep):
            chunk = chunk.strip()
            if chunk:
                p = Path(chunk).expanduser()
                if p.is_dir():
                    candidates.append(p)
    seen: set[Path] = {base}
    out: list[Path] = []
    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            resolved = cand
        if resolved in seen:
            continue
        if (cand / "brain").is_dir() or (cand / "sidecar_data").is_dir() or (cand / "annotations").is_dir():
            seen.add(resolved)
            out.append(cand)
    return out


@dataclass
class _FocusCandidate:
    cid: str
    title: str
    running: bool
    modified_ms: int
    view_ms: int
    input_ms: int
    project_id: str = ""
    workspaces: set[str] = field(default_factory=set)
    has_project_meta: bool = False


class TelemetryCollector:
    """Combines all sources; call from a worker thread."""

    def __init__(
        self,
        app_data_root: Path | None = None,
        *,
        extra_app_data_roots: Iterable[Path] | None = None,
        remote_store: Any = None,
        ls_client: LanguageServerClient | None = None,
        use_language_server: bool = True,
        ledger_path: Path | None = None,
    ) -> None:
        self.root = Path(app_data_root) if app_data_root else default_app_data_root()
        if extra_app_data_roots is not None:
            self.extra_roots: list[Path] = [Path(p) for p in extra_app_data_roots]
        elif app_data_root is None:
            self.extra_roots = default_extra_app_data_roots(self.root)
        else:
            self.extra_roots = []
        self.remote_store = remote_store
        self.ls = ls_client or LanguageServerClient()
        self.use_language_server = use_language_server
        self.ledger = UsageLedger(ledger_path) if ledger_path else None
        self._labels: dict[str, str] = {}
        self._quotas: dict[str, tuple[float | None, str | None]] = {}
        self._selected_model = ""
        self._user_tier_name = ""
        self._account_id = ""
        self._user_status_at = 0.0
        self._trajectory_cache: dict[str, tuple[str, ConversationUsage]] = {}
        # cid -> (raw step count fetched, parsed step per raw index, title)
        self._raw_steps: dict[str, tuple[int, list[StepUsage | None], str]] = {}
        self.full_fetches = 0
        self.incremental_fetches = 0
        self._transcript_cache: dict[str, tuple[float, ConversationUsage]] = {}
        self._annotation_cache: dict[str, tuple[int, int, str]] = {}
        self._active_session_cache: tuple[int, dict[str, Any] | None] = (-1, None)
        self._extra_active_session_cache: dict[str, tuple[int, dict[str, Any] | None]] = {}
        self._milestone_cache: dict[str, tuple[tuple[int, int, bool], MilestoneEvent | None]] = {}
        self._rpc_milestone_cache: dict[str, MilestoneEvent | None] = {}

    @property
    def hud_live_path(self) -> Path:
        return self.root / "sidecar_data" / "token-meter" / "dashboard" / "data" / "hud_live.json"

    @property
    def pet_live_path(self) -> Path:
        return self.root / "sidecar_data" / "agy-pet" / "pet-bridge" / "data" / "pet_live.json"

    @property
    def pet_meter_path(self) -> Path:
        return self.root / "sidecar_data" / "agy-pet" / "pet-bridge" / "data" / "pet_meter.json"

    @property
    def active_session_path(self) -> Path:
        return self.root / "sidecar_data" / "agy-pet" / "active_session.json"

    @property
    def annotations_dir(self) -> Path:
        return self.root / "annotations"

    @property
    def projects_dir(self) -> Path:
        return self.root.parent / "config" / "projects"

    @property
    def brain_dir(self) -> Path:
        return self.root / "brain"

    # ----- active-session focus helpers ------------------------------------

    def _read_annotation(self, cid: str) -> tuple[int, str]:
        if not cid:
            return 0, ""
        path = self.annotations_dir / f"{cid}.pbtxt"
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return 0, ""
        cached = self._annotation_cache.get(cid)
        if cached and cached[0] == mtime_ns:
            return cached[1], cached[2]
        try:
            view_ms, title = parse_annotation_pbtxt(path.read_bytes())
        except OSError:
            return 0, ""
        self._annotation_cache[cid] = (mtime_ns, view_ms, title)
        return view_ms, title

    def _recent_annotation_ids(self, limit: int = 6) -> list[str]:
        if not self.annotations_dir.is_dir():
            return []
        entries: list[tuple[int, str]] = []
        try:
            with os.scandir(self.annotations_dir) as it:
                for entry in it:
                    if entry.name.endswith(".pbtxt") and entry.is_file():
                        try:
                            entries.append((entry.stat().st_mtime_ns, entry.name[:-6]))
                        except OSError:
                            continue
        except OSError:
            return []
        entries.sort(reverse=True)
        return [cid for _, cid in entries[:limit]]

    def _read_active_session(self, max_age_seconds: float = ACTIVE_HOOK_MAX_AGE_SECONDS) -> dict[str, Any] | None:
        path = self.active_session_path
        try:
            st = path.stat()
        except OSError:
            return None
        cached_mtime, cached_data = self._active_session_cache
        if cached_mtime != st.st_mtime_ns:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            cached_data = raw if isinstance(raw, dict) else None
            self._active_session_cache = (st.st_mtime_ns, cached_data)
        if not cached_data:
            return None
        cid = str(cached_data.get("conversationId") or "").strip()
        if not cid:
            return None
        updated_ms = to_int(cached_data.get("updatedMs")) or int(st.st_mtime * 1000)
        if (time.time() * 1000 - updated_ms) > max_age_seconds * 1000:
            return None
        return {**cached_data, "conversationId": cid, "updatedMs": updated_ms}

    def _latest_project_switch(
        self,
        max_age_seconds: float = ACTIVE_HOOK_MAX_AGE_SECONDS,
    ) -> tuple[int, str, str, set[str]] | None:
        if not self.projects_dir.is_dir():
            return None
        entries: list[tuple[int, Path]] = []
        try:
            with os.scandir(self.projects_dir) as it:
                for entry in it:
                    if entry.name.endswith(".json") and entry.is_file():
                        try:
                            mtime_ns = entry.stat().st_mtime_ns
                        except OSError:
                            continue
                        entries.append((mtime_ns, Path(entry.path)))
        except OSError:
            return None
        if not entries:
            return None
        entries.sort(reverse=True)
        now_ms = time.time() * 1000
        for mtime_ns, path in entries:
            mtime_ms = mtime_ns // 1_000_000
            if (now_ms - mtime_ms) > max_age_seconds * 1000:
                break
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("sidecar"):
                continue
            resources = ((data.get("projectResources") or {}).get("resources")) or []
            workspaces = {
                norm
                for res in resources
                if isinstance(res, dict)
                for norm in (_normalize_workspace(str(res.get("folderUri") or "")),)
                if norm
            }
            if not workspaces:
                continue
            proj_id = str(data.get("id") or path.stem)
            proj_name = str(data.get("name") or "").strip()
            return mtime_ms, proj_id, proj_name, workspaces
        return None

    def _select_focused_candidate(
        self,
        candidates: list[_FocusCandidate],
        *,
        pinned_id: str,
        subagent_parents: dict[str, str] | None = None,
    ) -> tuple[str, str, dict[str, Any] | None]:
        """Choose the active conversation by focus timestamps, hooks, and project switches."""
        if pinned_id and any(c.cid == pinned_id for c in candidates):
            return "existing", pinned_id, None

        hook = self._read_active_session()
        hook_cid = hook["conversationId"] if hook else ""
        hook_ms = hook["updatedMs"] if hook else 0
        if hook and hook_cid:
            parent_cid = (subagent_parents or {}).get(hook_cid, "")
            if parent_cid:
                hook = {**hook, "conversationId": parent_cid, "lastUserInput": ""}
                hook_cid = parent_cid
            elif not any(c.cid == hook_cid for c in candidates):
                transcript = self._transcript_path(hook_cid)
                try:
                    if transcript.is_file():
                        head = transcript.read_text(encoding="utf-8", errors="replace").splitlines()[:20]
                        if self._looks_like_system_subagent(head):
                            hook = None
                            hook_cid = ""
                            hook_ms = 0
                except OSError:
                    pass

        def focus_for(c: _FocusCandidate) -> int:
            return max(c.view_ms, c.input_ms, hook_ms if c.cid == hook_cid else 0)

        max_focus_ms = max((focus_for(c) for c in candidates), default=0)
        proj = self._latest_project_switch()
        proj_ms = proj[0] if proj is not None else 0

        if hook and not any(c.cid == hook_cid for c in candidates) and hook_ms > max_focus_ms and hook_ms >= proj_ms - 2000:
            return "empty_hook", hook_cid, hook

        pool = candidates
        if proj is not None:
            _ms, proj_id, proj_name, proj_workspaces = proj
            if proj_ms > max_focus_ms + 2000:
                matched = [
                    c
                    for c in candidates
                    if (c.project_id and c.project_id == proj_id)
                    or (proj_workspaces and (c.workspaces & proj_workspaces))
                ]
                if matched:
                    pool = matched
                elif any(c.has_project_meta for c in candidates):
                    return "empty_project", f"project:{proj_id}", {"id": proj_id, "name": proj_name}

        if not pool:
            return "existing", "", None
        if any(focus_for(c) > 0 for c in pool):
            chosen = max(pool, key=lambda c: (focus_for(c), c.running, c.modified_ms))
        else:
            chosen = max(pool, key=lambda c: (c.running, c.modified_ms))
        return "existing", chosen.cid, None

    # ----- language server -------------------------------------------------

    def _refresh_user_status(self, max_age: float = 15.0) -> None:
        if time.monotonic() - self._user_status_at < max_age and self._labels:
            return
        data = self.ls.rpc("GetUserStatus")
        user_status = data.get("userStatus") or {}
        user_tier = user_status.get("userTier") or {}
        plan_info = (user_status.get("planStatus") or {}).get("planInfo") or {}
        tier_name = str(user_tier.get("name") or plan_info.get("planName") or "").strip()
        if tier_name:
            self._user_tier_name = tier_name
        acct_id = hash_account_id(str(user_status.get("email") or ""))
        if acct_id:
            self._account_id = acct_id
        cfg = (user_status.get("cascadeModelConfigData")) or {}
        override = (cfg.get("defaultOverrideModelConfig") or {}).get("modelOrAlias") or {}
        self._selected_model = str(override.get("model") or override.get("alias") or self._selected_model)
        for item in cfg.get("clientModelConfigs") or []:
            alias = item.get("modelOrAlias") or {}
            key = alias.get("model") or alias.get("alias")
            if not key:
                continue
            if item.get("label"):
                self._labels[key] = str(item["label"])
            quota = item.get("quotaInfo")
            if isinstance(quota, dict):
                try:
                    pct = max(0.0, min(100.0, float(quota.get("remainingFraction", 0)) * 100.0))
                except (TypeError, ValueError):
                    pct = None
                self._quotas[key] = (pct, quota.get("resetTime"))
        self._user_status_at = time.monotonic()

    def _ls_summaries(self) -> list[tuple[str, dict[str, Any]]]:
        data = self.ls.rpc("GetAllCascadeTrajectories")
        summaries = data.get("trajectorySummaries") or {}
        items = [(cid, s) for cid, s in summaries.items() if isinstance(s, dict)]
        items.sort(
            key=lambda item: (
                RUNNING_STATUS in str(item[1].get("status")),
                parse_iso_ms(item[1].get("lastModifiedTime")) or 0,
            ),
            reverse=True,
        )
        return items

    def _ls_conversation(self, cid: str, summary: dict[str, Any]) -> ConversationUsage:
        stamp = f"{summary.get('lastModifiedTime')}|{summary.get('stepCount')}|{summary.get('status')}"
        cached = self._trajectory_cache.get(cid)
        if cached and cached[0] == stamp:
            return cached[1]
        is_running = RUNNING_STATUS in str(summary.get("status") or "")
        steps, title = self._fetch_steps(cid, is_running=is_running)
        if not title:
            ann = summary.get("annotations") or {}
            _view_ms, pb_title = self._read_annotation(cid)
            title = clean_title(str(ann.get("title") or summary.get("summary") or pb_title or "")) or self._transcript_title(cid)
        meta = summary.get("trajectoryMetadata") or {}
        conversation = ConversationUsage(
            conversation_id=cid,
            title=title or f"会话 {cid[:8]}",
            status=str(summary.get("status") or ""),
            last_modified_ms=parse_iso_ms(summary.get("lastModifiedTime")) or 0,
            is_subagent=bool(meta.get("parentConversationId")),
            account_id=self._account_id,
            steps=steps,
        )
        self._trajectory_cache[cid] = (stamp, conversation)
        return conversation

    # A step that is still generating keeps changing, so every incremental
    # fetch re-reads this many trailing steps.
    REFETCH_TAIL = 2

    def _fetch_steps(self, cid: str, *, is_running: bool = False) -> tuple[list[StepUsage], str]:
        """Fetch only steps added since the last poll (plus a short tail).

        Long conversations reach thousands of steps and tens of MB, so polling
        ``GetCascadeTrajectory`` every two seconds is wasteful.
        ``GetCascadeTrajectorySteps`` with ``stepOffset`` returns just the tail.
        """
        known = self._raw_steps.get(cid)
        parsed: list[StepUsage | None] | None = None
        title = known[2] if known else ""
        if known and known[0] > 0:
            offset = max(0, known[0] - self.REFETCH_TAIL)
            try:
                reply = self.ls.rpc("GetCascadeTrajectorySteps", {"cascadeId": cid, "stepOffset": offset}, timeout=8.0)
                raw_steps = reply.get("steps") or []
                if offset + len(raw_steps) >= known[0]:  # otherwise the trajectory shrank: refetch
                    parsed = known[1][:offset] + [parse_rpc_step(raw, self._labels) for raw in raw_steps]
                    self.incremental_fetches += 1
                    rpc_ms = extract_milestone_from_rpc_steps(
                        cid, raw_steps, is_running=is_running, step_offset=offset
                    )
                    if rpc_ms is not None:
                        self._rpc_milestone_cache[cid] = rpc_ms
                    elif any(
                        isinstance(raw, dict) and raw.get("type") == "CORTEX_STEP_TYPE_USER_INPUT"
                        for raw in raw_steps
                    ):
                        self._rpc_milestone_cache[cid] = None
            except ConnectionError:
                raise
            except Exception:
                parsed = None
        if parsed is None:
            reply = self.ls.rpc("GetCascadeTrajectory", {"cascadeId": cid}, timeout=10.0)
            raw_steps = (reply.get("trajectory") or {}).get("steps") or []
            parsed = [parse_rpc_step(raw, self._labels) for raw in raw_steps]
            title = next((t for t in (user_input_title(raw) for raw in raw_steps) if t), "")
            self.full_fetches += 1
            self._rpc_milestone_cache[cid] = extract_milestone_from_rpc_steps(
                cid, raw_steps, is_running=is_running, step_offset=0
            )
        self._raw_steps[cid] = (len(parsed), parsed, title)
        return [step for step in parsed if step is not None], title

    @staticmethod
    def _pick_fresher_milestone(a: MilestoneEvent | None, b: MilestoneEvent | None) -> MilestoneEvent | None:
        if a is None:
            return b
        if b is None:
            return a
        return a if a.created_ms >= b.created_ms else b

    def _milestone_from_transcript(self, cid: str, *, is_running: bool) -> MilestoneEvent | None:
        if not cid or cid.startswith("project:"):
            return None
        path = self._transcript_path(cid)
        try:
            st = path.stat()
            stamp = (st.st_mtime_ns, st.st_size, bool(is_running))
        except OSError:
            return None
        cached = self._milestone_cache.get(cid)
        if cached and cached[0] == stamp:
            return cached[1]
        ms = read_latest_milestone_from_transcript(cid, path, is_running=is_running)
        if len(self._milestone_cache) >= 32:
            self._milestone_cache.clear()
        self._milestone_cache[cid] = (stamp, ms)
        return ms

    def _selected_label(self) -> str:
        return self._labels.get(self._selected_model) or (prettify_model(self._selected_model) if self._selected_model else "")

    def _ls_focus_candidate(self, cid: str, summary: dict[str, Any]) -> _FocusCandidate:
        ann = summary.get("annotations") or {}
        ls_view_ms = parse_iso_ms(ann.get("lastUserViewTime")) or 0
        pb_view_ms, pb_title = self._read_annotation(cid)
        input_ms = parse_iso_ms(summary.get("lastUserInputTime")) or 0
        modified_ms = parse_iso_ms(summary.get("lastModifiedTime")) or 0
        meta = summary.get("trajectoryMetadata") or {}
        ws_set: set[str] = set()
        for ws in (summary.get("workspaces") or meta.get("workspaces") or []):
            if isinstance(ws, dict):
                norm = _normalize_workspace(str(ws.get("workspaceFolderAbsoluteUri") or ""))
                if norm:
                    ws_set.add(norm)
        for uri in (meta.get("workspaceUris") or []):
            if isinstance(uri, str):
                norm = _normalize_workspace(uri)
                if norm:
                    ws_set.add(norm)
        project_id = str(meta.get("projectId") or "")
        title = clean_title(str(ann.get("title") or summary.get("summary") or pb_title or ""))
        return _FocusCandidate(
            cid=cid,
            title=title,
            running=RUNNING_STATUS in str(summary.get("status")),
            modified_ms=modified_ms,
            view_ms=max(ls_view_ms, pb_view_ms),
            input_ms=input_ms,
            project_id=project_id,
            workspaces=ws_set,
            has_project_meta=bool(project_id or ws_set),
        )

    def _live_from_ls(self, pinned_id: str) -> LiveSnapshot | None:
        self._refresh_user_status()
        all_summaries = self._ls_summaries()
        summaries = [item for item in all_summaries if not (item[1].get("trajectoryMetadata") or {}).get("parentConversationId")]
        if not summaries:
            return None
        summary_map = dict(summaries)
        candidates = [self._ls_focus_candidate(cid, summary) for cid, summary in summaries]
        subagent_parents = {
            cid: str((s.get("trajectoryMetadata") or {}).get("parentConversationId") or "")
            for cid, s in all_summaries
            if (s.get("trajectoryMetadata") or {}).get("parentConversationId")
        }
        kind, target, extra = self._select_focused_candidate(
            candidates,
            pinned_id=pinned_id,
            subagent_parents=subagent_parents,
        )
        listing = [(cid, self._title_for(cid, summary_map.get(cid))) for cid, _ in summaries[:12]]
        active_summary: dict[str, Any] | None = None
        if kind == "empty_hook" and extra is not None:
            title = clean_title(str(extra.get("lastUserInput") or extra.get("title") or "")) or "新对话"
            conversation = ConversationUsage(conversation_id=target, title=title, status="CASCADE_RUN_STATUS_IDLE", steps=[])
        elif kind == "empty_project" and extra is not None:
            name = str(extra.get("name") or "").strip()
            title = f"{name} · 新对话" if name else "新对话"
            conversation = ConversationUsage(conversation_id=target, title=title, status="CASCADE_RUN_STATUS_IDLE", steps=[])
        else:
            if target not in summary_map:
                target = summaries[0][0]
            if not any(cid == target for cid, _ in listing):
                listing.insert(0, (target, self._title_for(target, summary_map.get(target))))
            active_summary = summary_map[target]
            conversation = self._ls_conversation(target, active_summary)
        quota_key = self._selected_model or (conversation.steps[-1].model_id if conversation.steps else "")
        snap = summarize_conversation(
            conversation,
            source="ls",
            selected_model_label=self._selected_label(),
            quota=self._quotas.get(quota_key, (None, None)),
            conversations=listing,
            user_tier_name=self._user_tier_name,
            account_id=self._account_id,
        )
        if active_summary:
            waiting = active_summary.get("waitingSteps")
            snap.waiting_for_user = isinstance(waiting, list) and len(waiting) > 0
            snap.termination_reason = str(active_summary.get("latestExecutorTerminationReason") or "").removeprefix(
                "EXECUTOR_TERMINATION_REASON_"
            )
        snap.running_sessions_count = sum(1 for _, s in summaries if RUNNING_STATUS in str(s.get("status")))
        snap.active_subagents = [
            SubagentInfo(
                conversation_id=cid,
                parent_conversation_id=str((s.get("trajectoryMetadata") or {}).get("parentConversationId") or ""),
                title=self._title_for(cid, s),
            )
            for cid, s in all_summaries
            if (s.get("trajectoryMetadata") or {}).get("parentConversationId") and RUNNING_STATUS in str(s.get("status"))
        ][:6]
        if snap.conversation_id and not snap.conversation_id.startswith("project:"):
            snap.milestone = self._pick_fresher_milestone(
                self._rpc_milestone_cache.get(snap.conversation_id),
                self._milestone_from_transcript(snap.conversation_id, is_running=snap.running),
            )
        return snap

    def _title_for(self, cid: str, summary: dict[str, Any] | None = None) -> str:
        cached = self._trajectory_cache.get(cid)
        if cached:
            return cached[1].title
        if isinstance(summary, dict):
            ann = summary.get("annotations") or {}
            title = clean_title(str(ann.get("title") or summary.get("summary") or ""))
            if title:
                return title
        _view_ms, pb_title = self._read_annotation(cid)
        return pb_title or self._transcript_title(cid) or f"会话 {cid[:8]}"

    # ----- disk fallbacks ----------------------------------------------------

    def _transcript_path(self, cid: str) -> Path:
        return self.brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"

    def _transcript_title(self, cid: str) -> str:
        path = self._transcript_path(cid)
        try:
            with path.open(encoding="utf-8") as handle:
                for _ in range(5):
                    line = handle.readline()
                    if not line:
                        break
                    obj = json.loads(line)
                    if obj.get("type") == "USER_INPUT" and obj.get("content"):
                        return clean_title(str(obj["content"]))
        except (OSError, ValueError):
            pass
        return ""

    def _known_labels(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        if self.ledger is not None:
            merged.update(self.ledger.model_labels())
        for sidecar_path in (self.pet_meter_path, self.pet_live_path):
            try:
                if sidecar_path.is_file():
                    raw = json.loads(sidecar_path.read_text(encoding="utf-8"))
                    ml = raw.get("modelLabels") if isinstance(raw, dict) else None
                    if isinstance(ml, dict):
                        for k, v in ml.items():
                            if isinstance(k, str) and isinstance(v, str) and k and v:
                                merged[k] = v
            except (OSError, ValueError):
                continue
        merged.update(self._labels)
        return merged

    @staticmethod
    def _looks_like_system_subagent(lines: list[str]) -> bool:
        """True only when a transcript starts as SYSTEM_MESSAGE with zero USER_EXPLICIT."""
        if not lines:
            return False
        try:
            first = json.loads(lines[0])
        except ValueError:
            return False
        if not isinstance(first, dict) or first.get("source") != "SYSTEM" or first.get("type") != "SYSTEM_MESSAGE":
            return False
        for line in lines[:20]:
            if '"USER_EXPLICIT"' in line:
                return False
        return True

    def _transcript_conversation(
        self,
        path: Path,
        *,
        spawned_subagent_ids: set[str] | None = None,
        label_map: dict[str, str] | None = None,
    ) -> ConversationUsage | None:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return None
        labels = label_map if label_map is not None else self._known_labels()
        cid = path.parents[2].name
        spawned = bool(spawned_subagent_ids and cid.lower() in spawned_subagent_ids)
        key = str(path)
        cached = self._transcript_cache.get(key)
        if cached and cached[0] == (mtime, spawned, len(labels)):
            return cached[1]
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        lines = text.splitlines()
        is_sub = spawned or self._looks_like_system_subagent(lines)
        steps, title = parse_transcript_lines(lines, label_map=labels)
        conversation = ConversationUsage(
            conversation_id=cid,
            title=title or f"会话 {cid[:8]}",
            status="IDLE",
            last_modified_ms=int(mtime * 1000),
            is_subagent=is_sub,
            steps=steps,
        )
        self._transcript_cache[key] = ((mtime, spawned, len(labels)), conversation)
        return conversation

    def _transcript_conversations(self, limit: int = 120) -> list[ConversationUsage]:
        if not self.brain_dir.is_dir():
            return []
        paths = []
        for child in self.brain_dir.iterdir():
            path = child / ".system_generated" / "logs" / "transcript.jsonl"
            try:
                paths.append((path.stat().st_mtime, path))
            except OSError:
                continue
        paths.sort(reverse=True)
        selected = paths[:limit]
        spawned_ids: set[str] = set()
        for _mtime, path in selected:
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "Created the following subagent" in raw:
                for m in _SPAWNED_SUBAGENT_RE.finditer(raw):
                    spawned_ids.add(m.group(1).lower())
        labels = self._known_labels()
        result = []
        for _mtime, path in selected:
            conversation = self._transcript_conversation(
                path,
                spawned_subagent_ids=spawned_ids,
                label_map=labels,
            )
            if conversation is not None:
                result.append(conversation)
        return result

    def _empty_sidecar_snapshot(
        self,
        payload: dict[str, Any],
        *,
        source: str,
        cid: str,
        title: str,
        conversations: list[tuple[str, str]],
    ) -> LiveSnapshot:
        active = payload.get("active") if isinstance(payload.get("active"), dict) else {}
        selected_label = str(payload.get("selectedModelLabel") or active.get("selectedModelLabel") or "")
        quota_pct = payload.get("selectedQuotaRemainingPct")
        if not isinstance(quota_pct, (int, float)):
            quota_pct = active.get("quotaRemainingPct") if isinstance(active.get("quotaRemainingPct"), (int, float)) else None
        quota_reset = payload.get("selectedQuotaResetTime") or active.get("quotaResetTime")
        return LiveSnapshot(
            source=source,
            conversation_id=cid,
            title=title,
            status="CASCADE_RUN_STATUS_IDLE",
            selected_model_label=selected_label,
            last_step_model_label="",
            quota_remaining_pct=float(quota_pct) if isinstance(quota_pct, (int, float)) else None,
            quota_reset_time=quota_reset,
            quota_windows=parse_quota_buckets(payload.get("quotaBuckets")),
            context_used_tokens=0,
            context_limit_tokens=infer_context_limit(selected_label),
            cumulative_total_tokens=0,
            conversations=conversations,
            user_tier_name=str(payload.get("userTierName") or active.get("userTierName") or ""),
            account_id=str(payload.get("accountId") or ""),
            available_update_version=str(payload.get("availableUpdateVersion") or ""),
            available_update_sha=str(payload.get("availableUpdateSha") or ""),
            active_subagents=[
                SubagentInfo(
                    conversation_id=str(item.get("conversationId") or ""),
                    parent_conversation_id=str(item.get("parentConversationId") or ""),
                    title=str(item.get("title") or ""),
                    model_label=str(item.get("modelLabel") or ""),
                    form_id=str(item.get("formId") or ""),
                )
                for item in (payload.get("activeSubagents") if isinstance(payload.get("activeSubagents"), list) else [])
                if isinstance(item, dict) and item.get("conversationId")
            ],
            running_sessions_count=int(payload.get("runningSessionsCount") or 0),
            ai_comment_id=str((payload.get("aiComment") or {}).get("id") or "") if isinstance(payload.get("aiComment"), dict) else "",
            ai_comment_text=str((payload.get("aiComment") or {}).get("text") or "") if isinstance(payload.get("aiComment"), dict) else "",
            ai_comment_trigger=str((payload.get("aiComment") or {}).get("trigger") or "") if isinstance(payload.get("aiComment"), dict) else "",
        )

    def _live_from_sidecar_file(self, path: Path, pinned_id: str, *, source: str) -> LiveSnapshot | None:
        try:
            if time.time() - path.stat().st_mtime > HUD_LIVE_MAX_AGE_SECONDS:
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None

        raw_convs = [c for c in (payload.get("conversations") or []) if isinstance(c, dict) and c.get("conversationId")]
        active = payload.get("active") if isinstance(payload.get("active"), dict) else None
        if active and active.get("conversationId") and not any(c.get("conversationId") == active.get("conversationId") for c in raw_convs):
            raw_convs = [active, *raw_convs]
        if not raw_convs:
            return snapshot_from_hud_live(payload, pinned_id=pinned_id, source=source)

        candidates: list[_FocusCandidate] = []
        for entry in raw_convs:
            cid = str(entry.get("conversationId") or "")
            pb_view_ms, pb_title = self._read_annotation(cid)
            entry_view_ms = to_int(entry.get("lastUserViewMs")) or (parse_iso_ms(entry.get("lastUserViewTime")) or 0)
            entry_input_ms = to_int(entry.get("lastUserInputMs")) or (parse_iso_ms(entry.get("lastUserInputTime")) or 0)
            mod_ms = parse_iso_ms(entry.get("lastModifiedTime")) or 0
            ws_set = {
                norm
                for u in (entry.get("workspaceUris") or [])
                if isinstance(u, str)
                for norm in (_normalize_workspace(u),)
                if norm
            }
            project_id = str(entry.get("projectId") or "")
            status = str(entry.get("status") or "")
            candidates.append(
                _FocusCandidate(
                    cid=cid,
                    title=str(entry.get("title") or pb_title or ""),
                    running=RUNNING_STATUS in status or status.upper() == "RUNNING",
                    modified_ms=mod_ms,
                    view_ms=max(entry_view_ms, pb_view_ms),
                    input_ms=entry_input_ms,
                    project_id=project_id,
                    workspaces=ws_set,
                    has_project_meta=bool(project_id or ws_set),
                )
            )

        # If user clicked an older conversation in sidebar not in top-N sidecar cache, include it in candidates.
        extra_convs: dict[str, ConversationUsage] = {}
        if not pinned_id:
            known_ids = {c.cid for c in candidates}
            max_known_focus = max((max(c.view_ms, c.input_ms) for c in candidates), default=0)
            for ann_cid in self._recent_annotation_ids(limit=3):
                if ann_cid in known_ids:
                    continue
                ann_view_ms, ann_title = self._read_annotation(ann_cid)
                if ann_view_ms > max_known_focus:
                    conv = self._transcript_conversation(self._transcript_path(ann_cid))
                    if conv is not None:
                        if ann_title and conv.title.startswith("会话 "):
                            conv.title = clean_title(ann_title)
                        extra_convs[ann_cid] = conv
                        candidates.append(
                            _FocusCandidate(
                                cid=ann_cid,
                                title=conv.title,
                                running=conv.running,
                                modified_ms=conv.last_modified_ms,
                                view_ms=ann_view_ms,
                                input_ms=0,
                            )
                        )

        subagent_parents = {
            str(item.get("conversationId")): str(item.get("parentConversationId") or "")
            for item in (payload.get("activeSubagents") if isinstance(payload.get("activeSubagents"), list) else [])
            if isinstance(item, dict) and item.get("conversationId")
        }
        kind, target_cid, extra = self._select_focused_candidate(
            candidates,
            pinned_id=pinned_id,
            subagent_parents=subagent_parents,
        )
        listing = [
            (str(c.get("conversationId")), str(c.get("title") or c.get("conversationId", "")[:8]))
            for c in raw_convs
        ]
        if kind == "existing" and target_cid in extra_convs:
            selected_label = str(payload.get("selectedModelLabel") or (active.get("selectedModelLabel") if active else "") or "")
            return summarize_conversation(
                extra_convs[target_cid],
                source="transcript",
                selected_model_label=selected_label,
                quota_windows=parse_quota_buckets(payload.get("quotaBuckets")),
                conversations=listing,
                user_tier_name=str(payload.get("userTierName") or ""),
                account_id=str(payload.get("accountId") or ""),
            )
        if kind == "empty_hook" and extra is not None:
            title = clean_title(str(extra.get("lastUserInput") or extra.get("title") or "")) or "新对话"
            return self._empty_sidecar_snapshot(payload, source=source, cid=target_cid, title=title, conversations=listing)
        if kind == "empty_project" and extra is not None:
            name = str(extra.get("name") or "").strip()
            title = f"{name} · 新对话" if name else "新对话"
            return self._empty_sidecar_snapshot(payload, source=source, cid=target_cid, title=title, conversations=listing)
        effective_pin = pinned_id or target_cid
        snap = snapshot_from_hud_live(payload, pinned_id=effective_pin, source=source)
        if snap is not None and snap.conversation_id == target_cid and target_cid:
            _v, pb_title = self._read_annotation(target_cid)
            if pb_title and snap.title.startswith("会话 "):
                snap.title = clean_title(pb_title)
        if snap is not None and snap.conversation_id and not snap.conversation_id.startswith("project:"):
            tr_ms = self._milestone_from_transcript(snap.conversation_id, is_running=snap.running)
            snap.milestone = self._pick_fresher_milestone(snap.milestone, tr_ms)
        return snap

    def _live_from_hud_file(self, pinned_id: str) -> LiveSnapshot | None:
        return self._live_from_sidecar_file(self.hud_live_path, pinned_id, source="hud_live")

    def _live_from_pet_file(self, pinned_id: str) -> LiveSnapshot | None:
        return self._live_from_sidecar_file(self.pet_live_path, pinned_id, source="pet_live")

    def _live_from_transcripts(self, pinned_id: str) -> LiveSnapshot | None:
        conversations = self._transcript_conversations(limit=12)
        known_ids = {c.conversation_id for c in conversations}
        extra_ids = []
        if pinned_id and pinned_id not in known_ids:
            extra_ids.append(pinned_id)
        for ann_cid in self._recent_annotation_ids(limit=4):
            if ann_cid not in known_ids and ann_cid not in extra_ids:
                extra_ids.append(ann_cid)
        for cid in extra_ids:
            conv = self._transcript_conversation(self._transcript_path(cid))
            if conv is not None:
                conversations.append(conv)
        if not conversations:
            return None
        conv_map = {c.conversation_id: c for c in conversations}
        candidates: list[_FocusCandidate] = []
        for conv in conversations:
            view_ms, pb_title = self._read_annotation(conv.conversation_id)
            if pb_title and conv.title.startswith("会话 "):
                conv.title = clean_title(pb_title)
            candidates.append(
                _FocusCandidate(
                    cid=conv.conversation_id,
                    title=conv.title,
                    running=conv.running,
                    modified_ms=conv.last_modified_ms,
                    view_ms=view_ms,
                    input_ms=0,
                )
            )
        listing = [(c.conversation_id, c.title) for c in conversations[:12]]
        kind, target_cid, extra = self._select_focused_candidate(candidates, pinned_id=pinned_id)
        if kind == "empty_hook" and extra is not None:
            title = clean_title(str(extra.get("lastUserInput") or extra.get("title") or "")) or "新对话"
            target = ConversationUsage(conversation_id=target_cid, title=title, status="IDLE", steps=[])
        elif kind == "empty_project" and extra is not None:
            name = str(extra.get("name") or "").strip()
            title = f"{name} · 新对话" if name else "新对话"
            target = ConversationUsage(conversation_id=target_cid, title=title, status="IDLE", steps=[])
        else:
            target = conv_map.get(target_cid) or conversations[0]
        snap = summarize_conversation(
            target,
            source="transcript",
            conversations=listing,
        )
        if snap.conversation_id and not snap.conversation_id.startswith("project:"):
            snap.milestone = self._milestone_from_transcript(snap.conversation_id, is_running=snap.running)
        return snap

    # ----- extra roots (CLI / IDE) & remote SSH bridge ----------------------

    def _read_active_session_at(
        self,
        root: Path,
        max_age_seconds: float = ACTIVE_HOOK_MAX_AGE_SECONDS,
    ) -> dict[str, Any] | None:
        path = root / "sidecar_data" / "agy-pet" / "active_session.json"
        try:
            st = path.stat()
        except OSError:
            return None
        cache_key = str(path)
        cached = self._extra_active_session_cache.get(cache_key)
        if not cached or cached[0] != st.st_mtime_ns:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            data = raw if isinstance(raw, dict) else None
            self._extra_active_session_cache[cache_key] = (st.st_mtime_ns, data)
        else:
            data = cached[1]
        if not data:
            return None
        cid = str(data.get("conversationId") or "").strip()
        if not cid:
            return None
        updated_ms = to_int(data.get("updatedMs")) or int(st.st_mtime * 1000)
        if (time.time() * 1000 - updated_ms) > max_age_seconds * 1000:
            return None
        return {**data, "conversationId": cid, "updatedMs": updated_ms}

    def _read_annotation_at(self, root: Path, cid: str) -> tuple[int, str]:
        if not cid:
            return 0, ""
        path = root / "annotations" / f"{cid}.pbtxt"
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            return 0, ""
        cache_key = f"{root}::{cid}"
        cached = self._annotation_cache.get(cache_key)
        if cached and cached[0] == mtime_ns:
            return cached[1], cached[2]
        try:
            view_ms, title = parse_annotation_pbtxt(path.read_bytes())
        except OSError:
            return 0, ""
        self._annotation_cache[cache_key] = (mtime_ns, view_ms, title)
        return view_ms, title

    def _transcript_conversations_for_root(self, root: Path, *, limit: int = 120) -> list[ConversationUsage]:
        brain = root / "brain"
        if not brain.is_dir():
            return []
        paths: list[tuple[float, Path]] = []
        try:
            for child in brain.iterdir():
                path = child / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    paths.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        except OSError:
            return []
        paths.sort(reverse=True)
        selected = paths[:limit]
        spawned_ids: set[str] = set()
        for _mtime, path in selected:
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "Created the following subagent" in raw:
                for m in _SPAWNED_SUBAGENT_RE.finditer(raw):
                    spawned_ids.add(m.group(1).lower())
        labels = self._known_labels()
        result: list[ConversationUsage] = []
        for _mtime, path in selected:
            conv = self._transcript_conversation(
                path,
                spawned_subagent_ids=spawned_ids,
                label_map=labels,
            )
            if conv is not None:
                result.append(conv)
        return result

    def _live_from_cli_roots(self, pinned_id: str) -> LiveSnapshot | None:
        if not self.extra_roots:
            return None
        now_ms = int(time.time() * 1000)
        labels = self._known_labels()
        best_snap: LiveSnapshot | None = None
        all_listing: list[tuple[str, str]] = []
        seen_listing: set[str] = set()

        for root in self.extra_roots:
            hook = self._read_active_session_at(root)
            brain = root / "brain"
            convs = self._transcript_conversations_for_root(root, limit=12)
            known_ids = {c.conversation_id for c in convs}
            extra_ids: list[str] = []
            if pinned_id and pinned_id not in known_ids:
                extra_ids.append(pinned_id)
            if hook and hook["conversationId"] not in known_ids and hook["conversationId"] not in extra_ids:
                extra_ids.append(hook["conversationId"])
            for cid in extra_ids:
                p = brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
                conv = self._transcript_conversation(p, label_map=labels)
                if conv is not None:
                    convs.append(conv)
            if not convs and not hook:
                continue

            activity_meta: dict[str, tuple[str, str, str, int]] = {}
            running_count = 0
            for conv in convs:
                tpath = brain / conv.conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    lines = tpath.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    lines = []
                status, tool_name, tool_cat, act_ms = parse_transcript_activity(
                    lines,
                    mtime_ms=conv.last_modified_ms,
                    hook=hook,
                    conversation_id=conv.conversation_id,
                    now_ms=now_ms,
                )
                conv.status = status
                if RUNNING_STATUS in status:
                    running_count += 1
                view_ms, pb_title = self._read_annotation_at(root, conv.conversation_id)
                if pb_title and conv.title.startswith("会话 "):
                    conv.title = clean_title(pb_title)
                activity_meta[conv.conversation_id] = (status, tool_name, tool_cat, max(act_ms, view_ms))
                if conv.conversation_id not in seen_listing:
                    seen_listing.add(conv.conversation_id)
                    all_listing.append((conv.conversation_id, conv.title))

            conv_map = {c.conversation_id: c for c in convs}
            target: ConversationUsage | None = None
            target_tool = ""
            target_cat = ""
            target_act_ms = 0
            selected_model_label = ""

            if pinned_id and pinned_id in conv_map:
                target = conv_map[pinned_id]
                _st, target_tool, target_cat, target_act_ms = activity_meta[pinned_id]
            elif convs:
                hook_cid = hook["conversationId"] if hook else ""
                hook_ms = hook["updatedMs"] if hook else 0
                max_conv_act = max((activity_meta[c.conversation_id][3] for c in convs), default=0)
                if hook and hook_cid not in conv_map and hook_ms > max_conv_act:
                    title = clean_title(str(hook.get("lastUserInput") or hook.get("title") or "")) or "新对话"
                    is_hook_running = (
                        str(hook.get("hookEventName") or "") == "PreInvocation"
                        and (now_ms - hook_ms) <= CLI_HOOK_RUNNING_GRACE_MS
                    )
                    target = ConversationUsage(
                        conversation_id=hook_cid,
                        title=title,
                        status=RUNNING_STATUS if is_hook_running else "IDLE",
                        last_modified_ms=hook_ms,
                        steps=[],
                    )
                    target_act_ms = hook_ms
                    if is_hook_running:
                        running_count += 1
                else:
                    chosen = max(
                        convs,
                        key=lambda c: (
                            c.running,
                            activity_meta[c.conversation_id][3],
                            c.last_modified_ms,
                        ),
                    )
                    target = chosen
                    _st, target_tool, target_cat, target_act_ms = activity_meta[chosen.conversation_id]
            elif hook is not None:
                hook_cid = hook["conversationId"]
                hook_ms = hook["updatedMs"]
                title = clean_title(str(hook.get("lastUserInput") or hook.get("title") or "")) or "新对话"
                is_hook_running = (
                    str(hook.get("hookEventName") or "") == "PreInvocation"
                    and (now_ms - hook_ms) <= CLI_HOOK_RUNNING_GRACE_MS
                )
                target = ConversationUsage(
                    conversation_id=hook_cid,
                    title=title,
                    status=RUNNING_STATUS if is_hook_running else "IDLE",
                    last_modified_ms=hook_ms,
                    steps=[],
                )
                target_act_ms = hook_ms
                if is_hook_running:
                    running_count += 1

            if target is None:
                continue
            if hook and hook.get("conversationId") == target.conversation_id and hook.get("modelName"):
                raw_m = str(hook["modelName"])
                selected_model_label = labels.get(raw_m) or prettify_model(raw_m)

            snap = summarize_conversation(
                target,
                source="cli",
                selected_model_label=selected_model_label,
                conversations=all_listing[:12],
            )
            snap.latest_tool_name = target_tool
            snap.latest_tool_category = target_cat
            snap.running_sessions_count = running_count
            snap.last_activity_ms = max(snap.last_activity_ms, target_act_ms)
            tpath = brain / target.conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
            if tpath.is_file():
                snap.milestone = read_latest_milestone_from_transcript(
                    target.conversation_id, tpath, is_running=snap.running
                )

            if pinned_id and snap.conversation_id == pinned_id:
                return snap
            if best_snap is None or (snap.running, snap.last_activity_ms) > (best_snap.running, best_snap.last_activity_ms):
                best_snap = snap

        if best_snap is not None:
            best_snap.conversations = all_listing[:12]
        return best_snap

    def _live_from_remote(self, pinned_id: str) -> LiveSnapshot | None:
        if self.remote_store is None:
            return None
        try:
            entries = self.remote_store.active_entries()
        except Exception:
            return None
        if not entries:
            return None

        chosen = None
        if pinned_id:
            chosen = next((e for e in entries if str(e.get("conversationId") or "") == pinned_id), None)
        chosen = chosen or entries[0]

        def _num(key: str) -> float | None:
            val = chosen.get(key)
            return float(val) if isinstance(val, (int, float)) else None

        cid = str(chosen.get("conversationId") or "")
        host = str(chosen.get("host") or chosen.get("hostname") or "").strip()
        raw_title = clean_title(str(chosen.get("title") or chosen.get("lastUserInput") or "")) or f"会话 {cid[:8]}"
        title = f"[{host}] {raw_title}" if (host and not raw_title.startswith(f"[{host}]")) else raw_title
        status = str(chosen.get("status") or "IDLE")
        raw_model = str(chosen.get("selectedModelLabel") or chosen.get("modelLabel") or chosen.get("modelName") or "")
        model_label = self._labels.get(raw_model) or (prettify_model(raw_model) if raw_model and ("-" in raw_model or "_" in raw_model) else raw_model)
        last_step_model = str(chosen.get("lastStepModelLabel") or model_label)
        ctx_used = to_int(chosen.get("contextUsedTokens"))
        ctx_limit = to_int(chosen.get("contextLimitTokens")) or infer_context_limit(last_step_model, model_label)
        tool_name = str(chosen.get("latestToolName") or "")
        tool_cat = str(chosen.get("latestToolCategory") or classify_tool_category(tool_name))
        updated_ms = to_int(chosen.get("updatedMs") or chosen.get("lastActivityMs")) or int(time.time() * 1000)

        listing = [
            (
                str(e.get("conversationId") or ""),
                (
                    f"[{e.get('host')}] {clean_title(str(e.get('title') or e.get('lastUserInput') or '')) or str(e.get('conversationId') or '')[:8]}"
                    if e.get("host")
                    else (clean_title(str(e.get("title") or e.get("lastUserInput") or "")) or str(e.get("conversationId") or "")[:8])
                ),
            )
            for e in entries[:12]
            if e.get("conversationId")
        ]
        running_count = sum(1 for e in entries if RUNNING_STATUS in str(e.get("status") or "") or str(e.get("status") or "").upper() == "RUNNING")
        return LiveSnapshot(
            source="ssh_cli",
            conversation_id=cid,
            title=title,
            status=status,
            selected_model_label=model_label,
            last_step_model_label=last_step_model,
            latest_decode_tps=_num("latestDecodeTokPerSec"),
            latest_e2e_tps=_num("latestE2eTokPerSec"),
            latest_ttft_ms=_num("latestTtftMs"),
            avg_decode_tps=_num("avgDecodeTokPerSec"),
            quota_remaining_pct=_num("quotaRemainingPct"),
            quota_reset_time=chosen.get("quotaResetTime"),
            quota_windows=parse_quota_buckets(chosen.get("quotaBuckets")),
            cache_hit_pct=_num("cacheHitRatePct") or 0.0,
            context_used_tokens=ctx_used,
            context_limit_tokens=ctx_limit,
            cumulative_total_tokens=to_int(chosen.get("cumulativeTotalTokens")),
            conversations=listing,
            user_tier_name=str(chosen.get("userTierName") or ""),
            account_id=str(chosen.get("accountId") or ""),
            waiting_for_user=bool(chosen.get("waitingForUser")),
            latest_tool_name=tool_name,
            latest_tool_category=tool_cat,
            running_sessions_count=running_count,
            last_activity_ms=updated_ms,
            host_label=host,
        )

    @staticmethod
    def _merge_conversations_list(*snapshots: LiveSnapshot | None, limit: int = 18) -> list[tuple[str, str]]:
        merged: list[tuple[str, str]] = []
        seen: set[str] = set()
        for snap in snapshots:
            if snap is None:
                continue
            for cid, title in snap.conversations:
                if cid and cid not in seen:
                    seen.add(cid)
                    merged.append((cid, title))
                    if len(merged) >= limit:
                        return merged
        return merged

    @staticmethod
    def _inherit_quota(target: LiveSnapshot, donor: LiveSnapshot | None) -> None:
        if donor is None or target is donor:
            return
        if not target.quota_windows and donor.quota_windows:
            target.quota_windows = list(donor.quota_windows)
        if target.quota_remaining_pct is None and donor.quota_remaining_pct is not None:
            target.quota_remaining_pct = donor.quota_remaining_pct
            target.quota_reset_time = donor.quota_reset_time
        if not target.user_tier_name and donor.user_tier_name:
            target.user_tier_name = donor.user_tier_name
        if not target.account_id and donor.account_id:
            target.account_id = donor.account_id

    def _merge_extra_conversations(self, fetched: list[ConversationUsage], *, limit: int) -> list[ConversationUsage]:
        if not self.extra_roots:
            return fetched
        existing = {c.conversation_id for c in fetched if c.steps}
        merged = list(fetched)
        for root in self.extra_roots:
            for conv in self._transcript_conversations_for_root(root, limit=limit):
                if conv.conversation_id not in existing:
                    existing.add(conv.conversation_id)
                    merged.append(conv)
        return merged

    # ----- public API -------------------------------------------------------------

    def live_snapshot(self, pinned_id: str = "") -> LiveSnapshot | None:
        desktop_snap: LiveSnapshot | None = None
        if self.use_language_server:
            try:
                desktop_snap = self._live_from_ls(pinned_id)
            except Exception:  # any LS failure must fall through to file sources
                desktop_snap = None
        if desktop_snap is None:
            desktop_snap = self._live_from_pet_file(pinned_id) or self._live_from_hud_file(pinned_id)

        cli_snap = self._live_from_cli_roots(pinned_id)
        remote_snap = self._live_from_remote(pinned_id)

        candidates = [s for s in (remote_snap, cli_snap, desktop_snap) if s is not None]
        if not candidates:
            return self._live_from_transcripts(pinned_id)

        winner: LiveSnapshot | None = None
        if pinned_id:
            for cand in (remote_snap, cli_snap, desktop_snap):
                if cand is not None and cand.conversation_id == pinned_id:
                    winner = cand
                    break
        if winner is None:
            winner = max(candidates, key=lambda s: (s.running, s.last_activity_ms))

        self._inherit_quota(winner, desktop_snap)
        winner.conversations = self._merge_conversations_list(winner, desktop_snap, cli_snap, remote_snap)
        return winner

    def _meter_from_pet_file(self, *, include_subagents: bool, live: LiveSnapshot | None) -> MeterReport | None:
        path = self.pet_meter_path
        try:
            if time.time() - path.stat().st_mtime > PET_METER_MAX_AGE_SECONDS:
                return None
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("conversations"), list):
            return None

        tier_name = str(payload.get("userTierName") or (live.user_tier_name if live else "") or "").strip()
        acct_id = str(payload.get("accountId") or (live.account_id if live else "") or "").strip()
        raw_labels = payload.get("modelLabels")
        model_labels: dict[str, str] = {}
        if isinstance(raw_labels, dict):
            for k, v in raw_labels.items():
                if isinstance(k, str) and isinstance(v, str) and k and v:
                    model_labels[k] = v
                    self._labels[k] = v

        fetched: list[ConversationUsage] = []
        for rec in payload.get("conversations") or []:
            if not isinstance(rec, dict) or not rec.get("conversationId"):
                continue
            steps: list[StepUsage] = []
            for row in rec.get("steps") or []:
                if not isinstance(row, list) or len(row) < 8:
                    continue
                model_id = str(row[1] or "UNKNOWN_MODEL")
                label = str(row[2] or "") or model_labels.get(model_id) or prettify_model(model_id)
                tools_raw = row[12] if len(row) > 12 and isinstance(row[12], list) else ()
                steps.append(
                    StepUsage(
                        model_id=model_id,
                        model_label=label,
                        input_tokens=to_int(row[3]),
                        cache_read_tokens=to_int(row[4]),
                        output_tokens=to_int(row[5]),
                        thinking_tokens=to_int(row[6]),
                        response_tokens=to_int(row[7]),
                        created_ms=to_int(row[0]),
                        ttft_ms=float(row[8]) if len(row) > 8 and isinstance(row[8], (int, float)) else None,
                        decode_tps=float(row[9]) if len(row) > 9 and isinstance(row[9], (int, float)) else None,
                        e2e_tps=float(row[10]) if len(row) > 10 and isinstance(row[10], (int, float)) else None,
                        duration_ms=float(row[11]) if len(row) > 11 and isinstance(row[11], (int, float)) else None,
                        tool_calls=tuple(str(t) for t in tools_raw if t),
                    )
                )
            fetched.append(
                ConversationUsage(
                    conversation_id=str(rec["conversationId"]),
                    title=str(rec.get("title") or f"会话 {str(rec['conversationId'])[:8]}"),
                    status=str(rec.get("status") or ""),
                    last_modified_ms=to_int(rec.get("lastModifiedMs")),
                    is_subagent=bool(rec.get("isSubagent")),
                    account_id=acct_id,
                    steps=steps,
                )
            )

        if self.ledger is not None:
            self.ledger.ingest(
                fetched,
                account_id=acct_id,
                tier_name=tier_name,
                source_quality=2,
                model_labels=model_labels,
            )
            conversations = self.ledger.conversations(include_subagents=include_subagents)
            accounts = self.ledger.accounts()
            tier_name = tier_name or self.ledger.last_tier_name()
        else:
            conversations = [c for c in fetched if include_subagents or not c.is_subagent]
            accounts = [(acct_id, tier_name)] if acct_id else []

        active_id = live.conversation_id if live else ""
        active = next((c for c in conversations if c.conversation_id == active_id), conversations[0] if conversations else None)
        return MeterReport(
            "pet_live",
            build_model_rows(conversations),
            len(conversations),
            active,
            live,
            conversations=conversations,
            user_tier_name=tier_name,
            account_id=acct_id,
            accounts=accounts,
        )

    def meter_report(self, *, include_subagents: bool = True, pinned_id: str = "", limit: int = 80) -> MeterReport:
        live = self.live_snapshot(pinned_id)
        if self.use_language_server and self.ls.endpoint is not None:
            try:
                self._refresh_user_status()
                fetched: list[ConversationUsage] = []
                for cid, summary in self._ls_summaries()[:limit]:
                    fetched.append(self._ls_conversation(cid, summary))
                fetched = self._merge_extra_conversations(fetched, limit=limit)
                if self.ledger is not None:
                    self.ledger.ingest(
                        fetched,
                        account_id=self._account_id,
                        tier_name=self._user_tier_name,
                        source_quality=2,
                        model_labels=self._labels,
                    )
                    conversations = self.ledger.conversations(include_subagents=include_subagents)
                    accounts = self.ledger.accounts()
                else:
                    conversations = [c for c in fetched if include_subagents or not c.is_subagent]
                    accounts = [(self._account_id, self._user_tier_name)] if self._account_id else []
                active_id = live.conversation_id if live else ""
                active = next((c for c in conversations if c.conversation_id == active_id), None)
                return MeterReport(
                    "ls",
                    build_model_rows(conversations),
                    len(conversations),
                    active,
                    live,
                    conversations=conversations,
                    user_tier_name=self._user_tier_name,
                    account_id=self._account_id,
                    accounts=accounts,
                )
            except Exception:  # any LS failure must fall through to file sources
                pass

        pet_report = self._meter_from_pet_file(include_subagents=include_subagents, live=live)
        if pet_report is not None:
            return pet_report

        fetched = self._merge_extra_conversations(
            self._transcript_conversations(limit=max(limit, 120)),
            limit=max(limit, 120),
        )
        tier_name = (live.user_tier_name if live else "") or ""
        acct_id = (live.account_id if live else "") or ""
        labels = self._known_labels()
        if self.ledger is not None:
            self.ledger.ingest(
                fetched,
                account_id=acct_id,
                tier_name=tier_name,
                source_quality=1,
                model_labels=labels,
            )
            conversations = self.ledger.conversations(include_subagents=include_subagents)
            accounts = self.ledger.accounts()
            tier_name = tier_name or self.ledger.last_tier_name()
        else:
            conversations = [c for c in fetched if include_subagents or not c.is_subagent]
            accounts = [(acct_id, tier_name)] if acct_id else []
        active_id = live.conversation_id if live else ""
        active = next((c for c in conversations if c.conversation_id == active_id), conversations[0] if conversations else None)
        report_source = live.source if (live and live.source in ("cli", "ssh_cli")) else "transcript"
        return MeterReport(
            report_source,
            build_model_rows(conversations),
            len(conversations),
            active,
            live,
            conversations=conversations,
            user_tier_name=tier_name,
            account_id=acct_id,
            accounts=accounts,
        )
