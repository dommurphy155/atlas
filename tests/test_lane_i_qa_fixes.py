"""Lane I QA fixes: HEAD, /api SPA 404, live probe resilience,
session-GET DB locking, split-pane rate budgets, harness detection
cache, memory-cache bounds, legacy-unkeyed audit chain."""
from __future__ import annotations

import json
import sqlite3
import time
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# HEAD + /api SPA 404
# ---------------------------------------------------------------------------
@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    return TestClient(app, raise_server_exceptions=False)


def test_head_health_is_get_without_body(client):
    get = client.get("/api/health")
    head = client.head("/api/health")
    assert get.status_code == 200
    assert head.status_code == 200  # was 405
    assert head.content == b""
    assert head.headers.get("content-length") == str(len(get.content))


def test_api_namespace_is_json_404_not_spa_shell(client):
    for path in ("/api", "/api/", "/api/nope", "/atlas/api/nope"):
        r = client.get(path)
        assert r.status_code == 404, path
        assert "application/json" in r.headers.get("content-type", "")
        assert b"<!doctype html>" not in r.content.lower()
    head = client.head("/api/nope")
    assert head.status_code == 404 and head.content == b""


def test_head_spa_shell(client):
    from dashboard.api.config import WEB_DIST
    if not (WEB_DIST / "index.html").exists():
        pytest.skip("no built dist")
    head = client.head("/")
    assert head.status_code == 200
    assert head.content == b""


# ---------------------------------------------------------------------------
# Live false proxy-down: probe resilience
# ---------------------------------------------------------------------------
@pytest.fixture()
def pc(monkeypatch):
    from dashboard.api.services import proxy_client as _pc
    _pc._reset_caches()
    yield _pc
    _pc._reset_caches()


def _probe_map(pc, monkeypatch, mapping):
    monkeypatch.setattr(pc, "_get",
                        lambda path, timeout=3.0: mapping[path])


def test_live_summary_health_failure_but_keys_answer_is_reachable(pc, monkeypatch):
    _probe_map(pc, monkeypatch, {
        "/health": (None, "timeout"),
        "/health/keys": ({"summary": {"total": 3, "healthy": 2}}, None),
        "/": ({"service": "Atlas Proxy", "provider": "kilo"}, None),
    })
    out = pc.live_summary()
    assert out["reachable"] is True
    assert out["proxy_error"] == "timeout"  # honest, not hidden
    assert out["keys"]["healthy"] == 2


def test_live_summary_transient_failure_serves_last_good_stale(pc, monkeypatch):
    _probe_map(pc, monkeypatch, {
        "/health": ({"status": "ok", "listen": "127.0.0.1:8788"}, None),
        "/health/keys": ({"summary": {"total": 1, "healthy": 1}}, None),
        "/": ({"service": "Atlas Proxy"}, None),
    })
    good = pc.live_summary()
    assert good["reachable"] is True and good["stale"] is False
    pc._cache.clear()  # TTL lapse, last-good retained
    _probe_map(pc, monkeypatch, {
        "/health": (None, "unreachable"),
        "/health/keys": (None, "unreachable"),
        "/": (None, "unreachable"),
    })
    out = pc.live_summary()
    assert out["reachable"] is True  # no false down flap
    assert out["stale"] is True
    assert out["checked_at"] == good["checked_at"]
    # Past the grace window, down is reported as down.
    pc._cache.clear()
    pc._last_good = (time.monotonic() - pc._STALE_GRACE_SECONDS - 1,
                     pc._last_good[1])
    out = pc.live_summary()
    assert out["reachable"] is False and out["stale"] is False


def test_push_live_frame_carries_proxy_state(monkeypatch):
    from dashboard.api.routers import monitor
    frames = {}
    from dashboard.api.services.chat import events
    monkeypatch.setattr(events.hub, "has_topic_subscribers", lambda: True)
    monkeypatch.setattr(events.hub, "publish_topic",
                        lambda topic, data: frames.update({topic: data}))
    monkeypatch.setattr(monitor.proxy_client, "live_summary",
                        lambda: {"reachable": True, "keys": {}})
    monitor._push_live()
    # The missing proxy key was the false "proxy down" (frame overwrote
    # REST state with undefined every 2s).
    assert frames["live"]["proxy"]["reachable"] is True


# ---------------------------------------------------------------------------
# Session GET database locked
# ---------------------------------------------------------------------------
def test_get_valid_session_touch_failure_never_fails_the_read(_db_env, monkeypatch):
    from dashboard.api import db, security
    ts = db.now()
    with db.write_lock() as conn:
        conn.execute(
            "INSERT INTO sessions (id, created_at, last_seen, expires_at,"
            " ip, user_agent, revoked) VALUES (?,?,?,?,?,?,0)",
            (security._hash_token("tok"), ts, ts - 120, ts + 3600,
             "127.0.0.1", "test"))
    # Simulate the locked DB that used to 500 the GET.
    def locked():
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(db, "write_lock", locked)
    sess = security.get_valid_session("tok")
    assert sess is not None and sess["ip"] == "127.0.0.1"


def test_read_connect_refuses_writes(_db_env):
    from dashboard.api import db
    with db.read_connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM sessions")


# ---------------------------------------------------------------------------
# Rate budgets / memory bounds
# ---------------------------------------------------------------------------
def _fake_request(ip, path="/api/chat/sessions/{sid}"):
    return SimpleNamespace(
        client=SimpleNamespace(host=ip),
        headers={},
        scope={"route": SimpleNamespace(path=path), "path": path},
        cookies={},
        state=SimpleNamespace(),
    )


