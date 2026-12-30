"""Permission modes: per-session storage, harness argv mapping, and the
Claude can_use_tool approval channel (parse + runtime resolve)."""
from __future__ import annotations

import asyncio
import json

import pytest

from _chat_helpers import signed_in_client
from dashboard.api.services.chat import providers


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


@pytest.fixture()
def authed(store_env):
    return signed_in_client("pw-Perm-Test123!", step_up=True)


def _argv(agent, mode, ref=""):
    adapter = providers.get(agent)
    assert adapter is not None
    # available() depends on the host PATH; pin a fake binary.
    orig = adapter.available
    adapter.available = lambda: f"/bin/{agent}"  # type: ignore[method-assign]
    try:
        return adapter.argv(providers.Turn(
            prompt="hi", ref=ref, session_id="s1", cwd="/tmp",
            permission_mode=mode))
    finally:
        adapter.available = orig  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Mode normalisation + defaults
# ---------------------------------------------------------------------------
def test_normalize_modes(store_env):
    n = store_env.normalize_permission_mode
    assert n("ask") == "ask"
    assert n("approve_for_me") == "approve_for_me"
    assert n("full") == "full"
    assert n("workspace") == "ask"      # legacy
    assert n("readonly") == "ask"       # legacy
    assert n("") == "approve_for_me"    # never full by default
    assert n("nonsense") == "approve_for_me"


def test_new_session_defaults_approve_for_me(store_env):
    s = store_env.create_session("claude")
    assert s["permission_mode"] == "approve_for_me"
    s = store_env.create_session("claude", permission_mode="ask")
    assert s["permission_mode"] == "ask"
    s = store_env.create_session("claude", permission_mode="full")
    assert s["permission_mode"] == "full"


def test_global_setting_is_new_session_default(store_env):
    store_env.set_settings({"chat_permission_mode": "ask"})
    assert store_env.create_session("codex")["permission_mode"] == "ask"
    # Legacy stored value still maps instead of falling open.
    store_env.set_settings({"chat_permission_mode": "readonly"})
    assert store_env.default_permission_mode() == "ask"


def test_session_mode_update_roundtrip(store_env):
    s = store_env.create_session("claude")
    store_env.update_session(s["id"], permission_mode="full")
    row = store_env.get_session(s["id"])
    assert store_env.session_permission_mode(row) == "full"
    # Legacy empty row resolves to the global default, not full.
    store_env.update_session(s["id"], permission_mode="")
    row = store_env.get_session(s["id"])
    assert store_env.session_permission_mode(row) == "approve_for_me"


# ---------------------------------------------------------------------------
# Harness argv mapping
# ---------------------------------------------------------------------------
def test_claude_argv_modes(monkeypatch):
    ask = _argv("claude", "ask")
    assert ask[ask.index("--permission-mode") + 1] == "acceptEdits"
    assert ask[ask.index("--permission-prompt-tool") + 1] == "stdio"
    assert "--dangerously-skip-permissions" not in ask

    # approve_for_me must NOT use Claude's auto classifier by default:
    # routed through Atlas the classifier call times out on the selected
    # provider model and auto mode blocks Bash outright. Approval cards
    # (acceptEdits + stdio prompt) instead.
    monkeypatch.delenv("ATLAS_CLAUDE_AUTO_MODE", raising=False)
    auto = _argv("claude", "approve_for_me")
    assert auto[auto.index("--permission-mode") + 1] == "acceptEdits"
    assert "--permission-prompt-tool" in auto

    # Real-Anthropic operators can opt back into the classifier.
    monkeypatch.setenv("ATLAS_CLAUDE_AUTO_MODE", "1")
    auto = _argv("claude", "approve_for_me")
    assert auto[auto.index("--permission-mode") + 1] == "auto"
    assert "--permission-prompt-tool" in auto

    full = _argv("claude", "full")
    assert "--dangerously-skip-permissions" in full
    assert "--permission-prompt-tool" not in full


