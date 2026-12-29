"""Idle burn + session-cap fixes.

* Topic snapshots are not built when nobody subscribes.
* raw_lines collapse key is computed on ingest, never leaked.
* Idle harness processes are reaped (busy ones never).
* Session cap prunes stale rows and never evicts an active user
  to satisfy sandbox/test login churn.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dashboard.api import db, security  # noqa: E402
from dashboard.api.routers import monitor  # noqa: E402
from dashboard.api.services import log_service  # noqa: E402
from dashboard.api.services.chat import runtime  # noqa: E402
from dashboard.api.services.chat.events import Client, hub  # noqa: E402


def test_push_builds_nothing_without_subscribers(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("snapshot built for nobody")
    monkeypatch.setattr(log_service.TAIL, "requests", boom)
    monkeypatch.setattr(log_service.TAIL, "raw_lines", boom)
    assert not hub.has_topic_subscribers()
    monitor._push_live()   # must not raise / build
    monitor._push_logs()


def test_push_delivers_with_subscriber():
    client = Client()
    hub.register(client)
    try:
        asyncio.run(hub.subscribe(client, "__topics__"))
        assert hub.has_topic_subscribers()
        monitor._push_logs()
        frame = client.queue.get_nowait()
        assert frame["topic"] == "logs"
    finally:
        hub.unregister(client)


def test_raw_lines_collapse_and_no_internal_key(tmp_path):
    tail = log_service.LogTail(tmp_path / "x.log")
    for i in range(50):
        tail._ingest(
            f"12:00:{i % 60:02d} INFO req={i:08x} health status=200 {i}ms")
    tail._ingest("12:01:00 ERROR req=abcdef12 boom status=500")
    lines = tail.raw_lines(limit=250)
    assert len(lines) == 2
    assert max(l["count"] for l in lines) == 50
    assert all("_ck" not in l for l in lines)


class _FakeProc:
    returncode = None
    stdin = None

    async def wait(self):
        self.returncode = 0
        return 0


def test_reap_idle_only_reaps_idle_not_busy():
    async def run():
        idle = runtime.Session("idle-sid")
        idle.proc = _FakeProc()  # type: ignore[assignment]
        idle._last_active = time.monotonic() - 7200
        busy = runtime.Session("busy-sid")
        busy.proc = _FakeProc()  # type: ignore[assignment]
        busy.busy = True
        busy._last_active = time.monotonic() - 7200
        fresh = runtime.Session("fresh-sid")
        fresh.proc = _FakeProc()  # type: ignore[assignment]
        runtime._sessions.update(
            {"idle-sid": idle, "busy-sid": busy, "fresh-sid": fresh})
        try:
            reaped = await runtime.reap_idle(idle_seconds=2700)
            assert reaped == ["idle-sid"]
            assert idle.proc is None and not idle._closed  # resumable
            assert busy.proc is not None and fresh.proc is not None
        finally:
            for sid in ("idle-sid", "busy-sid", "fresh-sid"):
                runtime._sessions.pop(sid, None)
    asyncio.run(run())


def _backdate(sid: str, seconds: int) -> None:
    with db.connect() as conn:
        conn.execute(
            "UPDATE sessions SET last_seen = last_seen - ? WHERE id = ?",
            (seconds, security._hash_token(sid)))


def test_session_cap_never_kicks_active_user(_db_env):
    dominic = security.create_session("82.6.241.114", "iPad Safari")
    _backdate(dominic, 120)  # active 2 minutes ago
    for _ in range(10):  # sandbox/test login churn, same ip+ua
        security.create_session("127.0.0.1", "pytest")
    assert security.get_valid_session(dominic) is not None


def test_session_cap_prunes_idle_stale(_db_env):
    stale = [security.create_session("10.0.0.1", "old") for _ in range(5)]
    for sid in stale:
        _backdate(sid, security.SESSION_IDLE_SECONDS + 60)
    fresh = security.create_session("82.6.241.114", "iPad Safari")
    assert security.get_valid_session(fresh) is not None
    with db.connect() as conn:
        live = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE revoked = 0"
        ).fetchone()["n"]
    assert live == 1  # all stale pruned, fresh kept
