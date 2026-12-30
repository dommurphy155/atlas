"""Delegation watcher tests — fake sessions, no network, no real push.

Covers: register/dedupe, completion -> operator message + push +
speakable frame, failure, approval-needed (once, watch stays live),
restart resume (persisted rows + service start), timeout, cancel /
target-deleted, bounded in-turn wait returning the real reply,
still-running + watcher-registered result, registration failure
honesty, and duplicate-notification suppression in the runtime.
"""
from __future__ import annotations

import asyncio

import pytest


@pytest.fixture()
def env(_db_env):
    from dashboard.api.services.atlas import store as atlas_store
    from dashboard.api.services.atlas import watcher
    from dashboard.api.services.chat import store as chat_store
    chat_store.init_chat_tables()
    atlas_store.ensure()
    watcher.ensure()
    owner = chat_store.owner_key() or "owner-test"
    operator = chat_store.create_session(
        "atlas", "Atlas test", "", "/tmp", owner=owner,
        permission_mode="full")
    target = chat_store.create_session(
        "claude", "Claude test", "", "/tmp", owner=owner,
        permission_mode="full")
    pushes: list[dict] = []
    watcher.set_push(lambda title, body, **kw: pushes.append(
        {"title": title, "body": body, **kw}))
    state: dict[str, dict] = {}

    def provider(watch):
        raw = state.get(watch["target_session_id"], {})
        return {"exists": True, "busy": True, "status": "active",
                "agent": "claude", "title": "Claude test",
                "approvals": [], "reply": "", "error": "",
                "message_count": 0, "event_count": 0, **raw}

    watcher.set_state_provider(provider)
    yield {"owner": owner, "operator": operator, "target": target,
           "pushes": pushes, "state": state}
    watcher.set_state_provider(None)
    watcher.set_push(None)


def _register(env, prompt="say hi", **kw):
    from dashboard.api.services.atlas import watcher
    return watcher.register(
        operator_session_id=env["operator"]["id"],
        target_session_id=env["target"]["id"], prompt=prompt,
        owner=env["owner"], agent="claude", title="Claude test", **kw)


def _operator_messages(env):
    from dashboard.api.services.chat import store as chat_store
    return chat_store.list_messages(env["operator"]["id"])


def _ctx(env):
    from dashboard.api.services.atlas.tools import ToolContext
    return ToolContext(session_id=env["operator"]["id"],
                       owner=env["owner"], cwd="/tmp",
                       permission_mode="full")


