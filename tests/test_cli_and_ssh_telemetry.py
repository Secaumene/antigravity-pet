from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from agy.remote_bridge import RemoteBridgeServer, RemoteTelemetryStore
from agy.telemetry import (
    RUNNING_STATUS,
    TelemetryCollector,
    default_extra_app_data_roots,
    parse_transcript_activity,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_transcript(root: Path, cid: str, records: list[dict]) -> Path:
    path = root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


class CliMultiRootTelemetryTests(unittest.TestCase):
    def test_parse_transcript_activity_running_and_idle(self) -> None:
        now_ms = int(time.time() * 1000)
        running_lines = [
            json.dumps({"type": "USER_INPUT", "content": "fix bug", "created_at": "2026-12-12T00:00:00Z"}),
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-12T00:00:01Z",
                    "model": "gemini-4-neon-medium",
                    "tool_calls": [{"name": "run_command"}],
                }
            ),
        ]
        status, tool, cat, _act = parse_transcript_activity(
            running_lines, mtime_ms=now_ms - 1000, now_ms=now_ms
        )
        self.assertEqual(status, RUNNING_STATUS)
        self.assertEqual(tool, "run_command")
        self.assertEqual(cat, "terminal")

        idle_lines = running_lines + [
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": "2026-12-12T00:00:05Z",
                    "model": "gemini-4-neon-medium",
                }
            )
        ]
        status2, tool2, _cat2, _act2 = parse_transcript_activity(
            idle_lines, mtime_ms=now_ms - 1000, now_ms=now_ms
        )
        self.assertEqual(status2, "IDLE")
        self.assertEqual(tool2, "")

    def test_default_extra_roots_discovers_sibling_cli_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            desktop = base / "antigravity"
            cli = base / "antigravity-cli"
            (desktop / "brain").mkdir(parents=True)
            (cli / "brain").mkdir(parents=True)
            extras = default_extra_app_data_roots(desktop)
            self.assertEqual([p.resolve() for p in extras], [cli.resolve()])

    def test_running_cli_wins_over_idle_desktop_and_inherits_quota(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            desktop = base / "antigravity"
            cli = base / "antigravity-cli"
            pet_live = desktop / "sidecar_data" / "agy-pet" / "pet-bridge" / "data" / "pet_live.json"
            pet_live.parent.mkdir(parents=True, exist_ok=True)
            pet_live.write_text(
                json.dumps(
                    {
                        "active": {
                            "conversationId": "desk-1",
                            "title": "Desktop idle chat",
                            "status": "CASCADE_RUN_STATUS_IDLE",
                            "selectedModelLabel": "Gemini 4 Carbon (High)",
                            "lastModifiedTime": "2026-12-11T00:00:00Z",
                        },
                        "conversations": [
                            {
                                "conversationId": "desk-1",
                                "title": "Desktop idle chat",
                                "status": "CASCADE_RUN_STATUS_IDLE",
                                "lastModifiedTime": "2026-12-11T00:00:00Z",
                            }
                        ],
                        "quotaBuckets": [
                            {"window": "5h", "name": "5-Hour", "remainingPct": 82.0, "group": "Gemini Models"}
                        ],
                        "userTierName": "Google AI Ultra",
                    }
                ),
                encoding="utf-8",
            )

            _write_transcript(
                cli,
                "cli-1",
                [
                    {"type": "USER_INPUT", "content": "<USER_REQUEST>CLI running task</USER_REQUEST>", "created_at": "2026-12-12T00:00:00Z"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-12T00:00:01Z",
                        "model": "gemini-4-neon-medium",
                        "input_tokens": 1200,
                        "cache_read_tokens": 4800,
                        "output_tokens": 300,
                        "tool_calls": [{"name": "edit_file"}],
                    },
                ],
            )

            collector = TelemetryCollector(
                desktop,
                extra_app_data_roots=[cli],
                use_language_server=False,
            )
            snap = collector.live_snapshot()
            self.assertIsNotNone(snap)
            self.assertEqual(snap.source, "cli")
            self.assertEqual(snap.conversation_id, "cli-1")
            self.assertTrue(snap.running)
            self.assertEqual(snap.latest_tool_name, "edit_file")
            self.assertEqual(snap.latest_tool_category, "edit")
            self.assertEqual(snap.user_tier_name, "Google AI Ultra")
            pct_5h, _ = snap.quota_for("5h")
            self.assertEqual(pct_5h, 82.0)
            cids = [cid for cid, _ in snap.conversations]
            self.assertIn("cli-1", cids)
            self.assertIn("desk-1", cids)

            # Pinning desktop conversation switches back to desktop.
            pinned = collector.live_snapshot(pinned_id="desk-1")
            self.assertIsNotNone(pinned)
            self.assertEqual(pinned.conversation_id, "desk-1")
            self.assertEqual(pinned.source, "pet_live")

            # meter_report includes CLI transcripts.
            report = collector.meter_report()
            self.assertTrue(any(c.conversation_id == "cli-1" for c in report.conversations))


class RemoteBridgeTests(unittest.TestCase):
    def test_http_bridge_auth_and_collector_integration(self) -> None:
        store = RemoteTelemetryStore(ttl_seconds=60.0)
        woke = threading.Event()
        server = RemoteBridgeServer(store, port=0, token="secret-123", on_update=woke.set)
        self.assertTrue(server.start())
        try:
            base_url = f"http://127.0.0.1:{server.bound_port}"

            # Health check works without token.
            with urllib.request.urlopen(f"{base_url}/health", timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

            # Unauthorized POST rejected with 401.
            bad_req = urllib.request.Request(
                f"{base_url}/api/v1/telemetry",
                data=json.dumps({"conversationId": "ssh-1"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=2.0)
            self.assertEqual(ctx.exception.code, 401)

            # Authorized POST stores session and wakes callback.
            ok_req = urllib.request.Request(
                f"{base_url}/api/v1/telemetry",
                data=json.dumps(
                    {
                        "host": "gpu-01",
                        "sessions": [
                            {
                                "conversationId": "ssh-1",
                                "title": "Train model",
                                "status": RUNNING_STATUS,
                                "modelName": "gemini-4-neon-medium",
                                "contextUsedTokens": 12000,
                                "cumulativeTotalTokens": 25000,
                                "cacheHitRatePct": 75.0,
                                "latestToolName": "run_command",
                                "updatedMs": int(time.time() * 1000),
                            }
                        ],
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Agy-Pet-Token": "secret-123"},
                method="POST",
            )
            with urllib.request.urlopen(ok_req, timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["stored"], 1)
            self.assertTrue(woke.wait(timeout=1.0))

            with tempfile.TemporaryDirectory() as td:
                collector = TelemetryCollector(
                    Path(td) / "antigravity",
                    remote_store=store,
                    use_language_server=False,
                )
                snap = collector.live_snapshot()
                self.assertIsNotNone(snap)
                self.assertEqual(snap.source, "ssh_cli")
                self.assertEqual(snap.conversation_id, "ssh-1")
                self.assertEqual(snap.title, "[gpu-01] Train model")
                self.assertTrue(snap.running)
                self.assertEqual(snap.context_used_tokens, 12000)
                self.assertEqual(snap.latest_tool_name, "run_command")
                self.assertEqual(snap.latest_tool_category, "terminal")
        finally:
            server.stop()

    @unittest.skipUnless(shutil.which("node"), "node is required for bridge script test")
    def test_ssh_bridge_mjs_once_pushes_cli_transcript(self) -> None:
        store = RemoteTelemetryStore(ttl_seconds=60.0)
        server = RemoteBridgeServer(store, port=0)
        self.assertTrue(server.start())
        try:
            with tempfile.TemporaryDirectory() as td:
                cli_root = Path(td) / "antigravity-cli"
                _write_transcript(
                    cli_root,
                    "remote-cid-1",
                    [
                        {"type": "USER_INPUT", "content": "<USER_REQUEST>Remote GPU job</USER_REQUEST>", "created_at": "2026-12-12T00:00:00Z"},
                        {
                            "type": "PLANNER_RESPONSE",
                            "status": "DONE",
                            "created_at": "2026-12-12T00:00:01Z",
                            "model": "gemini-4-neon-medium",
                            "input_tokens": 500,
                            "cache_read_tokens": 1500,
                            "output_tokens": 200,
                            "tool_calls": [{"name": "run_command"}],
                        },
                    ],
                )
                proc = subprocess.run(
                    [
                        "node",
                        str(ROOT / "tools" / "ssh_agy_bridge.mjs"),
                        "--once",
                        "--root",
                        str(cli_root),
                        "--host",
                        "lab-a100",
                        "--url",
                        f"http://127.0.0.1:{server.bound_port}/api/v1/telemetry",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
                result = json.loads(proc.stdout.strip())
                self.assertTrue(result["ok"])
                self.assertEqual(result["stored"], 1)

                entries = store.active_entries()
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["conversationId"], "remote-cid-1")
                self.assertEqual(entries[0]["host"], "lab-a100")
                self.assertEqual(entries[0]["status"], RUNNING_STATUS)
                self.assertEqual(entries[0]["contextUsedTokens"], 2200)
                self.assertEqual(entries[0]["latestToolName"], "run_command")
        finally:
            server.stop()


if __name__ == "__main__":
    unittest.main()
