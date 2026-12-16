"""Critic swarm3 remaining-top-issues backend contracts.

Proxy-down fail-fast send, /chat/agents proxy truth, non-consecutive
log spam collapse, notification backlog limit.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

# Router imports at module top under a warnings guard: importing
# them inside a test trips filterwarnings=error on a third-party
# (opentelemetry) DeprecationWarning, same as test_critic_batch3.
import warnings  # noqa: E402

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from dashboard.api.routers.chat_pkg import discovery, meta  # noqa: E402
    from dashboard.api.routers.chat_pkg import sessions as sessions_router  # noqa: E402
    from dashboard.api.services import proxy_client  # noqa: E402
    from dashboard.api.services.chat import store  # noqa: E402
    from dashboard.api.services.log_service import LogTail  # noqa: E402


def _tail(tmp_path):
    return LogTail(tmp_path / "proxy.log")


def test_log_spam_collapses_nonconsecutive(tmp_path):
    t = _tail(tmp_path)
    for i in range(4):
        t._ingest(f"11:57:0{i}  INFO    health check ok keys=1174 healthy=117{i}")
        t._ingest(f"11:57:0{i}  INFO    ▶ aa11b{i} OPENAI model-{i} provider=kilo")
    lines = t.raw_lines()
    health = [l for l in lines if "health check" in l["msg"]]
    assert len(health) == 1, lines
    assert health[0]["count"] == 4
    assert health[0]["first_ts"] < health[0]["ts"]


def test_log_collapse_keeps_status_codes_distinct(tmp_path):
    t = _tail(tmp_path)
    t._ingest("11:57:05  WARN    req=aa11bb key_idx=1 upstream rejected status=400 x")
    t._ingest("11:57:06  WARN    req=cc22dd key_idx=2 upstream rejected status=500 x")
    t._ingest("11:57:07  WARN    req=dd33ee key_idx=3 upstream rejected status=400 x")
    lines = [l for l in t.raw_lines() if "upstream rejected" in l["msg"]]
    assert len(lines) == 2, lines
    by_status = {l["msg"].split("status=")[1][:3]: l["count"] for l in lines}
    assert by_status == {"400": 2, "500": 1}


def test_proxy_reachable_probe(monkeypatch):
    monkeypatch.setattr(proxy_client, "_get",
                        lambda path, timeout=3.0: ({"status": "ok"}, None))
    assert proxy_client.reachable(timeout=0.1) is True
    monkeypatch.setattr(proxy_client, "_get",
                        lambda path, timeout=3.0: (None, "unreachable"))
    assert proxy_client.reachable(timeout=0.1) is False


def test_send_fails_fast_when_proxy_down(tmp_path, monkeypatch):
    from dashboard.api import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    from _chat_helpers import signed_in_client

    client = signed_in_client("Swarm3-Test-Pw-123!", step_up=True)
    created = client.post("/api/chat/sessions", json={"agent": "claude"})
    assert created.status_code == 200, created.text
    sid = created.json()["session"]["id"]

    class _Adapter:
        def config_state(self):
            return {"points_at_proxy": True}

    monkeypatch.setattr(sessions_router.harness_service, "_adapter",
                        lambda name: _Adapter())
    monkeypatch.setattr(sessions_router.proxy_client, "reachable",
                        lambda timeout=1.0: False)
    r = client.post(f"/api/chat/sessions/{sid}/message",
                    json={"content": "hello while proxy down"})
    assert r.status_code == 503, r.text
    assert "proxy is stopped" in r.text
    assert "not sent" in r.text
    # Nothing stored: resending after Start cannot duplicate.
    assert store.list_messages(sid) == []

    # Agent with its own auth is not blocked by a dead proxy probe
    # (it fails later only if it truly cannot run). We assert the
    # gate itself by flipping points_at_proxy off and checking the
    # 503 is gone — the turn may then run/fail in background.
    class _OwnAuth:
        def config_state(self):
            return {"points_at_proxy": False}

    monkeypatch.setattr(sessions_router.harness_service, "_adapter",
                        lambda name: _OwnAuth())

    async def _noop_send(*a, **k):
        return None

    async def _begin(_sid):
        return True

    monkeypatch.setattr(sessions_router.agent_svc, "send", _noop_send)
    monkeypatch.setattr(sessions_router.agent_svc, "try_begin", _begin)
    monkeypatch.setattr(sessions_router.agent_svc, "release",
                        lambda _sid: None)
    r2 = client.post(f"/api/chat/sessions/{sid}/message",
                     json={"content": "own auth path"})
    assert r2.status_code != 503, r2.text


def test_agents_endpoint_reports_proxy(monkeypatch):
    monkeypatch.setattr(discovery, "require_session", lambda req: None)
    monkeypatch.setattr(discovery, "rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(discovery.proxy_client, "reachable",
                        lambda timeout=1.0: False)
    monkeypatch.setattr(discovery.runtime_service, "status",
                        lambda: {"running": False})
    out = discovery.agents(None)
    assert out["proxy"] == {"reachable": False, "running": False}
    assert isinstance(out["agents"], list)


def test_notifications_limit_reaches_store(monkeypatch):
    seen = {}
    monkeypatch.setattr(meta, "require_session", lambda req: None)
    monkeypatch.setattr(meta, "rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(meta.store, "list_notifications",
                        lambda limit=50: seen.update(limit=limit) or [])
    out = meta.notifications(None, limit=200)
    assert seen["limit"] == 200
    assert out == {"notifications": [], "unread": 0}
