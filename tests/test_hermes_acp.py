"""Hermes ACP transport: handshake state machine, permission asks
mapped onto the shared approval-card flow, and mode mapping."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from dashboard.api.services.chat import hermes_acp, providers


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


def _ctx(mode="ask", ref="sess-1", model=""):
    turn = providers.Turn(prompt="hi", cwd="/tmp", ref=ref, model=model,
                          permission_mode=mode)
    return hermes_acp.new_ctx(turn, mode)


def _feed(ctx, obj):
    return providers.get("hermes").parse(json.dumps(obj), ctx)


def test_acp_mode_mapping():
    assert hermes_acp.ACP_MODES == {
        "ask": "default",
        "approve_for_me": "accept_edits",
        "full": "dont_ask",
    }


def test_handshake_resume_suppresses_replay_and_prompts():
    ctx = _ctx()
    start = hermes_acp.start(ctx)
    assert json.loads(start[0])["method"] == "initialize"
    _feed(ctx, {"jsonrpc": "2.0", "id": 1, "result": {}})
    sent = [json.loads(x) for x in ctx["outbox"]]
    ctx["outbox"] = []
    assert sent[0]["method"] == "session/resume"
    assert sent[0]["params"]["cwd"] == "/tmp"
    # History replay arrives before the resume response: suppressed.
    for kind in ("user_message_chunk", "agent_message_chunk"):
        evs = _feed(ctx, {"jsonrpc": "2.0", "method": "session/update",
                          "params": {"sessionId": "sess-1", "update": {
                              "sessionUpdate": kind,
                              "content": {"type": "text", "text": "old"}}}})
        assert evs == []
    evs = _feed(ctx, {"jsonrpc": "2.0", "id": 2,
                      "result": {"sessionId": "sess-1"}})
    assert evs[0].kind == "status" and evs[0].ref == "sess-1"
    sent = [json.loads(x) for x in ctx["outbox"]]
    ctx["outbox"] = []
    assert sent[0]["method"] == "session/set_mode"
    assert sent[0]["params"]["modeId"] == "default"  # ask
    _feed(ctx, {"jsonrpc": "2.0", "id": 3, "result": {}})
    sent = [json.loads(x) for x in ctx["outbox"]]
    assert sent[0]["method"] == "session/prompt"
    assert sent[0]["params"]["prompt"][0]["text"] == "hi"
    # Live text flows after the prompt.
    evs = _feed(ctx, {"jsonrpc": "2.0", "method": "session/update",
                      "params": {"sessionId": "sess-1", "update": {
                          "sessionUpdate": "agent_message_chunk",
                          "content": {"type": "text", "text": "DONE"}}}})
    assert [(e.kind, e.text) for e in evs] == [("text_delta", "DONE")]
    evs = _feed(ctx, {"jsonrpc": "2.0", "id": 4,
                      "result": {"stopReason": "end_turn"}})
    assert evs[0].kind == "done" and evs[0].status == "done"
    assert ctx["stage"] == "ready"


def test_handshake_new_session_sets_model():
    ctx = _ctx(mode="full", ref="", model="anthropic/claude-sonnet-4")
    hermes_acp.start(ctx)
    _feed(ctx, {"jsonrpc": "2.0", "id": 1, "result": {}})
    assert json.loads(ctx["outbox"][0])["method"] == "session/new"
    ctx["outbox"] = []
    _feed(ctx, {"jsonrpc": "2.0", "id": 2, "result": {"sessionId": "new-1"}})
    sent = json.loads(ctx["outbox"][0])
    ctx["outbox"] = []
    assert sent["params"]["modeId"] == "dont_ask"  # full
    _feed(ctx, {"jsonrpc": "2.0", "id": 3, "result": {}})
    sent = json.loads(ctx["outbox"][0])
    assert sent["method"] == "session/set_model"
    assert sent["params"]["modelId"] == "anthropic/claude-sonnet-4"


DANGEROUS_ASK = {
    "jsonrpc": "2.0", "id": 0, "method": "session/request_permission",
    "params": {
        "sessionId": "sess-1",
        "options": [
            {"optionId": "allow_once", "kind": "allow_once",
             "name": "Allow once"},
            {"optionId": "allow_session", "kind": "allow_always",
             "name": "Allow for session"},
            {"optionId": "allow_always", "kind": "allow_always",
             "name": "Allow always"},
            {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
        ],
        "toolCall": {
            "toolCallId": "perm-check-1", "kind": "execute",
            "title": "recursive delete: rm -rf ./victim",
            "status": "pending",
            "rawInput": {"command": "rm -rf ./victim",
                         "description": "recursive delete"},
        },
    },
}

EDIT_ASK = {
    "jsonrpc": "2.0", "id": 1, "method": "session/request_permission",
    "params": {
        "sessionId": "sess-1",
        "options": [
            {"optionId": "allow_once", "kind": "allow_once",
             "name": "Allow edit"},
            {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
        ],
        "toolCall": {
            "toolCallId": "edit-approval-1", "kind": "edit",
            "title": "Approve edit: /tmp/x.txt", "status": "pending",
            "content": [{"type": "diff", "path": "/tmp/x.txt",
                         "newText": "hello"}],
            "rawInput": {"tool": "write_file",
                         "arguments": {"path": "/tmp/x.txt",
                                       "content": "hello"}},
        },
    },
}


def test_dangerous_permission_payload_and_decisions():
    ctx = _ctx()
    ev = _feed(ctx, DANGEROUS_ASK)[0]
    assert ev.kind == "approval_request"
    payload = json.loads(ev.meta)
    assert payload["provider"] == "hermes"
    assert payload["tool_name"] == "terminal"
    assert payload["detail"] == "rm -rf ./victim"
    assert payload["can_always"] is True
    # Inside upstream's hardcoded 60s ACP callback wait.
    assert payload["timeout_s"] == 50.0
    rec = providers.hermes_approval_record
    assert rec(payload, "allow")["result"]["outcome"] == {
        "outcome": "selected", "optionId": "allow_once"}
    assert rec(payload, "always")["result"]["outcome"]["optionId"] == \
        "allow_always"
    assert rec(payload, "deny")["result"]["outcome"]["optionId"] == "deny"
    assert rec(payload, "timeout")["result"]["outcome"]["optionId"] == \
        "deny"
    assert rec(payload, "allow")["id"] == 0


def test_edit_permission_has_no_always():
    ctx = _ctx()
    ev = _feed(ctx, EDIT_ASK)[0]
    payload = json.loads(ev.meta)
    assert payload["tool_name"] == "write_file"
    assert payload["can_always"] is False
    assert "/tmp/x.txt" in payload["detail"]
    assert "hello" in payload["detail"]
    # "always" on an edit ask degrades to the only allow Hermes offered.
    rec = providers.hermes_approval_record(payload, "always")
    assert rec["result"]["outcome"]["optionId"] == "allow_once"


def test_unsupported_client_method_is_refused_not_hung():
    ctx = _ctx()
    evs = _feed(ctx, {"jsonrpc": "2.0", "id": 9,
                      "method": "fs/read_text_file",
                      "params": {"path": "/etc/passwd"}})
    assert evs[0].kind == "raw"
    reply = json.loads(ctx["outbox"][0])
    assert reply["id"] == 9 and reply["error"]["code"] == -32601


def test_acp_argv_falls_back_without_extra(monkeypatch):
    adapter = providers.get("hermes")
    monkeypatch.setattr(providers, "hermes_acp_available",
                        lambda exe=None: False)
    assert adapter.acp_argv(providers.Turn(prompt="hi")) is None
    monkeypatch.setattr(providers, "hermes_acp_available",
                        lambda exe=None: True)
    monkeypatch.setattr(adapter, "available", lambda: "/bin/hermes")
    assert adapter.acp_argv(providers.Turn(prompt="hi")) == \
        ["/bin/hermes", "acp"]
    # Legacy fallback argv is unchanged.
    argv = adapter.argv(providers.Turn(prompt="hi",
                                       permission_mode="full"))
    assert argv[1:4] == ["chat", "-q", "hi"] and "--yolo" in argv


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


def test_runtime_resolve_hermes_approval(store_env):
    from dashboard.api.services.chat import runtime

    sess = store_env.create_session("hermes", permission_mode="ask")

    async def run():
        live = runtime.Session(sess["id"])
        live.proc = _FakeProc()  # type: ignore[assignment]
        ctx = _ctx()
        ev = _feed(ctx, DANGEROUS_ASK)[0]
        live._register_approval(ev, "turn-1")
        request_id = ev.text
        entry = live.pending_approvals[request_id]
        # Card expiry inside Hermes' 60s callback wait.
        assert 45 < entry["expires_at"] - time.time() <= 50
        assert await live.resolve_approval(request_id, "always")
        record = json.loads(live.proc.stdin.written[0])
        assert record["id"] == 0
        # Atlas owns remembered rules; Hermes hears allow-once. Recursive
        # delete is never rememberable, so no rule is created either.
        assert record["result"]["outcome"]["optionId"] == "allow_once"
        from dashboard.api.services.chat import approval_rules
        assert approval_rules.list_rules() == []
        # Deny path on a fresh ask.
        ev2 = _feed(ctx, EDIT_ASK)[0]
        live._register_approval(ev2, "turn-1")
        assert await live.resolve_approval(ev2.text, "deny")
        record = json.loads(live.proc.stdin.written[1])
        assert record["result"]["outcome"]["optionId"] == "deny"

    asyncio.run(run())
    kinds = [e["kind"] for e in store_env.list_events(sess["id"])]
    assert kinds.count("approval_request") == 2
    assert kinds.count("approval_decision") == 2
    req = [e for e in store_env.list_events(sess["id"])
           if e["kind"] == "approval_request"][0]
    meta = json.loads(req["meta"])
    # Recursive delete: never rememberable, no Don't-ask-again.
    assert meta["can_always"] is False
    assert meta["detail"] == "rm -rf ./victim"