def test_codex_argv_modes():
    ask = _argv("codex", "ask")
    assert ask[ask.index("--sandbox") + 1] == "workspace-write"
    assert 'approvals_reviewer="user"' in ask

    auto = _argv("codex", "approve_for_me")
    assert "--approve-for-me" in auto

    full = _argv("codex", "full")
    assert "--dangerously-bypass-approvals-and-sandbox" in full


def test_codex_resume_argv_uses_config_overrides():
    # exec resume has no --sandbox/--approve-for-me (verified 0.177.4).
    ask = _argv("codex", "ask", ref="thread-1")
    assert "--sandbox" not in ask and "--approve-for-me" not in ask
    assert 'sandbox_mode="workspace-write"' in ask
    assert 'approvals_reviewer="user"' in ask

    auto = _argv("codex", "approve_for_me", ref="thread-1")
    assert 'approvals_reviewer="auto_review"' in auto

    full = _argv("codex", "full", ref="thread-1")
    assert "--dangerously-bypass-approvals-and-sandbox" in full


def test_hermes_argv_modes():
    for mode in ("ask", "approve_for_me"):
        argv = _argv("hermes", mode)
        assert argv[1:4] == ["chat", "-q", "hi"] or argv[1] == "chat"
        assert "-Q" in argv
        assert "--yolo" not in argv
        # The broken pre-0.19 flags must never come back.
        assert "--format" not in argv and "--in" not in argv
        assert "--safe-mode" not in argv
    assert "--yolo" in _argv("hermes", "full")
    resumed = _argv("hermes", "ask", ref="20261215_000000_abc")
    assert "--resume" in resumed and "--no-restore-cwd" in resumed


def test_hermes_parse_plain_text():
    adapter = providers.get("hermes")
    assert adapter.parse("session_id: 20261215_015951_576cc2")[0].ref == \
        "20261215_015951_576cc2"
    ev = adapter.parse("OVERLAY-OK")[0]
    assert ev.kind == "text_delta" and ev.text == "OVERLAY-OK\n"
    assert adapter.parse("")[0:1] == []
    warn = adapter.parse("  ⚠ tirith security scanner enabled but not available")
    assert warn[0].kind == "raw"
    err = adapter.parse("API call failed after 3 retries: Connection error.")
    assert err[0].kind == "error"


# ---------------------------------------------------------------------------
# Claude approval channel
# ---------------------------------------------------------------------------
CONTROL_LINE = json.dumps({
    "type": "control_request",
    "request_id": "req-1",
    "request": {
        "subtype": "can_use_tool",
        "tool_name": "Write",
        "display_name": "Write",
        "input": {"file_path": "/tmp/outside.txt", "content": "hello"},
        "description": "/tmp/outside.txt",
        "permission_suggestions": [
            {"type": "addDirectories", "directories": ["/tmp"],
             "destination": "session"}],
        "decision_reason": "Path is outside allowed working directories",
        "tool_use_id": "call-1",
    },
})


def test_claude_parse_control_request():
    ev = providers.get("claude").parse(CONTROL_LINE)[0]
    assert ev.kind == "approval_request"
    assert ev.text == "req-1"
    payload = json.loads(ev.meta)
    assert payload["tool_name"] == "Write"
    assert payload["permission_suggestions"][0]["directories"] == ["/tmp"]


class _FakeStdin:
    def __init__(self):
        self.written = []

    def write(self, data):
        self.written.append(data.decode())

    async def drain(self):
        pass

    def is_closing(self):
        return False


class _FakeProc:
    returncode = None

    def __init__(self):
        self.stdin = _FakeStdin()


