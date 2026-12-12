"""Localhost HTTP receiver for remote ``ssh-agy-cli`` telemetry pushes.

Remote machines running ``agy`` over SSH forward a port back to this machine
(e.g. ``ssh -R 18926:127.0.0.1:18926 user@host``) and POST lightweight session
snapshots to ``http://127.0.0.1:18926/api/v1/telemetry``.

The server strictly binds to ``127.0.0.1`` and optionally verifies a shared
``X-Agy-Pet-Token`` header when ``agy.remote_bridge_token`` is configured.
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_REMOTE_BRIDGE_PORT = 18926
REMOTE_SESSION_TTL_SECONDS = 90.0
MAX_BODY_BYTES = 512 * 1024
MAX_STORED_SESSIONS = 32


class RemoteTelemetryStore:
    """Thread-safe in-memory store for snapshots pushed by remote ``ssh-agy-cli``."""

    def __init__(self, *, ttl_seconds: float = REMOTE_SESSION_TTL_SECONDS) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def ingest(self, payload: dict[str, Any], *, now_ms: int | None = None) -> int:
        """Store one payload (single session or ``sessions`` list). Returns count stored."""
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        raw_items: list[dict[str, Any]] = []
        if isinstance(payload.get("sessions"), list):
            raw_items.extend(item for item in payload["sessions"] if isinstance(item, dict))
        elif isinstance(payload.get("active"), dict):
            raw_items.append(payload["active"])
            if isinstance(payload.get("conversations"), list):
                raw_items.extend(item for item in payload["conversations"] if isinstance(item, dict))
        elif payload.get("conversationId"):
            raw_items.append(payload)

        default_host = str(payload.get("host") or payload.get("hostname") or "").strip()
        stored = 0
        with self._lock:
            self._prune_locked(now)
            for item in raw_items:
                cid = str(item.get("conversationId") or "").strip()
                if not cid:
                    continue
                host = str(item.get("host") or item.get("hostname") or default_host).strip()
                key = f"{host}:{cid}" if host else cid
                existing = self._sessions.get(key) or {}
                merged = {**existing, **item}
                merged["conversationId"] = cid
                if host:
                    merged["host"] = host
                activity_ms = _coerce_ms(item.get("updatedMs") or item.get("lastActivityMs")) or now
                merged["updatedMs"] = max(activity_ms, _coerce_ms(existing.get("updatedMs")))
                merged["_receivedMs"] = now
                self._sessions[key] = merged
                stored += 1

            if len(self._sessions) > MAX_STORED_SESSIONS:
                ordered = sorted(
                    self._sessions.items(),
                    key=lambda kv: (kv[1].get("_receivedMs", 0), kv[1].get("updatedMs", 0)),
                    reverse=True,
                )
                self._sessions = dict(ordered[:MAX_STORED_SESSIONS])
        return stored

    def _prune_locked(self, now_ms: int) -> None:
        cutoff = now_ms - int(self.ttl_seconds * 1000)
        stale = [k for k, v in self._sessions.items() if int(v.get("_receivedMs", 0)) < cutoff]
        for key in stale:
            self._sessions.pop(key, None)

    def active_entries(self, *, now_ms: int | None = None) -> list[dict[str, Any]]:
        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        with self._lock:
            self._prune_locked(now)
            entries = [dict(v) for v in self._sessions.values()]
        entries.sort(
            key=lambda e: (_is_running_status(str(e.get("status") or "")), int(e.get("updatedMs") or 0)),
            reverse=True,
        )
        return entries

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()


def _coerce_ms(value: object) -> int:
    try:
        num = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def _is_running_status(status: str) -> bool:
    upper = status.upper()
    return "RUNNING" in upper


class RemoteBridgeServer:
    """Background localhost HTTP server feeding a ``RemoteTelemetryStore``."""

    def __init__(
        self,
        store: RemoteTelemetryStore,
        *,
        host: str = "127.0.0.1",
        port: int = DEFAULT_REMOTE_BRIDGE_PORT,
        token: str = "",
        on_update: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.host = host
        self.port = int(port)
        self.token = str(token or "")
        self._on_update = on_update
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.port

    def start(self) -> bool:
        if self._httpd is not None:
            return True
        store = self.store
        expected_token = self.token
        on_update = self._on_update

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                LOGGER.debug("remote-bridge: " + format, *args)

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _authorized(self) -> bool:
                if not expected_token:
                    return True
                provided = self.headers.get("X-Agy-Pet-Token") or ""
                if not provided:
                    auth = self.headers.get("Authorization") or ""
                    if auth.lower().startswith("bearer "):
                        provided = auth[7:].strip()
                return hmac.compare_digest(provided, expected_token)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/") in ("", "/health", "/api/v1/health"):
                    self._send_json(200, {"ok": True, "service": "agy-pet-remote-bridge"})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path.rstrip("/") not in ("/api/v1/telemetry", "/telemetry"):
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                if not self._authorized():
                    self._send_json(401, {"ok": False, "error": "unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = -1
                if length <= 0 or length > MAX_BODY_BYTES:
                    self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                    return
                try:
                    raw = self.rfile.read(length)
                    payload = json.loads(raw.decode("utf-8"))
                except (OSError, UnicodeDecodeError, ValueError):
                    self._send_json(400, {"ok": False, "error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"ok": False, "error": "payload_must_be_object"})
                    return
                count = store.ingest(payload)
                if count > 0 and on_update is not None:
                    try:
                        on_update()
                    except Exception:
                        LOGGER.exception("remote-bridge on_update callback failed")
                self._send_json(200, {"ok": True, "stored": count})

        try:
            self._httpd = ThreadingHTTPServer((self.host, self.port), Handler)
            self._httpd.daemon_threads = True
        except OSError as exc:
            LOGGER.warning("remote bridge failed to bind %s:%s: %s", self.host, self.port, exc)
            self._httpd = None
            return False

        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.5},
            name="agy-remote-bridge",
            daemon=True,
        )
        self._thread.start()
        LOGGER.info("remote bridge listening on http://%s:%d", self.host, self.bound_port)
        return True

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except OSError:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