def test_memory_rate_buckets_hard_bounded():
    from dashboard.api import deps
    deps._memory_buckets.clear()
    for i in range(900):
        deps.rate_limit_memory(_fake_request(f"10.0.{i // 250}.{i % 250}"),
                               600, window=60)
    assert len(deps._memory_buckets) <= 512
    deps._memory_buckets.clear()


def test_split_pane_session_budget():
    # 4 panes opening/switching sessions must fit one per-IP budget.
    from dashboard.api import deps
    deps._memory_buckets.clear()
    req = _fake_request("127.0.0.1")
    for _ in range(600):
        deps.rate_limit_memory(req, 600, window=60)
    with pytest.raises(Exception) as exc:
        deps.rate_limit_memory(req, 600, window=60)
    assert getattr(exc.value, "status_code", None) == 429
    deps._memory_buckets.clear()


# ---------------------------------------------------------------------------
# Harness detection cache
# ---------------------------------------------------------------------------
def test_harness_overview_cached_parallel_and_invalidated(monkeypatch):
    from dashboard.api.services import harness_service as hs
    hs.invalidate_overview()
    calls = []

    def fake_status(name, deep=False):
        calls.append((name, deep))
        time.sleep(0.05)
        return {"name": name, "installed": True, "configured": True,
                "active": deep}

    monkeypatch.setattr(hs, "list_harnesses",
                        lambda: ["claude", "codex", "hermes", "opencode", "pi"])
    monkeypatch.setattr(hs, "status", fake_status)
    from dashboard.api.services import proxy_client, runtime_service
    monkeypatch.setattr(proxy_client, "live_summary",
                        lambda: {"reachable": True, "proxy": {"status": "ok"}})
    monkeypatch.setattr(runtime_service, "status", lambda: {"running": True})

    t0 = time.monotonic()
    first = hs.overview()
    elapsed = time.monotonic() - t0
    assert first["summary"]["total"] == 5 and first["stale"] is False
    assert elapsed < 0.2  # parallel, not 5 x 50ms serial
    second = hs.overview()
    assert len(calls) == 5  # fresh cache: no re-detect
    assert second["checked_at"] == first["checked_at"]
    hs.overview(deep=True)  # explicit tests always run live
    assert len(calls) == 10
    hs.invalidate_overview()
    hs.overview()
    assert len(calls) == 15
    hs.invalidate_overview()


# ---------------------------------------------------------------------------
# Audit chain: legacy unkeyed prefix
# ---------------------------------------------------------------------------
def _seed_audit(_db_env, monkeypatch):
    from dashboard.api import db, security
    monkeypatch.setattr(security, "AUDIT_ANCHOR_PATH", _db_env / "anchor.json")
    monkeypatch.setattr(security, "AUDIT_HMAC_KEY", b"")
    security._UNKEYED_AUDIT_WARNED = True
    security.audit("admin_created", "admin", "127.0.0.1", "")
    security.audit("login_success", "admin", "127.0.0.1", "")
    # Key configured later; sealed segment restarts from prev="".
    monkeypatch.setattr(security, "AUDIT_HMAC_KEY",
                        b"unit-test-audit-key-32-bytes!!")
    security.audit("login_success", "admin", "127.0.0.1", "")
    security.audit("password_changed", "admin", "127.0.0.1", "revoked=1")
    return db, security


def test_audit_legacy_unkeyed_prefix_named_not_broken(_db_env, monkeypatch):
    _db, security = _seed_audit(_db_env, monkeypatch)
    d = security.verify_audit_chain_detail()
    assert d["state"] == "legacy_unkeyed"
    assert d["ok"] is False  # prefix is unverifiable, never claimed ok
    assert d["verified_from"] == 3
    assert d["legacy_until"] == 2
    assert d["unkeyed_count"] == 2
    assert security.verify_audit_chain() == (False, 1, "legacy_unkeyed")


def test_audit_tamper_in_sealed_segment_still_broken(_db_env, monkeypatch):
    db, security = _seed_audit(_db_env, monkeypatch)
    with db.write_lock() as conn:
        conn.execute("UPDATE audit_log SET detail='forged' WHERE id=4")
    d = security.verify_audit_chain_detail()
    assert d["state"] == "broken" and d["broken_at"] == 4


def test_audit_anchor_mismatch_still_broken(_db_env, monkeypatch):
    _db, security = _seed_audit(_db_env, monkeypatch)
    anchor = json.loads((_db_env / "anchor.json").read_text())
    anchor["last_id"] = 99
    (_db_env / "anchor.json").write_text(json.dumps(anchor))
    d = security.verify_audit_chain_detail()
    assert d["state"] == "broken"


def test_audit_fully_sealed_chain_ok(_db_env, monkeypatch):
    from dashboard.api import security
    monkeypatch.setattr(security, "AUDIT_ANCHOR_PATH", _db_env / "anchor.json")
    monkeypatch.setattr(security, "AUDIT_HMAC_KEY",
                        b"unit-test-audit-key-32-bytes!!")
    security.audit("e1", "admin", "127.0.0.1", "")
    security.audit("e2", "admin", "127.0.0.1", "")
    d = security.verify_audit_chain_detail()
    assert d["ok"] is True and d["state"] == "ok" and d["verified_from"] == 1
