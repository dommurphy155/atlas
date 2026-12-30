"""Codex app-server transport: protocol mapping, approval parse/resolve,
streaming notification parse, and the exec fallback argv staying intact."""
from __future__ import annotations

import asyncio
import json

import pytest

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


def _turn(mode="ask", ref="", cwd="/tmp/work", model=""):
    return providers.Turn(prompt="hi", ref=ref, session_id="s1", cwd=cwd,
                          model=model, permission_mode=mode)


# ---------------------------------------------------------------------------
# Permission-mode mapping
# ---------------------------------------------------------------------------
def test_codex_policy_mapping():
    assert providers.codex_policy("ask") == {
        "approvalPolicy": "untrusted", "approvalsReviewer": "user",
        "sandbox": "workspace-write"}
    assert providers.codex_policy("approve_for_me") == {
        "approvalPolicy": "on-request", "approvalsReviewer": "auto_review",
        "sandbox": "workspace-write"}
    assert providers.codex_policy("full") == {
        "approvalPolicy": "never", "approvalsReviewer": "user",
        "sandbox": "danger-full-access"}
    # Unknown modes never fall open to full.
    assert providers.codex_policy("bogus")["approvalPolicy"] == "on-request"


def test_codex_thread_and_turn_params():
    tp = providers.codex_thread_params(_turn("ask"), "ask")
    assert tp == {"cwd": "/tmp/work", "approvalPolicy": "untrusted",
                  "approvalsReviewer": "user", "sandbox": "workspace-write"}
    # No modelProvider override: config.toml owns the Atlas proxy wiring.
    assert "modelProvider" not in tp

    turn = providers.codex_turn_params(_turn("full", model="m-1"), "full",
                                       "thread-9")
    assert turn["threadId"] == "thread-9"
    assert turn["input"] == [{"type": "text", "text": "hi"}]
    assert turn["approvalPolicy"] == "never"
    assert turn["sandboxPolicy"] == {"type": "dangerFullAccess"}
    assert turn["model"] == "m-1"

    ask = providers.codex_turn_params(_turn("ask"), "ask", "t")
    assert ask["sandboxPolicy"] == {
        "type": "workspaceWrite", "writableRoots": ["/tmp/work"],
        "networkAccess": False}
    assert "model" not in ask


def test_codex_app_server_argv():
    adapter = providers.get("codex")
    orig = adapter.available
    adapter.available = lambda: "/bin/codex"  # type: ignore[method-assign]
    try:
        assert adapter.app_server_argv(_turn()) == [
            "/bin/codex", "app-server", "--listen", "stdio://"]
        # Flag-injection refs/models are refused, same as exec argv.
        assert adapter.app_server_argv(_turn(ref="--danger")) is None
        assert adapter.app_server_argv(_turn(model="--x")) is None
        assert adapter.one_shot is False
    finally:
        adapter.available = orig  # type: ignore[method-assign]


# ---------------------------------------------------------------------------
# Approval requests -> cards, decisions -> JSON-RPC results
# ---------------------------------------------------------------------------
CMD_APPROVAL = json.dumps({
    "method": "item/commandExecution/requestApproval", "id": 0,
    "params": {"kind": "command", "threadId": "th-1", "turnId": "tu-1",
               "itemId": "call-abc", "startedAtMs": 1,
               "command": "/bin/bash -lc 'printf hello > probe.txt'",
               "cwd": "/tmp/work",
               "proposedExecpolicyAmendment": ["/bin/bash", "-lc", "x"],
               "availableDecisions": ["accept", "cancel"]}})


def test_parse_command_approval():
    ev = providers.get("codex").parse(CMD_APPROVAL)[0]
    assert ev.kind == "approval_request"
    assert ev.text == "codex:call-abc"
    assert ev.ref == "th-1"
    payload = json.loads(ev.meta)
    assert payload["provider"] == "codex"
    assert payload["rpc_id"] == 0
    assert payload["tool_name"] == "command_execution"
    assert "probe.txt" in payload["input"]["command"]
    assert payload["permission_suggestions"]  # card offers don't-ask-again


