"""Dashboard-independent local backend for the Atlas TUI.

The TUI must work on a machine where the web dashboard was never
configured: no dashboard service, no dashboard account, no session.
So locally it does not speak HTTP to the dashboard at all:

- Overview / Providers / Settings / Monitoring / Logs read Atlas state
  directly — proxy HTTP on 127.0.0.1:8788 (health/keys), config files
  (``runtime_provider.json``, ``.env``), and the proxy log file — via
  the same service-layer functions the dashboard wraps
  (``dashboard.api.services.*`` imported as a library, never the
  FastAPI app or its auth).
- Chat / Multi-Chat import the chat/room service layer as a library
  and run harness turns in-process (own event-loop thread), sharing
  the same SQLite state the web UI uses when it exists. No dashboard
  process needs to be running; if it is, both see the same rows.
- Identity: local shell access is the credential (same trust model as
  the old loopback session). Rows are stamped with the stable
  single-admin owner key when an admin exists, else a local owner, so
  TUI-created chats/rooms remain visible to the web UI later.

Remote mode (``ATLAS_TUI_URL`` set) still uses ``AtlasClient`` HTTP.
"""
from __future__ import annotations

import asyncio
import os
import threading
from typing import Any


class LocalBackend:
    """Same surface as AtlasClient, served in-process. No auth."""

    username = "local"
    csrf = ""

    def __init__(self) -> None:
        self._booted = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._room_service: Any = None

    # -- boot --------------------------------------------------------------
    def _boot(self) -> None:
        """Idempotent: DB schema + log tail, like dashboard startup but
        without the web app. Safe when dashboard never configured —
        creates only Atlas's own data dir/DB if absent."""
        if self._booted:
            return
        from dashboard.api import db
        from dashboard.api.services import log_service
        db.init_db()
        log_service.bootstrap()
        # Additive chat/room tables (IF NOT EXISTS). Deliberately no
        # reconcile/prune: a dashboard may be running turns right now.
        from dashboard.api.services.chat import store as chat_store
        from dashboard.api.services.room import store as room_store
        chat_store.init_chat_tables()
        room_store.init_room_tables()
        self._booted = True

    def _owner(self) -> str:
        self._boot()
        from dashboard.api.services.chat import store
        return store.owner_key() or "local-tui"

    # AtlasClient compatibility: local mode is always "logged in".
    def local_login(self) -> bool:
        try:
            self._boot()
            return True
        except Exception:
            return False

    def login_from_env(self) -> bool:
        return self.local_login()

    def login(self, username: str, password: str) -> dict:
        return {"ok": True, "username": "local"}

    # -- overview / monitoring (direct state, no dashboard) -----------------
    def overview(self) -> dict:
        self._boot()
        from dashboard.api import security
        from dashboard.api.services import (analytics_service,
                                            config_service, log_service,
                                            proxy_client, runtime_service)
        log_service.poll()
        live = proxy_client.live_summary()
        detail = (proxy_client.key_health() or {}).get("keys", []) or []
        detail = [d for d in detail if isinstance(d, dict)]
        lat = [d["last_latency_ms"] for d in detail
               if d.get("last_latency_ms")]
        total_req = sum(d.get("total_requests", 0) for d in detail)
        total_err = sum(d.get("total_errors", 0) for d in detail)
        tail = log_service.TAIL.summary()
        try:
            audit = security.recent_audit(8)
        except Exception:
            audit = []
        return {
            "live": live,
            "runtime": runtime_service.status(),
            "config": config_service.resolved(),
            "runtime_provider": config_service.read_runtime_provider(),
            "metrics": {
                "active_requests": live["keys"]["in_flight"],
                "total_requests": total_req,
                "avg_latency_ms": (round(sum(lat) / len(lat), 1)
                                   if lat else None),
                "error_rate_pct": (round(total_err / total_req * 100, 2)
                                   if total_req else 0.0),
                "session_requests": tail["total"],
                "session_failed": tail["failed"],
            },
            "series": analytics_service.series(hours=3, bucket=300),
            "models": analytics_service.model_usage(6),
            "errors": log_service.TAIL.recent_errors(5),
            "audit": audit,
            "dashboard": "not required (local mode)",
        }

    def harness_usage(self) -> dict:
        self._boot()
        from dashboard.api.services import analytics_service
        return analytics_service.harness_usage(self._owner())

    def live(self) -> dict:
        self._boot()
        from dashboard.api.services import log_service, proxy_client
        log_service.poll()
        return {"requests": log_service.TAIL.requests(limit=120),
                "summary": log_service.TAIL.summary(),
                "proxy": proxy_client.live_summary()}

    def logs(self) -> dict:
        self._boot()
        from dashboard.api.services import log_service
        log_service.poll()
        return {"lines": log_service.TAIL.raw_lines(limit=200),
                "levels": ["DEBUG", "INFO", "WARNING", "ERROR", "SUCCESS"]}

    # -- chat (service layer in-process) -------------------------------------
    def _chat_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            threading.Thread(target=self._loop.run_forever, daemon=True,
                             name="tui-chat-loop").start()
        return self._loop

    def sessions(self, agent: str, limit: int = 30) -> dict:
        owner = self._owner()
        from dashboard.api.services.chat import store
        rows = store.list_sessions(agent=agent, owner=owner)
        # Ownerless legacy rows belong to the single admin too.
        if owner != "local-tui":
            seen = {r["id"] for r in rows}
            rows += [r for r in store.list_sessions(agent=agent)
                     if r["id"] not in seen
                     and store.may_mutate(r["id"], owner)]
            rows.sort(key=lambda r: r.get("updated_at", 0), reverse=True)
        return {"sessions": rows[:limit]}

    def session(self, sid: str) -> dict:
        self._boot()
        from dashboard.api.services.chat import runtime, store
        sess = store.get_session(sid)
        if sess is None:
            raise RuntimeError("unknown session")
        sess["permission_mode"] = store.session_permission_mode(sess)
        return {"session": sess,
                "messages": store.list_messages(sid, limit=400),
                "busy": sid in runtime.busy_ids()}

    def new_session(self, agent: str) -> dict:
        owner = self._owner()
        from dashboard.api.services.chat import folders, store
        created = store.create_session(
            agent, cwd=folders.default_folder(owner), owner=owner)
        return {"session": created, "id": created["id"]}

    def send_message(self, sid: str, content: str) -> dict:
        self._boot()
        from dashboard.api.services.chat import runtime

        async def _run() -> None:
            if not await runtime.try_begin(sid):
                raise RuntimeError("a turn is already running")
            try:
                await runtime.send(sid, content)
            finally:
                runtime.release(sid)

        # Fire-and-forget on the chat loop; UI polls session() for busy.
        asyncio.run_coroutine_threadsafe(_run(), self._chat_loop())
        return {"ok": True, "queued": True, "session_id": sid}

    # -- room (service layer in-process) --------------------------------------
    def _room(self) -> Any:
        self._boot()
        if self._room_service is None:
            from dashboard.api.services.room.service import RoomService
            self._room_service = RoomService()
        return self._room_service

    def rooms(self) -> dict:
        return self._room().list_rooms(self._owner(), "", False, 50, 0)

    def room_create(self, title: str, cwd: str = "") -> dict:
        import os
        return self._room().create_room(
            self._owner(), title or "New room",
            cwd or os.getcwd(), None, None)

    def room_timeline(self, room_id: str) -> dict:
        return self._room().get_timeline(self._owner(), room_id, 0, 200)

    def room_detail(self, room_id: str) -> dict:
        return self._room().get_room(self._owner(), room_id)

    def room_tasks(self, room_id: str) -> dict:
        return self._room().list_tasks(self._owner(), room_id)

    def room_approvals(self, room_id: str) -> dict:
        return self._room().list_approvals(self._owner(), room_id, "")

    def room_post(self, room_id: str, content: str) -> dict:
        from dashboard.api.routers.room import parse_mentions
        mentions, unknown, routed = parse_mentions(content)
        return self._room().post_human_message(
            self._owner(), room_id, content, mentions, unknown, routed,
            None)

    def room_approval(self, room_id: str, approval_id: str,
                      decision: str) -> dict:
        # UI sends allow/deny; service maps allow_once/always/deny.
        mapped = {"allow": "allow_once"}.get(decision, decision)
        return self._room().resolve_approval(
            self._owner(), room_id, approval_id, mapped)

    def room_stop_all(self, room_id: str) -> dict:
        return self._room().stop_all(self._owner(), room_id)


def make_backend() -> Any:
    """Local by default; HTTP only when ATLAS_TUI_URL points remote."""
    if os.environ.get("ATLAS_TUI_URL"):
        from .client import AtlasClient
        return AtlasClient()
    return LocalBackend()
