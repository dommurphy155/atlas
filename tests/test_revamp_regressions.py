"""Regression tests for the revamp fixes (swarm P0/P2):

- streamed body cap aborts BEFORE the handler mutates anything (413, no row)
- terminal cap is per-owner (foreign/dead PTYs cannot starve an owner)
- shell validation resolves against existing candidates only
- chat settings writes are allowlisted
- message dedupe is consecutive-only (legit repeats survive)
- Codex env_key dummy supply (child_env) + auth-source preflight categorisation
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


# ---------------------------------------------------------------------------
# Body cap must abort before execution
# ---------------------------------------------------------------------------
def test_oversized_body_never_reaches_handler(tmp_path, monkeypatch):
    """Hermetic body-cap test: patch the live config value, never purge modules."""
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from fastapi.testclient import TestClient
    from dashboard.api import config as api_config
    from dashboard.api import db
    from dashboard.api.main import app

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db", raising=False)
    monkeypatch.setattr(api_config, "MAX_BODY_BYTES", 1024)
    # Hermetic vs ambient service env: TestClient runs lifespan _startup(),
    # which fail-closes when PUBLIC_TLS=1 (service env) lacks keys. Pin the
    # config-module values the startup path actually reads.
    monkeypatch.setattr(api_config, "PUBLIC_TLS", False, raising=False)
    monkeypatch.setattr(api_config, "TOTP_ENCRYPTION_KEY", b"test-totp-key-for-tests-only-32b", raising=False)
    monkeypatch.setattr(api_config, "AUDIT_HMAC_KEY", b"test-audit-key-for-tests-only", raising=False)
    from dashboard.api import security as _sec
    monkeypatch.setattr(_sec, "TOTP_ENCRYPTION_KEY", b"test-totp-key-for-tests-only-32b", raising=False)
    monkeypatch.setattr(_sec, "AUDIT_HMAC_KEY", b"test-audit-key-for-tests-only", raising=False)
    db.init_db()
    marker = {"ran": False}

    @app.post("/_test_mutate")
    def _mutate(payload: dict):
        marker["ran"] = True
        with db.connect() as conn:
            conn.execute(
                "INSERT INTO audit_log (ts,event,actor,ip,detail,hmac) "
                "VALUES (1,'should_not_exist','','','', '')")
        return {"ok": True}

    big = {"data": "x" * 5000}
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post("/_test_mutate", json=big)
    assert r.status_code == 413, r.text
    assert marker["ran"] is False  # handler body never executed
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE event='should_not_exist'"
        ).fetchone()
    assert row["n"] == 0


# ---------------------------------------------------------------------------
# Terminal per-owner cap + dead reap
# ---------------------------------------------------------------------------
def test_terminal_cap_is_per_owner_and_reaps_dead(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api.services.chat import terminal as term_svc
    from dashboard.api.services.chat import store

    store.init_chat_tables()
    store.set_settings({"terminal_max": "2"})
    term_svc._terminals.clear()
    try:
        # Foreign owner fills HIS cap (2); the registry now holds 2 foreign
        # PTYs - alice must still get her own budget (pre-fix: global cap).
        for _ in range(2):
            r = term_svc.create(cwd="/tmp", shell="/bin/bash", owner="bob")
            assert r["ok"], r
        # Alice still gets her own budget.
        r = term_svc.create(cwd="/tmp", shell="/bin/bash", owner="alice")
        assert r["ok"], r
        r2 = term_svc.create(cwd="/tmp", shell="/bin/bash", owner="alice")
        assert r2["ok"], r2
        r3 = term_svc.create(cwd="/tmp", shell="/bin/bash", owner="alice")
        assert not r3["ok"] and r3.get("code") == "owner_limit", r3
        # A dead entry frees its owner's slot on next create (reap).
        dead_tid = next(tid for tid, t in term_svc._terminals.items()
                        if t.owner == "alice")
        term_svc._terminals[dead_tid].alive = False
        r4 = term_svc.create(cwd="/tmp", shell="/bin/bash", owner="alice")
        assert r4["ok"], r4
    finally:
        term_svc.kill_all()


def test_shell_resolution_rejects_missing_and_arbitrary(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api.routers.chat import _resolve_shell

    assert _resolve_shell("bash")  # exists as a candidate
    assert _resolve_shell("/bin/bash") or _resolve_shell("/usr/bin/bash")
    assert _resolve_shell("") == ""
    assert _resolve_shell("definitely-not-a-shell-xyz") == ""
    assert _resolve_shell("/usr/bin/definitely-not-a-shell-xyz") == ""
    assert _resolve_shell("/bin/echo") == ""  # exists, but not a shell candidate


# ---------------------------------------------------------------------------
# Settings allowlist (via the authed TestClient pattern from the extra suite)
# ---------------------------------------------------------------------------
CLIENT_IP = "testclient"


def _signed_in(store_env, monkeypatch, password="pw-Extra-Test123!"):
    from fastapi.testclient import TestClient
    from dashboard.api import security
    from dashboard.api import db as _db
    from dashboard.api.main import app

    security.create_admin("admin", password)
    sid = security.create_session(CLIENT_IP, "pytest")
    with _db.connect() as conn:
        csrf = conn.execute(
            "SELECT csrf_token FROM sessions WHERE id = ?",
            (security._hash_token(sid),),
        ).fetchone()["csrf_token"]
        conn.execute("UPDATE sessions SET reauth_at = ? WHERE id = ?",
                     (_db.now(), security._hash_token(sid)))
    client = TestClient(app)
    client.cookies.set("atlas_session", sid)
    client.cookies.set("atlas_csrf", csrf)
    client.headers["x-csrf-token"] = csrf
    return client


def test_settings_unknown_key_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    client = _signed_in(store, monkeypatch)

    r = client.post("/api/chat/settings",
                    json={"values": {"evil_key": "1"}, "password": ""})
    assert r.status_code == 400, r.text
    assert "unknown setting" in r.text
    # Known key still works (notifications toggle needs no reauth).
    r2 = client.post("/api/chat/settings",
                     json={"values": {"notifications_enabled": "false"},
                           "password": ""})
    assert r2.status_code == 200, r2.text


def test_dedupe_consecutive_only(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    s = store.create_session("claude")
    sid = s["id"]
    store.add_message(sid, "user", "yes")
    store.add_message(sid, "assistant", "ok")
    store.add_message(sid, "user", "yes")   # legit repeat, non-consecutive
    store.add_message(sid, "user", "yes")   # consecutive duplicate -> removed
    removed = store.dedupe_messages(sid)
    assert removed == 1
    contents = [(m["role"], m["content"]) for m in store.list_messages(sid)]
    assert contents.count(("user", "yes")) == 2


def test_codex_child_env_supplies_dummy_only_when_env_key_declared(monkeypatch, tmp_path):
    """With an env_key provider config and no operator env var, the Codex
    child gets the Atlas dummy; Claude never sees OPENAI_API_KEY at all."""
    from dashboard.api.services.chat import providers

    codex_home = tmp_path / "codexhome"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model_provider = "mine"\n'
        '[model_providers.mine]\n'
        'env_key = "OPENAI_API_KEY"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert providers.codex_env_key_name() == "OPENAI_API_KEY"
    assert providers.codex_auth_source() == "env_key+dummy"
    codex_env = providers.child_env("codex")
    assert codex_env.get("OPENAI_API_KEY") == providers.ATLAS_DUMMY_KEY
    claude_env = providers.child_env("claude")
    assert "OPENAI_API_KEY" not in claude_env


def test_codex_authjson_shape_needs_no_injection(monkeypatch, tmp_path):
    """Installer shape (no env_key + auth.json): no dummy injected."""
    from dashboard.api.services.chat import providers

    codex_home = tmp_path / "codexhome2"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model_provider = "atlas"\n'
        '[model_providers.atlas]\n'
        'requires_openai_auth = false\n'
    )
    (codex_home / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    assert providers.codex_env_key_name() == ""
    assert providers.codex_auth_source() == "auth.json"
    assert "OPENAI_API_KEY" not in providers.child_env("codex")


def test_chunked_oversized_body_aborts_with_413(tmp_path, monkeypatch):
    """True chunked-style streamed body (no Content-Length): the streamed
    counter must abort with the 413 envelope, not a parser 400, and must not
    reach the handler. Hermetic: patch the live config value only."""
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import config as api_config
    from dashboard.api import db
    from dashboard.api.main import app

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db", raising=False)
    monkeypatch.setattr(api_config, "MAX_BODY_BYTES", 1024)
    monkeypatch.setattr(api_config, "PUBLIC_TLS", False, raising=False)
    monkeypatch.setattr(api_config, "TOTP_ENCRYPTION_KEY", b"test-totp-key-for-tests-only-32b", raising=False)
    monkeypatch.setattr(api_config, "AUDIT_HMAC_KEY", b"test-audit-key-for-tests-only", raising=False)
    db.init_db()

    import asyncio

    sent = {"status": None}

    async def receive():
        if not hasattr(receive, "_sent"):
            receive._sent = 0
        receive._sent += 1
        if receive._sent == 1:
            return {"type": "http.request", "body": b'{"data": "' + b"x" * 800, "more_body": True}
        return {"type": "http.request", "body": b"x" * 800 + b'"}', "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]

    scope = {
        "type": "http", "method": "POST", "path": "/api/chat/settings",
        "headers": [(b"host", b"testserver"), (b"content-type", b"application/json"),
                    (b"transfer-encoding", b"chunked")],
        "query_string": b"", "scheme": "http", "server": ("testserver", 80),
        "client": ("testclient", 50000), "root_path": "",
    }
    asyncio.run(app(scope, receive, send))
    assert sent["status"] == 413, sent


def test_totp_encrypt_fails_closed_without_key(monkeypatch):
    """No DASHBOARD_TOTP_KEY -> enrollment raises cleanly (never plaintext)."""
    from dashboard.api import security

    monkeypatch.setattr(security, "TOTP_ENCRYPTION_KEY", b"")
    assert security.totp_encryption_configured() is False
    try:
        security._totp_encrypt("SECRET")
        raised = False
    except RuntimeError:
        raised = True
    assert raised, "must refuse plaintext storage without a key"


def test_history_readers_emit_epoch_seconds(tmp_path, monkeypatch):
    """History messages must carry int epoch seconds like SQLite rows -
    ISO strings here are what produced 'Invalid Date' in the browser."""
    home = tmp_path / "home"
    proj = home / ".claude" / "projects" / "proj"
    proj.mkdir(parents=True)
    (proj / "iso1.jsonl").write_text(
        '{"type":"user","message":{"role":"user","content":"hi"},'
        '"timestamp":"2026-12-08T10:15:30.123Z"}\n'
        '{"type":"assistant","message":{"role":"assistant",'
        '"content":[{"type":"text","text":"yo"}]},'
        '"timestamp":"2026-12-08T10:16:05.456Z"}\n'
    )
    monkeypatch.setenv("HOME", str(home))
    from dashboard.api.services.chat import discovery

    msgs = discovery.read_history("claude", "iso1")
    assert msgs, msgs
    for m in msgs:
        assert isinstance(m["ts"], int), m
        assert m["ts"] > 0
    stamps = [m["ts"] for m in msgs]
    assert stamps == sorted(stamps)


def test_list_sessions_owner_and_agent_both_filtered(tmp_path, monkeypatch):
    """Owner+agent must BOTH apply: owner alone leaked every agent's owned
    sessions into every agent tab (user-confirmed contamination)."""
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    store.create_session("claude", owner="own1")
    store.create_session("codex", owner="own1")
    store.create_session("hermes", owner="own1")
    store.create_session("codex", owner="own2")

    got = store.list_sessions(agent="codex", owner="own1")
    assert [s["agent"] for s in got] == ["codex"]
    got_all = store.list_sessions(owner="own1")
    assert {s["agent"] for s in got_all} == {"claude", "codex", "hermes"}
    assert store.list_sessions(agent="codex", owner="nobody") == []