def test_parse_file_change_approval_names_files():
    adapter = providers.get("codex")
    started = json.dumps({"method": "item/started", "params": {
        "threadId": "th-1", "turnId": "tu-1",
        "item": {"type": "fileChange", "id": "fc-1", "status": "inProgress",
                 "changes": [{"path": "/tmp/work/a.txt", "kind": "add"}]}}})
    ev = adapter.parse(started)[0]
    assert ev.kind == "tool_use" and ev.meta == "/tmp/work/a.txt"
    approval = json.dumps({
        "method": "item/fileChange/requestApproval", "id": 3,
        "params": {"threadId": "th-1", "turnId": "tu-1", "itemId": "fc-1",
                   "startedAtMs": 1, "reason": "outside workspace"}})
    ev = adapter.parse(approval)[0]
    payload = json.loads(ev.meta)
    assert payload["tool_name"] == "file_change"
    assert payload["input"]["path"] == "/tmp/work/a.txt"
    assert payload["decision_reason"] == "outside workspace"


def test_approval_result_mapping():
    cmd = {"method": "item/commandExecution/requestApproval"}
    assert providers.codex_approval_result(cmd, "allow") == \
        {"decision": "accept"}
    assert providers.codex_approval_result(cmd, "always") == \
        {"decision": "acceptForSession"}
    assert providers.codex_approval_result(cmd, "deny") == \
        {"decision": "decline"}
    assert providers.codex_approval_result(cmd, "timeout") == \
        {"decision": "decline"}
    fc = {"method": "item/fileChange/requestApproval"}
    assert providers.codex_approval_result(fc, "always") == \
        {"decision": "acceptForSession"}
    legacy = {"method": "execCommandApproval"}
    assert providers.codex_approval_result(legacy, "allow") == \
        {"decision": "approved"}
    assert providers.codex_approval_result(legacy, "always") == \
        {"decision": "approved_for_session"}
    denied = providers.codex_approval_result(legacy, "deny")
    assert denied["decision"]["denied"]["rejection"]
    perms = {"method": "item/permissions/requestApproval",
             "permissions": {"network": {"enabled": True}}}
    assert providers.codex_approval_result(perms, "allow") == {
        "permissions": {"network": {"enabled": True}}, "scope": "turn"}
    assert providers.codex_approval_result(perms, "always")["scope"] == \
        "session"
    assert providers.codex_approval_result(perms, "deny") == {
        "permissions": {}, "scope": "turn"}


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


def test_runtime_resolve_codex_approval(store_env):
    from dashboard.api.services.chat import runtime

    sess = store_env.create_session("codex", permission_mode="ask")

    async def run():
        live = runtime.Session(sess["id"])
        live.proc = _FakeProc()  # type: ignore[assignment]
        live._transport = "app-server"
        ev = providers.get("codex").parse(CMD_APPROVAL)[0]
        live._register_approval(ev, "turn-1")
        assert "codex:call-abc" in live.pending_approvals
        # Don't ask again -> Atlas remembered rule; Codex hears
        # accept (once), answered by rpc id. Revoke truly revokes.
        assert await live.resolve_approval("codex:call-abc", "always")
        record = json.loads(live.proc.stdin.written[0])
        assert record == {"id": 0, "result": {"decision": "accept"}}
        from dashboard.api.services.chat import approval_rules
        assert len(approval_rules.list_rules()) == 1
        # Deny -> decline; timeout -> decline recorded as timeout.
        live._register_approval(ev, "turn-1")
        assert await live.resolve_approval("codex:call-abc", "deny")
        assert json.loads(live.proc.stdin.written[1])["result"] == \
            {"decision": "decline"}
        live._register_approval(ev, "turn-1")
        assert await live.resolve_approval("codex:call-abc", "timeout")
        assert json.loads(live.proc.stdin.written[2])["result"] == \
            {"decision": "decline"}

    asyncio.run(run())
    decisions = [e["status"] for e in store_env.list_events(sess["id"])
                 if e["kind"] == "approval_decision"]
    assert decisions == ["always", "deny", "timeout"]