def test_runtime_resolve_approval_writes_control_response(store_env):
    from dashboard.api.services.chat import runtime

    sess = store_env.create_session("claude", permission_mode="ask")
    store_env.add_message(sess["id"], "user", "hi")

    async def run():
        live = runtime.Session(sess["id"])
        live.proc = _FakeProc()  # type: ignore[assignment]
        ev = providers.get("claude").parse(CONTROL_LINE)[0]
        live._register_approval(ev, "turn-1")
        assert "req-1" in live.pending_approvals
        # Don't ask again: Atlas owns the remembered rule (exact,
        # scoped, revocable); Claude only hears allow-once, so
        # revoking the Atlas rule genuinely revokes permission.
        assert await live.resolve_approval("req-1", "always")
        assert not live.pending_approvals
        record = json.loads(live.proc.stdin.written[0])
        resp = record["response"]["response"]
        assert record["type"] == "control_response"
        assert record["response"]["request_id"] == "req-1"
        assert resp["behavior"] == "allow"
        assert "updatedPermissions" not in resp
        from dashboard.api.services.chat import approval_rules
        listed = approval_rules.list_rules()
        assert len(listed) == 1 and listed[0]["agent"] == "claude"
        # Second resolve is a no-op (already answered).
        assert not await live.resolve_approval("req-1", "deny")
        # Same action again: remembered rule auto-allows, audited.
        live._register_approval(ev, "turn-1")
        await asyncio.sleep(0.05)
        assert not live.pending_approvals
        resp = json.loads(live.proc.stdin.written[1])["response"]["response"]
        assert resp["behavior"] == "allow"
        # Revoke, then deny/timeout paths card normally again.
        assert approval_rules.revoke_rule(listed[0]["id"])
        live._register_approval(ev, "turn-1")
        assert await live.resolve_approval("req-1", "deny")
        resp = json.loads(live.proc.stdin.written[2])["response"]["response"]
        assert resp["behavior"] == "deny"
        # Timeout resolves as deny, recorded distinctly for the card.
        live._register_approval(ev, "turn-1")
        assert await live.resolve_approval("req-1", "timeout")
        resp = json.loads(live.proc.stdin.written[3])["response"]["response"]
        assert resp["behavior"] == "deny"
        assert "timed out" in resp["message"]

    asyncio.run(run())
    kinds = [e["kind"] for e in store_env.list_events(sess["id"])]
    assert kinds.count("approval_request") == 4
    assert kinds.count("approval_decision") == 4
    decisions = [e["status"] for e in store_env.list_events(sess["id"])
                 if e["kind"] == "approval_decision"]
    assert decisions == ["always", "remembered", "deny", "timeout"]


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------
def test_create_session_with_draft_mode(authed):
    r = authed.post("/api/chat/sessions",
                    json={"agent": "claude", "permission_mode": "ask"})
    assert r.status_code == 200
    assert r.json()["session"]["permission_mode"] == "ask"
    r = authed.post("/api/chat/sessions",
                    json={"agent": "claude", "permission_mode": "bogus"})
    assert r.status_code == 400


def test_patch_permission_mode(authed, store_env):
    created = authed.post("/api/chat/sessions",
                          json={"agent": "claude"}).json()["session"]
    assert created["permission_mode"] == "approve_for_me"
    r = authed.patch(f"/api/chat/sessions/{created['id']}",
                     json={"permission_mode": "full"})
    assert r.status_code == 200
    row = store_env.get_session(created["id"])
    assert row["permission_mode"] == "full"
    # Rename still works through the same PATCH.
    r = authed.patch(f"/api/chat/sessions/{created['id']}",
                     json={"title": "Renamed"})
    assert r.status_code == 200
    assert store_env.get_session(created["id"])["title"] == "Renamed"
    r = authed.patch(f"/api/chat/sessions/{created['id']}",
                     json={"permission_mode": "bogus"})
    assert r.status_code == 400


def test_approval_endpoint_rejects_when_not_pending(authed):
    created = authed.post("/api/chat/sessions",
                          json={"agent": "claude"}).json()["session"]
    r = authed.post(
        f"/api/chat/sessions/{created['id']}/approvals/nope",
        json={"decision": "allow"})
    assert r.status_code == 404
    r = authed.post(
        f"/api/chat/sessions/{created['id']}/approvals/nope",
        json={"decision": "maybe"})
    assert r.status_code == 400