class TestWatcher:
    def test_register_and_dedupe(self, env):
        from dashboard.api.services.atlas import watcher
        first = _register(env)
        second = _register(env)
        assert first["id"] == second["id"]
        assert second["deduped"] is True
        assert watcher.public(first)["registered"] is True
        assert len(watcher.list_watches(env["operator"]["id"],
                                        active_only=True)) == 1
        # A different delegation to the same target is a second watch.
        other = _register(env, prompt="do something else")
        assert other["id"] != first["id"]

    def test_completion_appends_message_pushes_and_emits_frame(self, env):
        from dashboard.api.services.atlas import watcher
        from dashboard.api.services.chat.events import hub
        watch = _register(env)
        env["state"][env["target"]["id"]] = {
            "busy": False, "status": "done", "reply": "Hi Dominic!",
            "message_count": 2, "event_count": 3}
        actions = watcher.check_once()
        assert actions == [{"watch_id": watch["id"], "state": "done",
                            "message_id": actions[0]["message_id"]}]
        messages = _operator_messages(env)
        assert len(messages) == 1
        assert messages[0]["role"] == "assistant"
        assert "Claude Code finished" in messages[0]["content"]
        assert "Hi Dominic!" in messages[0]["content"]
        assert len(env["pushes"]) == 1
        assert env["pushes"][0]["title"] == "Claude Code finished"
        assert "Hi Dominic!" in env["pushes"][0]["body"]
        frames = hub._rings[env["operator"]["id"]].since(0)
        delegation = [f for f in frames if f.get("t") == "atlas_delegation"]
        assert len(delegation) == 1
        assert delegation[0]["state"] == "done"
        assert "Hi Dominic!" in delegation[0]["speak_text"]
        assert watcher.get(watch["id"])["status"] == "done"
        # Exactly once: a second pass delivers nothing again.
        assert watcher.check_once() == []
        assert len(_operator_messages(env)) == 1
        assert len(env["pushes"]) == 1

    def test_failure_delivers_error(self, env):
        from dashboard.api.services.atlas import watcher
        watch = _register(env)
        env["state"][env["target"]["id"]] = {
            "busy": False, "status": "failed",
            "error": "provider exploded", "message_count": 1,
            "event_count": 2}
        actions = watcher.check_once()
        assert actions[0]["state"] == "failed"
        content = _operator_messages(env)[0]["content"]
        assert "Claude Code failed" in content
        assert "provider exploded" in content
        assert env["pushes"][0]["title"] == "Claude Code failed"
        assert watcher.get(watch["id"])["status"] == "failed"

    def test_approval_needed_once_then_completion(self, env):
        from dashboard.api.services.atlas import watcher
        watch = _register(env)
        env["state"][env["target"]["id"]] = {
            "busy": True, "status": "active",
            "approvals": [{"id": "ap1", "tool": "Bash",
                           "detail": "rm -rf build", "title": ""}]}
        actions = watcher.check_once()
        assert actions[0]["state"] == "approval_needed"
        assert watcher.get(watch["id"])["status"] == "watching"
        content = _operator_messages(env)[0]["content"]
        assert "needs your approval" in content
        assert env["pushes"][0]["title"] == "Claude Code needs approval"
        # Same approval again: no duplicate message/push.
        assert watcher.check_once() == []
        assert len(_operator_messages(env)) == 1
        assert len(env["pushes"]) == 1
        # Approval resolved, turn completes: final outcome delivered.
        env["state"][env["target"]["id"]] = {
            "busy": False, "status": "done", "reply": "all done",
            "message_count": 2, "event_count": 5}
        actions = watcher.check_once()
        assert actions[0]["state"] == "done"
        assert len(_operator_messages(env)) == 2
        assert "all done" in _operator_messages(env)[1]["content"]

    def test_restart_resume_persisted_and_delivering_rows(self, env):
        from dashboard.api import db
        from dashboard.api.services.atlas import watcher
        watch = _register(env)
        # Simulate a crash mid-delivery: claimed, not yet delivered.
        with db.connect() as conn:
            conn.execute(
                "UPDATE atlas_delegation_watch SET status = 'delivering', "
                "result_status = 'done', result_text = 'resumed reply' "
                "WHERE id = ?", (watch["id"],))
        # "Restart": a fresh pass over persisted rows finishes it once.
        actions = watcher.check_once()
        assert actions[0]["state"] == "done"
        assert "resumed reply" in _operator_messages(env)[0]["content"]
        assert watcher.check_once() == []

    def test_service_start_resumes_watch(self, env):
        from dashboard.api.services.atlas import watcher
        watch = _register(env)
        env["state"][env["target"]["id"]] = {
            "busy": False, "status": "done", "reply": "after restart",
            "message_count": 2, "event_count": 2}

        async def run():
            assert watcher.start_service()
            for _ in range(100):
                await asyncio.sleep(0.02)
                if watcher.get(watch["id"])["status"] == "done":
                    break
            await watcher.stop_service()

        asyncio.run(run())
        assert watcher.get(watch["id"])["status"] == "done"
        assert "after restart" in _operator_messages(env)[0]["content"]
        assert len(env["pushes"]) == 1

    def test_timeout_delivers_and_stops(self, env):
        from dashboard.api.services.atlas import watcher
        watch = _register(env, timeout_s=60, now=1_000_000)
        actions = watcher.check_once(now=1_000_000 + 61)
        assert actions[0]["state"] == "timeout"
        content = _operator_messages(env)[0]["content"]
        assert "stopped watching" in content
        assert watcher.get(watch["id"])["status"] == "timeout"
        assert watcher.check_once(now=1_000_000 + 120) == []

    def test_cancel_and_target_deleted(self, env):
        from dashboard.api.services.atlas import watcher
        _register(env)
        assert watcher.cancel_for_target(env["target"]["id"]) == 1
        env["state"][env["target"]["id"]] = {
            "busy": False, "status": "done", "reply": "late",
            "message_count": 2, "event_count": 2}
        assert watcher.check_once() == []
        assert _operator_messages(env) == []
        assert env["pushes"] == []
        # Target row gone (deleted by another path): silent cancel.
        watch2 = _register(env, prompt="another")
        env["state"][env["target"]["id"]] = {"exists": False}
        actions = watcher.check_once()
        assert actions[0]["state"] == "cancelled"
        assert watcher.get(watch2["id"])["status"] == "cancelled"
        assert _operator_messages(env) == []

    def test_orphaned_watch_after_restart_fails(self, env):
        from dashboard.api.services.atlas import watcher
        watch = _register(env, now=1_000_000)
        # Turn never started / died with the old process: idle, not busy.
        env["state"][env["target"]["id"]] = {
            "busy": False, "status": "idle"}
        assert watcher.check_once(now=1_000_060) == []
        actions = watcher.check_once(now=1_000_200)
        assert actions[0]["state"] == "failed"
        assert "failed" in _operator_messages(env)[0]["content"]
        assert watcher.get(watch["id"])["status"] == "failed"

    def test_runtime_notify_suppressed_for_watched_target(self, env):
        from dashboard.api.services.chat import runtime
        from dashboard.api.services.chat import store as chat_store
        _register(env)
        session = runtime.Session(env["target"]["id"])
        session._notify("done", "hi")
        assert chat_store.list_notifications() == []
        # Unwatched sessions keep the existing notification path.
        other = chat_store.create_session(
            "codex", "Codex", "", "/tmp", owner=env["owner"])
        runtime.Session(other["id"])._notify("done", "hi")
        assert len(chat_store.list_notifications()) == 1