# ---------------------------------------------------------------------------
# Streaming notifications
# ---------------------------------------------------------------------------
def test_parse_notifications():
    adapter = providers.get("codex")
    delta = adapter.parse(json.dumps({
        "method": "item/agentMessage/delta",
        "params": {"threadId": "th", "turnId": "tu", "itemId": "m1",
                   "delta": "hel"}}))[0]
    assert (delta.kind, delta.text, delta.ref) == ("text_delta", "hel", "th")

    done = adapter.parse(json.dumps({
        "method": "turn/completed",
        "params": {"threadId": "th",
                   "turn": {"id": "tu", "status": "completed",
                            "items": []}}}))[0]
    assert (done.kind, done.status) == ("done", "done")

    failed = adapter.parse(json.dumps({
        "method": "turn/completed",
        "params": {"threadId": "th",
                   "turn": {"id": "tu", "status": "failed", "items": [],
                            "error": {"message": "boom"}}}}))[0]
    assert (failed.kind, failed.status, failed.text) == \
        ("done", "failed", "boom")

    cmd_done = adapter.parse(json.dumps({
        "method": "item/completed",
        "params": {"threadId": "th", "turnId": "tu",
                   "item": {"type": "commandExecution", "id": "c1",
                            "command": "false", "status": "completed",
                            "exitCode": 1, "aggregatedOutput": "nope"}}}))[0]
    assert cmd_done.kind == "tool_result" and cmd_done.status == "error"
    assert cmd_done.meta == "nope"

    declined = adapter.parse(json.dumps({
        "method": "item/completed",
        "params": {"threadId": "th", "turnId": "tu",
                   "item": {"type": "commandExecution", "id": "c2",
                            "command": "x", "status": "declined",
                            "exitCode": None, "aggregatedOutput": None}}}))[0]
    assert declined.status == "error"

    # turn/start error response is terminal, not an idle-timeout.
    err = adapter.parse(json.dumps({
        "id": 7, "error": {"code": -32602, "message": "bad params"}}))[0]
    assert (err.kind, err.status, err.text) == ("done", "failed", "bad params")

    # Unsupported server requests still get answered by the runtime.
    other = adapter.parse(json.dumps({
        "method": "item/tool/requestUserInput", "id": 9,
        "params": {"threadId": "th", "turnId": "tu", "itemId": "q1",
                   "questions": []}}))[0]
    assert other.kind == "server_request"

    # Chatter + warnings never become conversation text.
    assert adapter.parse(json.dumps({
        "method": "thread/tokenUsage/updated",
        "params": {"threadId": "th"}})) == []
    warn = adapter.parse(json.dumps({
        "method": "warning",
        "params": {"threadId": "th", "message": "code mode unavailable"}}))[0]
    assert warn.kind == "raw"


def test_exec_fallback_parse_still_works():
    adapter = providers.get("codex")
    ev = adapter.parse(json.dumps(
        {"type": "thread.started", "thread_id": "th-9"}))[0]
    assert (ev.kind, ev.ref) == ("status", "th-9")
    ev = adapter.parse(json.dumps({
        "type": "item.completed",
        "item": {"type": "agent_message", "id": "m", "text": "hi"}}))[0]
    assert (ev.kind, ev.text) == ("text", "hi")


def test_app_server_failure_falls_back_to_exec(store_env, monkeypatch):
    """app-server dying during initialize -> exec turn, honestly surfaced."""
    from dashboard.api.services.chat import runtime

    adapter = providers.get("codex")
    monkeypatch.setattr(adapter, "app_server_argv",
                        lambda turn: ["/bin/false"])
    script = (
        "printf '%s\\n' "
        "'{\"type\":\"thread.started\",\"thread_id\":\"th-fb\"}' "
        "'{\"type\":\"item.completed\",\"item\":{\"type\":"
        "\"agent_message\",\"id\":\"m\",\"text\":\"fallback-ok\"}}' "
        "'{\"type\":\"turn.completed\"}'")
    monkeypatch.setattr(adapter, "argv",
                        lambda turn: ["/bin/sh", "-c", script])
    sess = store_env.create_session("codex", cwd="/tmp",
                                    permission_mode="ask")

    async def run():
        live = runtime.Session(sess["id"])
        result = await live.send("hi")
        await live.close(permanent=True)
        return result

    result = asyncio.run(run())
    assert result["status"] == "done"
    assert result["ref"] == "th-fb"
    errors = [e["text"] for e in store_env.list_events(sess["id"])
              if e["kind"] == "error"]
    assert any("fell back to codex exec" in e for e in errors)
    assistant = [m["content"] for m in store_env.list_messages(sess["id"])
                 if m["role"] == "assistant"]
    assert assistant and "fallback-ok" in assistant[-1]