class TestDelegateFlow:
    def test_short_delegation_returns_reply_in_turn(self, env, monkeypatch):
        from dashboard.api.services.atlas import tools, watcher
        from dashboard.api.services.chat import runtime
        from dashboard.api.services.chat import store as chat_store
        # Real state provider for this one: fake send writes the reply.
        watcher.set_state_provider(None)

        async def fake_send(session_id, prompt, attachments=None, **kw):
            chat_store.add_message(session_id, "user", prompt)
            chat_store.add_message(session_id, "assistant", "Hi!")
            chat_store.update_session(session_id, status="done")
            return {"ok": True, "status": "done"}

        monkeypatch.setattr(runtime, "send", fake_send)
        result = asyncio.run(tools.execute(
            _ctx(env), "atlas_agents_delegate",
            {"agent": "claude", "prompt": "Say hi", "cwd": "/tmp"}))
        assert result["ok"], result
        assert result["delegation"]["state"] == "done"
        assert result["delegation"]["reply"] == "Hi!"
        assert result["watcher"]["registered"] is True
        assert result["watcher"]["status"] == "completed_in_turn"
        # Relayed in-turn: no duplicate background message or push.
        assert _operator_messages(env) == []
        assert env["pushes"] == []
        assert watcher.list_watches(env["operator"]["id"],
                                    active_only=True) == []

    def test_still_running_registers_watcher_then_reports(self, env,
                                                           monkeypatch):
        from dashboard.api.services.atlas import store as atlas_store
        from dashboard.api.services.atlas import tools, watcher
        from dashboard.api.services.chat import runtime
        atlas_store.set_settings({"atlas_delegate_wait_seconds": "1"})

        async def slow_send(session_id, prompt, attachments=None, **kw):
            await asyncio.sleep(30)
            return {"ok": True, "status": "done"}

        monkeypatch.setattr(runtime, "send", slow_send)
        result = asyncio.run(tools.execute(
            _ctx(env), "atlas_agents_delegate",
            {"agent": "claude", "prompt": "long task", "cwd": "/tmp"}))
        assert result["ok"], result
        assert result["delegation"]["state"] == "running"
        assert result["watcher"]["registered"] is True
        assert "watcher is registered" in result["instruction"]
        target_id = result["session"]["id"]
        # Background completion lands in the operator session + push.
        env["state"][target_id] = {
            "busy": False, "status": "done", "reply": "finished it",
            "message_count": 2, "event_count": 4}
        actions = watcher.check_once()
        assert actions[0]["state"] == "done"
        assert "finished it" in _operator_messages(env)[0]["content"]
        assert len(env["pushes"]) == 1

    def test_approval_during_wait_notifies_and_keeps_watching(
            self, env, monkeypatch):
        from dashboard.api.services.atlas import tools, watcher
        from dashboard.api.services.chat import runtime

        async def slow_send(session_id, prompt, attachments=None, **kw):
            await asyncio.sleep(30)
            return {"ok": True, "status": "done"}

        monkeypatch.setattr(runtime, "send", slow_send)
        # Provider default state is per-target; pre-arm via wildcard:
        # the delegate creates a fresh target, so key by prompt state
        # through a provider that always reports an approval.
        watcher.set_state_provider(lambda watch: {
            "exists": True, "busy": True, "status": "active",
            "agent": "claude", "title": "Claude test",
            "approvals": [{"id": "ap9", "tool": "Bash",
                           "detail": "deploy", "title": ""}],
            "reply": "", "error": "", "message_count": 1,
            "event_count": 2})
        result = asyncio.run(tools.execute(
            _ctx(env), "atlas_agents_delegate",
            {"agent": "claude", "prompt": "deploy it", "cwd": "/tmp"}))
        assert result["ok"], result
        assert result["delegation"]["state"] == "approval_needed"
        assert result["watcher"]["registered"] is True
        assert "needs your approval" in _operator_messages(env)[0]["content"]
        assert len(env["pushes"]) == 1
        assert len(watcher.list_watches(env["operator"]["id"],
                                        active_only=True)) == 1

    def test_registration_failure_is_honest(self, env, monkeypatch):
        from dashboard.api.services.atlas import store as atlas_store
        from dashboard.api.services.atlas import tools, watcher
        from dashboard.api.services.chat import runtime
        atlas_store.set_settings({"atlas_delegate_wait_seconds": "0"})

        async def slow_send(session_id, prompt, attachments=None, **kw):
            await asyncio.sleep(30)
            return {"ok": True, "status": "done"}

        def broken_register(**kw):
            raise RuntimeError("db gone")

        monkeypatch.setattr(runtime, "send", slow_send)
        monkeypatch.setattr(watcher, "register", broken_register)
        result = asyncio.run(tools.execute(
            _ctx(env), "atlas_agents_delegate",
            {"agent": "claude", "prompt": "long task", "cwd": "/tmp"}))
        assert result["ok"], result
        assert result["delegation"]["state"] == "running"
        assert result["watcher"]["registered"] is False
        assert "CANNOT follow up" in result["instruction"]

    def test_sessions_create_with_prompt_delegates(self, env, monkeypatch):
        from dashboard.api.services.atlas import tools, watcher
        from dashboard.api.services.chat import runtime
        from dashboard.api.services.chat import store as chat_store
        watcher.set_state_provider(None)

        async def fake_send(session_id, prompt, attachments=None, **kw):
            chat_store.add_message(session_id, "assistant", "created+hi")
            chat_store.update_session(session_id, status="done")
            return {"ok": True, "status": "done"}

        monkeypatch.setattr(runtime, "send", fake_send)
        result = asyncio.run(tools.execute(
            _ctx(env), "atlas_sessions_create",
            {"agent": "claude", "cwd": "/tmp", "prompt": "Say hi"}))
        assert result["ok"], result
        assert result["delegation"]["state"] == "done"
        assert result["delegation"]["reply"] == "created+hi"

    def test_system_prompt_never_promises_without_watcher(self, env):
        from dashboard.api.services.atlas import loop
        assert "watcher.registered" in loop._SYSTEM
        assert "NEVER say you will keep checking" in loop._SYSTEM
        assert "Never poll atlas_sessions_read" in loop._SYSTEM
