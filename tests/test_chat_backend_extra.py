"""Extra coverage for the Chat workspace backend.

Complements ``tests/test_chat_backend.py`` with: store CRUD (sessions, messages,
notifications, settings), the event-hub ring buffer + overflow resync, argv
construction for all three agents, parser noise filtering, and the WebSocket
auth gate.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_chat_backend_extra.py -q
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# Must be set before ``dashboard.api`` is imported: config.DB_PATH is computed
# at import time from this variable.
os.environ.setdefault("DASHBOARD_DATA_DIR", "/tmp/atlas-chat-extra-pytest")

from dashboard.api.services.chat import providers as agent_svc  # noqa: E402
from dashboard.api.services.chat import runtime as runtime_svc  # noqa: E402
from dashboard.api.services.chat import providers  # noqa: E402
from dashboard.api.services.chat import events as ev  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
# The TestClient's socket peer is the literal "testclient", and sessions are
# pinned to the IP they were minted for.
CLIENT_IP = "testclient"


@pytest.fixture()
def store_env(tmp_path, monkeypatch):
    """Isolated SQLite DB for the chat tables.

    ``DASHBOARD_DATA_DIR`` is set for anything that reads it at runtime, and
    ``db.DB_PATH`` is repointed because config is evaluated at import time.
    """
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    from dashboard.api.services.chat import store

    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    store.init_chat_tables()
    return store


def _signed_in(password: str, step_up: bool):
    """A TestClient holding a real session minted by the server.

    The CSRF value is the one bound to the session row: a self-consistent
    cookie/header pair is no longer enough, so a fixture cannot invent one.
    """
    from fastapi.testclient import TestClient
    from dashboard.api import security
    from dashboard.api import db as _db
    from dashboard.api.main import app

    security.create_admin("admin", password)
    # Sessions are IP-pinned and the TestClient's socket peer is the literal
    # "testclient", so mint for the address the caller will actually present.
    sid = security.create_session(CLIENT_IP, "pytest")
    with _db.connect() as conn:
        csrf = conn.execute(
            "SELECT csrf_token FROM sessions WHERE id = ?",
            (security._hash_token(sid),),
        ).fetchone()["csrf_token"]
        if step_up:
            # A real sign-in stamps the step-up window; the session here is
            # minted directly, so stamp it in its place.
            conn.execute("UPDATE sessions SET reauth_at = ? WHERE id = ?",
                         (_db.now(), security._hash_token(sid)))
    client = TestClient(app)
    client.cookies.set("atlas_session", sid)
    client.cookies.set("atlas_csrf", csrf)
    client.headers["x-csrf-token"] = csrf
    return client


@pytest.fixture()
def fresh(store_env, monkeypatch):
    """A client whose session has never proved the password (no step-up)."""
    return _signed_in("pw-Extra-Test123!", step_up=False)


@pytest.fixture()
def authed(store_env, monkeypatch):
    """TestClient with a valid session cookie + CSRF pair, inside the window."""
    return _signed_in("pw-Extra-Test123!", step_up=True)


# ---------------------------------------------------------------------------
# Store — sessions
# ---------------------------------------------------------------------------
class TestStoreSessions:
    def test_create_get_roundtrip(self, store_env):
        s = store_env.create_session("claude", "My title", "m1", "/tmp")
        assert s["agent"] == "claude"
        assert s["title"] == "My title"
        assert s["model"] == "m1"
        assert s["cwd"] == "/tmp"
        assert s["status"] == "idle"
        assert s["agent_ref"] == ""
        assert store_env.get_session(s["id"])["id"] == s["id"]

    def test_default_title_uses_agent_name(self, store_env):
        s = store_env.create_session("codex")
        assert s["title"] == "codex session"

    def test_get_unknown_returns_none(self, store_env):
        assert store_env.get_session("nope") is None

    def test_list_orders_newest_updated_first(self, store_env):
        # ``updated_at`` has 1-second resolution, so two sessions created in the
        # same tick tie. Pin explicit timestamps to assert the ordering rule.
        from dashboard.api import db

        a = store_env.create_session("claude", "a")
        b = store_env.create_session("claude", "b")
        with db.connect() as conn:
            conn.execute("UPDATE chat_session SET updated_at=1000 WHERE id=?", (a["id"],))
            conn.execute("UPDATE chat_session SET updated_at=2000 WHERE id=?", (b["id"],))
        assert [s["id"] for s in store_env.list_sessions()] == [b["id"], a["id"]]

        with db.connect() as conn:
            conn.execute("UPDATE chat_session SET updated_at=3000 WHERE id=?", (a["id"],))
        assert [s["id"] for s in store_env.list_sessions()][0] == a["id"]

    def test_update_session_bumps_updated_at(self, store_env):
        from dashboard.api import db

        s = store_env.create_session("claude")
        with db.connect() as conn:
            conn.execute("UPDATE chat_session SET updated_at=1000 WHERE id=?", (s["id"],))
        store_env.update_session(s["id"], title="x")
        assert store_env.get_session(s["id"])["updated_at"] >= 1000

    def test_list_filters_by_agent(self, store_env):
        store_env.create_session("claude")
        store_env.create_session("codex")
        only = store_env.list_sessions("codex")
        assert len(only) == 1 and only[0]["agent"] == "codex"

    def test_update_session_sets_updated_at(self, store_env):
        s = store_env.create_session("claude")
        before = store_env.get_session(s["id"])
        store_env.update_session(s["id"], status="active", agent_ref="ref1")
        after = store_env.get_session(s["id"])
        assert after["status"] == "active"
        assert after["agent_ref"] == "ref1"
        assert after["updated_at"] >= before["updated_at"]

    def test_update_session_noop_on_empty_fields(self, store_env):
        s = store_env.create_session("claude")
        store_env.update_session(s["id"])  # must not raise / must not touch
        assert store_env.get_session(s["id"])["status"] == "idle"

    def test_rename_persists(self, store_env):
        s = store_env.create_session("claude", "old")
        store_env.update_session(s["id"], title="new")
        assert store_env.get_session(s["id"])["title"] == "new"

    def test_delete_removes_session_and_messages(self, store_env):
        s = store_env.create_session("claude")
        store_env.add_message(s["id"], "user", "hi")
        store_env.delete_session(s["id"])
        assert store_env.get_session(s["id"]) is None
        assert store_env.list_messages(s["id"]) == []

    def test_delete_unknown_is_silent(self, store_env):
        store_env.delete_session("does-not-exist")  # must not raise


# ---------------------------------------------------------------------------
# Store — messages
# ---------------------------------------------------------------------------
class TestStoreMessages:
    def test_add_and_list_in_order(self, store_env):
        s = store_env.create_session("claude")
        m1 = store_env.add_message(s["id"], "user", "first")
        m2 = store_env.add_message(s["id"], "assistant", "second")
        msgs = store_env.list_messages(s["id"])
        assert [m["id"] for m in msgs] == [m1["id"], m2["id"]]
        assert [m["role"] for m in msgs] == ["user", "assistant"]

    def test_messages_are_scoped_per_session(self, store_env):
        a = store_env.create_session("claude")
        b = store_env.create_session("claude")
        store_env.add_message(a["id"], "user", "only-a")
        assert len(store_env.list_messages(a["id"])) == 1
        assert store_env.list_messages(b["id"]) == []

    def test_unicode_and_empty_content_roundtrip(self, store_env):
        s = store_env.create_session("claude")
        store_env.add_message(s["id"], "user", "héllo ☃ \x1b[31mred\x1b[0m")
        store_env.add_message(s["id"], "assistant", "")
        msgs = store_env.list_messages(s["id"])
        assert msgs[0]["content"] == "héllo ☃ \x1b[31mred\x1b[0m"
        assert msgs[1]["content"] == ""


# ---------------------------------------------------------------------------
# Store — notifications
# ---------------------------------------------------------------------------
class TestStoreNotifications:
    def test_add_and_list(self, store_env):
        n = store_env.add_notification("done", "Session completed", "body",
                                       agent="claude", session_id="s1")
        assert n["read"] == 0
        listed = store_env.list_notifications()
        assert listed[0]["id"] == n["id"]
        assert listed[0]["title"] == "Session completed"
        assert listed[0]["agent"] == "claude"

    def test_mark_specific_ids_read(self, store_env):
        a = store_env.add_notification("done", "a")
        b = store_env.add_notification("done", "b")
        store_env.mark_notifications_read([a["id"]])
        by_id = {n["id"]: n for n in store_env.list_notifications()}
        assert by_id[a["id"]]["read"] == 1
        assert by_id[b["id"]]["read"] == 0

    def test_mark_all_read_when_ids_none_or_empty(self, store_env):
        store_env.add_notification("done", "a")
        store_env.add_notification("done", "b")
        store_env.mark_notifications_read(None)
        assert all(n["read"] == 1 for n in store_env.list_notifications())
        store_env.add_notification("done", "c")
        store_env.mark_notifications_read([])
        assert all(n["read"] == 1 for n in store_env.list_notifications())

    def test_list_respects_limit(self, store_env):
        for i in range(5):
            store_env.add_notification("done", f"n{i}")
        assert len(store_env.list_notifications(limit=3)) == 3


# ---------------------------------------------------------------------------
# Store — settings
# ---------------------------------------------------------------------------
class TestStoreSettings:
    def test_defaults_present(self, store_env):
        s = store_env.get_settings()
        assert s["chat_max_active"] == "8"
        assert s["terminal_max"] == "6"
        assert s["terminal_require_reauth"] == "true"
        assert s["chat_default_agent"] == "claude"

    def test_set_then_get(self, store_env):
        store_env.set_settings({"chat_max_active": "3"})
        assert store_env.get_settings()["chat_max_active"] == "3"

    def test_set_is_upsert_not_insert(self, store_env):
        store_env.set_settings({"terminal_max": "2"})
        store_env.set_settings({"terminal_max": "9"})
        assert store_env.get_settings()["terminal_max"] == "9"

    def test_unknown_key_is_persisted_and_returned(self, store_env):
        # Documents current behaviour: arbitrary keys are accepted verbatim.
        out = store_env.set_settings({"totally_made_up": "1"})
        assert out["totally_made_up"] == "1"
        assert store_env.get_settings()["totally_made_up"] == "1"


# ---------------------------------------------------------------------------
# Event hub — ring buffer
# ---------------------------------------------------------------------------
class TestRingBuffer:
    def test_ring_caps_retained_frames(self):
        ring = ev._Ring(cap=3)
        for i in range(5):
            ring.append({"seq": i + 1, "t": "output", "delta": str(i)})
        kept = [f["seq"] for f in ring.since(0)]
        assert kept == [3, 4, 5]  # oldest evicted, newest retained

    def test_since_returns_only_newer_frames(self):
        ring = ev._Ring(cap=10)
        for i in range(4):
            ring.append({"seq": i + 1})
        assert [f["seq"] for f in ring.since(2)] == [3, 4]

    def test_clear_empties_ring(self):
        ring = ev._Ring(cap=10)
        ring.append({"seq": 1})
        ring.clear()
        assert ring.since(0) == []

    def test_every_published_frame_is_sequenced(self):
        hub = ev.EventHub()
        a = hub.publish("s", {"t": "status", "status": "done"})
        b = hub.publish("s", {"t": "output", "delta": "x"})
        assert a["seq"] == 1 and b["seq"] == 2
        assert a["id"] != b["id"]

    def test_terminal_frames_are_also_sequenced(self):
        hub = ev.EventHub()
        frame = hub.publish("t1", {"t": "terminal_output", "data": "ls\r\n"})
        assert frame["seq"] == 1


class TestEventHubRouting:
    def test_unsubscribe_stops_delivery(self):
        hub = ev.EventHub()
        client = ev.Client()
        hub.register(client)
        assert asyncio.run(hub.subscribe(client, "s1")) is None
        hub.unsubscribe(client, "s1")
        hub.publish("s1", {"t": "output", "delta": "x"})
        # Only the subscribe marker is queued; the live frame is not delivered.
        drained = []
        while not client.queue.empty():
            drained.append(client.queue.get_nowait())
        assert all(f["t"] == "snapshot" for f in drained)

    def test_other_streams_not_delivered(self):
        hub = ev.EventHub()

        async def run():
            client = ev.Client()
            hub.register(client)
            await hub.subscribe(client, "s1")
            hub.publish("s2", {"t": "output", "delta": "nope"})
            drained = []
            while not client.queue.empty():
                drained.append(client.queue.get_nowait())
            assert all(f["t"] == "snapshot" for f in drained)

        asyncio.run(run())

    def test_publish_event_reaches_every_client(self):
        hub = ev.EventHub()

        async def run():
            a, b = ev.Client(), ev.Client()
            hub.register(a)
            hub.register(b)
            await hub.subscribe(a, "s1")
            hub.publish_event({"t": "notification", "id": "n"})
            # Drain the subscribe markers, then the broadcast must be present.
            for c in (a, b):
                while not c.queue.empty():
                    if c.queue.get_nowait()["t"] == "notification":
                        break
                else:
                    raise AssertionError("notification not delivered")

        asyncio.run(run())

    def test_unregister_removes_client(self):
        hub = ev.EventHub()
        client = ev.Client()
        hub.register(client)
        hub.unregister(client)
        assert client not in hub.clients

    def test_forget_drops_ring(self):
        hub = ev.EventHub()
        hub.publish("s1", {"t": "output", "delta": "abc"})
        assert [f["delta"] for f in hub._ring("s1").since(0)] == ["abc"]
        hub.forget("s1")
        assert hub._ring("s1").since(0) == []

    def test_subscribe_to_empty_stream_sends_snapshot_marker(self):
        hub = ev.EventHub()

        async def run():
            client = ev.Client()
            hub.register(client)
            await hub.subscribe(client, "empty")
            # Nothing retained: the client is told to refetch instead.
            assert client.queue.get_nowait()["t"] == "snapshot"

        asyncio.run(run())


class TestOverflowResync:
    def test_overflow_drains_queue_and_leaves_marker(self):
        client = ev.Client()
        client.queue = asyncio.Queue(2)
        client.offer({"t": "a"})
        client.offer({"t": "b"})
        client.offer({"t": "c"})  # overflow -> drain + resync marker
        assert client.dropped is True
        frames = []
        while not client.queue.empty():
            frames.append(client.queue.get_nowait())
        # Scoped contract: the marker always carries an sid key ("" = the
        # whole socket must resync) so handlers never guess at missing keys.
        assert frames == [{"t": "resync", "sid": ""}]

    def test_client_recovers_after_resync(self):
        client = ev.Client()
        client.queue = asyncio.Queue(2)
        for f in ("a", "b", "c"):
            client.offer({"t": f})
        client.queue.get_nowait()  # consume resync marker
        client.offer({"t": "after"})
        assert client.queue.get_nowait() == {"t": "after"}

    def test_hub_publish_to_slow_client_does_not_raise(self):
        hub = ev.EventHub()

        async def run():
            client = ev.Client()
            client.queue = asyncio.Queue(1)
            hub.register(client)
            await hub.subscribe(client, "s1")
            for i in range(50):
                hub.publish("s1", {"t": "output", "delta": f"{i}"})
            assert client.dropped is True

        asyncio.run(run())


# ---------------------------------------------------------------------------
# Agent argv
# ---------------------------------------------------------------------------
class TestArgvAllAgents:
    @pytest.fixture(autouse=True)
    def _present(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: f"/usr/bin/{n}")

    def test_claude_stream_json(self):
        cmd = agent_svc.get("claude").argv(agent_svc.Turn(prompt="hi"))
        assert cmd[:2] == ["/usr/bin/claude", "-p"]
        assert "--input-format" in cmd and "stream-json" in cmd
        assert "--include-partial-messages" in cmd

    def test_claude_model_and_resume(self):
        cmd = agent_svc.get("claude").argv(
            agent_svc.Turn(prompt="hi", model="opus", ref="ref-1"))
        assert cmd[cmd.index("--model") + 1] == "opus"
        assert cmd[cmd.index("--resume") + 1] == "ref-1"

    def test_claude_new_session_id(self):
        cmd = agent_svc.get("claude").argv(
            agent_svc.Turn(prompt="hi", session_id="sid-1"))
        assert cmd[cmd.index("--session-id") + 1] == "sid-1"

    def test_codex_fresh(self):
        cmd = agent_svc.get("codex").argv(agent_svc.Turn(prompt="hi"))
        assert cmd[:2] == ["/usr/bin/codex", "exec"]
        assert cmd[2] == "hi" and "--json" in cmd

    def test_codex_resume_places_ref_before_prompt(self):
        cmd = agent_svc.get("codex").argv(
            agent_svc.Turn(prompt="hi", ref="ref-1"))
        assert cmd[:5] == ["/usr/bin/codex", "exec", "resume", "ref-1", "hi"]

    def test_codex_model_flag(self):
        cmd = agent_svc.get("codex").argv(
            agent_svc.Turn(prompt="hi", model="gpt-x"))
        assert cmd[cmd.index("-m") + 1] == "gpt-x"

    def test_hermes_structured_output(self):
        cmd = agent_svc.get("hermes").argv(agent_svc.Turn(prompt="hi"))
        assert cmd[:3] == ["/usr/bin/hermes", "chat", "-q"]
        assert "--format" in cmd and "stream-json" in cmd

    def test_hermes_honours_resume(self):
        cmd = agent_svc.get("hermes").argv(
            agent_svc.Turn(prompt="hi", ref="ref-1"))
        assert cmd[cmd.index("--resume") + 1] == "ref-1"

    def test_unknown_agent_returns_none(self):
        assert agent_svc.get("not-an-agent") is None

    @pytest.mark.parametrize("agent", ["claude", "codex", "hermes"])
    def test_missing_binary_returns_none(self, agent, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: None)
        assert agent_svc.get(agent).argv(agent_svc.Turn(prompt="hi")) is None


class TestChildEnv:
    def test_strips_anthropic_secrets(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "secret")
        monkeypatch.setenv("SOME_HARMLESS_VAR", "kept")
        env = agent_svc.child_env()
        assert "ANTHROPIC_API_KEY" not in env
        assert "ANTHROPIC_AUTH_TOKEN" not in env
        assert env["SOME_HARMLESS_VAR"] == "kept"
        assert env["CODEX_NON_INTERACTIVE"] == "1"

    def test_adds_local_bin_to_path(self, monkeypatch):
        monkeypatch.setenv("PATH", "/usr/bin")
        env = agent_svc.child_env()
        assert env["PATH"].startswith(os.path.expanduser("~/.local/bin"))


def _events(agent, obj):
    return agent_svc.get(agent).parse(json.dumps(obj))


class TestParsersClaude:
    def test_multiple_text_blocks_become_text_events(self):
        events = _events("claude", {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "a"}, {"type": "text", "text": "b"},
            {"type": "tool_use", "name": "Bash"}]}})
        assert [e.text for e in events if e.kind == "text"] == ["a", "b"]
        assert [e.kind for e in events] == ["text", "text", "tool_use"]

    def test_result_event_is_terminal_not_text(self):
        events = _events("claude", {"type": "result", "result": "done"})
        assert [(e.kind, e.status) for e in events] == [("done", "done")]

    def test_missing_content_does_not_raise(self):
        assert _events("claude", {"type": "assistant"}) == []

    def test_non_dict_json_is_raw(self):
        events = agent_svc.get("claude").parse("[1, 2, 3]")
        assert [(e.kind, e.text) for e in events] == [("raw", "[1, 2, 3]")]

    def test_trailing_newline_stripped(self):
        events = agent_svc.get("claude").parse("plain line\n")
        assert events[0].text == "plain line"

    def test_whitespace_only_line_dropped(self):
        assert agent_svc.get("claude").parse("   \n") == []


class TestParsersCodex:
    def test_agent_message_is_text(self):
        events = _events("codex", {"type": "item.completed", "item": {
            "type": "agent_message", "text": "t"}})
        assert [(e.kind, e.text) for e in events] == [("text", "t")]

    def test_thread_id_is_the_resume_ref(self):
        events = _events("codex", {"type": "thread.started",
                                   "thread_id": "sess-9"})
        assert events[0].ref == "sess-9"

    def test_command_execution_is_activity(self):
        events = _events("codex", {"type": "item.completed", "item": {
            "type": "command_execution", "id": "i1", "command": "ls",
            "aggregated_output": "x", "exit_code": 0}})
        assert [e.kind for e in events] == ["tool_result"]

    def test_plain_text_is_raw(self):
        assert [e.kind for e in agent_svc.get("codex").parse("not json")] == ["raw"]


class TestParsersHermes:
    def test_text_event(self):
        events = _events("hermes", {"type": "text", "text": "answer"})
        assert [(e.kind, e.text) for e in events] == [("text", "answer")]

    def test_session_line_and_result(self):
        events = agent_svc.get("hermes").parse("Session: local-1")
        assert events[0].ref == "local-1"
        done = _events("hermes", {"type": "result", "session_id": "local-1",
                                  "exit_code": 0, "text": "x"})
        assert done[0].kind == "done" and done[0].status == "done"

    def test_tool_events(self):
        use = _events("hermes", {"type": "tool_use", "name": "terminal",
                                 "tool_call_id": "c1",
                                 "input": {"command": "ls"}})
        res = _events("hermes", {"type": "tool_result", "name": "terminal",
                                 "tool_call_id": "c1", "output": "x",
                                 "is_error": False})
        assert use[0].kind == "tool_use" and res[0].kind == "tool_result"


class TestNoPayloadLeakage:
    """Transport and tool payloads must never become conversation text."""

    @pytest.mark.parametrize("agent", ["claude", "codex", "hermes"])
    @pytest.mark.parametrize("noise", [
        "Reading additional input from stdin...",
        "warning: failed to load skill foo",
    ])
    def test_known_noise_is_not_text(self, agent, noise):
        events = agent_svc.get(agent).parse(noise)
        assert all(e.kind not in ("text", "text_delta") for e in events)

    def test_command_envelope_is_not_a_user_message(self):
        events = agent_svc.get("claude").parse(
            "<command-message>workflow-authoring</command-message>")
        assert all(e.kind == "raw" for e in events)


# ---------------------------------------------------------------------------
# WebSocket auth
# ---------------------------------------------------------------------------
class TestWebSocketAuth:
    def test_rejects_without_session(self, store_env):
        from fastapi.testclient import TestClient
        from dashboard.api.main import app

        with pytest.raises(Exception):
            with TestClient(app).websocket_connect("/api/chat/ws"):
                pass

    def test_rejects_bogus_session_cookie(self, store_env):
        from fastapi.testclient import TestClient
        from dashboard.api.main import app

        client = TestClient(app)
        client.cookies.set("atlas_session", "not-a-real-session")
        with pytest.raises(Exception):
            with client.websocket_connect("/api/chat/ws"):
                pass

    def test_accepts_valid_session_and_pongs(self, authed):
        with authed.websocket_connect("/api/chat/ws") as ws:
            ws.send_text(json.dumps({"t": "ping"}))
            assert json.loads(ws.receive_text()) == {"t": "pong"}

    def test_malformed_frame_does_not_kill_socket(self, authed):
        with authed.websocket_connect("/api/chat/ws") as ws:
            ws.send_text("not json at all")
            ws.send_text(json.dumps({"t": "ping"}))
            assert json.loads(ws.receive_text()) == {"t": "pong"}


# ---------------------------------------------------------------------------
# Route-level auth guards
# ---------------------------------------------------------------------------
class TestRouteAuthGuards:
    def test_mutation_without_csrf_is_403(self, authed):
        authed.headers.pop("x-csrf-token", None)
        authed.cookies.delete("atlas_csrf")
        r = authed.post("/api/chat/sessions", json={"agent": "claude"})
        assert r.status_code == 403

    def test_delete_session_requires_password(self, fresh, store_env):
        s = store_env.create_session("claude")
        r = fresh.request("DELETE", f"/api/chat/sessions/{s['id']}", json={})
        assert r.status_code == 403
        assert store_env.get_session(s["id"]) is not None

    def test_delete_session_wrong_password_is_403(self, fresh, store_env):
        s = store_env.create_session("claude")
        r = fresh.request("DELETE", f"/api/chat/sessions/{s['id']}",
                          json={"password": "wrong"})
        assert r.status_code == 403

    def test_delete_session_with_password_succeeds(self, authed, store_env):
        # The password travels in the JSON body, never the query string.
        s = store_env.create_session("claude")
        r = authed.request("DELETE", f"/api/chat/sessions/{s['id']}",
                           json={"password": "pw-Extra-Test123!"})
        assert r.status_code == 200
        assert store_env.get_session(s["id"]) is None

    def test_recent_signin_satisfies_step_up_where_opted_in(self, authed):
        """A low-risk action that opted into the window does not re-prompt."""
        r = authed.post("/api/system/backup", json={"label": "t"})
        assert r.status_code == 200, r.text

    def test_delete_session_needs_no_password_in_the_window(self, authed, store_env):
        """Deleting a chat session is destructive but not step-up: the signed-in
        session is the proof, so the window is enough and no password is asked."""
        s = store_env.create_session("claude")
        r = authed.request("DELETE", f"/api/chat/sessions/{s['id']}", json={})
        assert r.status_code == 200, r.text
        assert store_env.get_session(s["id"]) is None

    def test_terminal_requires_password(self, fresh):
        r = fresh.post("/api/chat/terminals", json={"cwd": "/tmp"})
        assert r.status_code == 403

    def test_unowned_terminal_is_not_adoptable(self, store_env):
        """A PTY with no recorded owner must not be subscribable by anyone."""
        from dashboard.api.services.chat import terminal as term_svc
        res = term_svc.create(cwd="/tmp", shell="/bin/sh")  # no owner
        assert res["ok"] is False
        assert res["error"] == "terminal owner is required"

    def test_foreign_terminal_is_not_adoptable(self, store_env):
        from dashboard.api.services.chat import terminal as term_svc
        mine = term_svc.create(cwd="/tmp", shell="/bin/sh", owner="sess-a")
        assert mine["ok"] is True
        assert term_svc.owned_by(mine["id"], "sess-a") is True
        assert term_svc.owned_by(mine["id"], "sess-b") is False
        assert term_svc.owned_by(mine["id"], "") is False
        term_svc.kill(mine["id"])

    def test_settings_cannot_flip_terminal_reauth(self, fresh):
        r = fresh.post("/api/chat/settings",
                        json={"values": {"terminal_require_reauth": "false"}})
        assert r.status_code == 403

    def test_empty_message_rejected(self, authed, store_env):
        s = store_env.create_session("claude")
        r = authed.post(f"/api/chat/sessions/{s['id']}/message", json={"content": "   "})
        assert r.status_code == 400

    def test_unknown_session_404(self, authed):
        assert authed.get("/api/chat/sessions/nope").status_code == 404

    def test_rename_unknown_session_404(self, authed):
        r = authed.patch("/api/chat/sessions/nope", json={"title": "x"})
        assert r.status_code == 404

    def test_session_create_and_rename_and_list(self, authed, monkeypatch):
        # Discovery merges the real ~/.claude, ~/.codex and ~/.hermes stores, so
        # assert on the owned rows rather than the merged list — otherwise this
        # test fails on any machine with agent history.
        import dashboard.api.routers.chat as chat_router
        monkeypatch.setattr(chat_router, "_may_subscribe", lambda s, o: True)
        created = authed.post("/api/chat/sessions",
                              json={"agent": "claude", "title": "t"}).json()["session"]
        assert authed.patch(f"/api/chat/sessions/{created['id']}",
                            json={"title": "renamed"}).status_code == 200
        listed = authed.get("/api/chat/sessions").json()["sessions"]
        owned = [s for s in listed if s["id"] == created["id"]]
        assert [s["title"] for s in owned] == ["renamed"]

    def test_notifications_unread_count(self, authed, store_env):
        store_env.add_notification("done", "a")
        body = authed.get("/api/chat/notifications").json()
        assert body["unread"] == 1
        assert authed.post("/api/chat/notifications/read", json={}).status_code == 200
        assert authed.get("/api/chat/notifications").json()["unread"] == 0

    def test_session_limit_counts_live_turns(self, authed, store_env, monkeypatch):
        # The cap is on concurrent *live* turns, not on rows ever created —
        # otherwise a full history would 429 new sessions forever.
        from dashboard.api.services.chat import runtime as rt
        store_env.set_settings({"chat_max_active": "1"})
        store_env.create_session("claude")
        store_env.create_session("claude")
        r = authed.post("/api/chat/sessions", json={"agent": "claude"})
        assert r.status_code == 200  # history alone does not fill the cap
        monkeypatch.setattr(rt, "busy_ids", lambda: ["live-1"])
        r = authed.post("/api/chat/sessions", json={"agent": "claude"})
        assert r.status_code == 429


# ---------------------------------------------------------------------------
# Terminal service lifecycle (no real PTY needed)
# ---------------------------------------------------------------------------
class TestTerminalService:
    def test_kill_unknown_returns_false(self, store_env):
        from dashboard.api.services.chat import terminal as term_svc

        assert term_svc.kill("nope") is False

    def test_creation_respects_terminal_max(self, store_env, monkeypatch):
        from dashboard.api.services.chat import terminal as term_svc

        store_env.set_settings({"terminal_max": "0"})
        res = term_svc.create(cwd="/tmp", shell="/bin/bash")
        assert res["ok"] is False
        assert "limit" in res["error"]

    def test_list_and_kill_roundtrip(self, store_env):
        from dashboard.api.services.chat import terminal as term_svc

        store_env.set_settings({"terminal_max": "2"})
        res = term_svc.create(cwd="/tmp", shell="/bin/sh", owner="sess-1")
        assert res["ok"] is True, res
        try:
            assert [t["id"] for t in term_svc.list_terminals()] == [res["id"]]
        finally:
            term_svc.kill_all()
        assert term_svc.list_terminals() == []

    def test_create_via_route_attaches_reader_thread(self, authed, store_env):
        """Regression: on a sync route, ``asyncio.get_running_loop()`` raises, so
        create() swallowed RuntimeError and returned a terminal with no reader
        thread — dead PTY glued to a limit slot."""
        from dashboard.api.services.chat import terminal as term_svc

        try:
            r = authed.post("/api/chat/terminals",
                            json={"cwd": "/tmp", "shell": "/bin/sh",
                                  "password": "pw-Extra-Test123!"})
            assert r.status_code == 200, r.text
            tid = r.json()["id"]
            term = term_svc._terminals[tid]
            assert term._reader is not None and term._reader.is_alive()
        finally:
            term_svc.kill_all()


# ---------------------------------------------------------------------------
# Agent turn robustness
# ---------------------------------------------------------------------------
class TestAgentTurnRobustness:
    """The runtime always terminates a turn and always records the outcome."""

    @staticmethod
    def _fake_argv(monkeypatch, script: str, agent="hermes"):
        """Point one agent adapter at a local script instead of the real CLI.

        The script must emit the provider's own JSONL; a bare ``print`` is not
        a provider event and is correctly recorded as raw, not as a reply.
        """
        adapter = providers.get(agent)
        monkeypatch.setattr(adapter, "available", lambda: sys.executable)
        monkeypatch.setattr(
            adapter, "argv",
            lambda turn: [sys.executable, "-c", script])

    @staticmethod
    def _emit(*events) -> str:
        """Build a script that prints the given provider events as JSONL."""
        body = "\n".join("print(json.dumps(%r))" % (e,) for e in events)
        return "import json\n" + body

    def test_oversized_stdout_line_does_not_strand_turn(self, store_env, monkeypatch):
        """Regression: a >64 KiB line made readline() raise ValueError, skipping
        the status update entirely and leaving the session stuck on "active"."""
        script = ("import sys, json;"
                  "sys.stdout.write('x'*200000 + chr(10));"
                  "print(json.dumps({'type': 'text', 'text': 'tail'}))")
        self._fake_argv(monkeypatch, script)
        s = store_env.create_session("hermes")
        res = asyncio.run(runtime_svc.send(s["id"], "hi"))
        assert res["ok"] is True, res
        assert store_env.get_session(s["id"])["status"] == "done"
        roles = [m["role"] for m in store_env.list_messages(s["id"])]
        assert roles == ["user", "assistant"]

    def test_failed_spawn_reports_failed_status(self, store_env, monkeypatch):
        self._fake_argv(monkeypatch, "print(1)")
        s = store_env.create_session("hermes", cwd="/nonexistent-dir-xyz")
        res = asyncio.run(runtime_svc.send(s["id"], "hi"))
        assert res["ok"] is False
        assert store_env.get_session(s["id"])["status"] == "failed"

    def test_missing_binary_marks_failed_and_notifies(self, store_env, monkeypatch):
        monkeypatch.setattr(providers.get("claude"), "available", lambda: None)
        s = store_env.create_session("claude")
        res = asyncio.run(runtime_svc.send(s["id"], "hi"))
        assert res["ok"] is False
        assert store_env.get_session(s["id"])["status"] == "failed"
        assert store_env.get_session(s["id"])["turn_id"] == ""

    def test_turn_stores_user_and_assistant_messages(self, store_env, monkeypatch):
        self._fake_argv(monkeypatch, self._emit(
            {"type": "text", "text": "hello there"}))
        s = store_env.create_session("hermes")
        asyncio.run(runtime_svc.send(s["id"], "ping"))
        msgs = store_env.list_messages(s["id"])
        assert msgs[0]["role"] == "user" and msgs[0]["content"] == "ping"
        assert "hello there" in msgs[1]["content"]
        assert msgs[1]["role"] == "assistant"

    def test_reply_is_recorded_once(self, store_env, monkeypatch):
        """A provider that emits the same text twice must not double the reply."""
        script = ("import json,sys;"
                  "print(json.dumps({'type':'text','text':'once'}));"
                  "print(json.dumps({'type':'result','exit_code':0,"
                  "'text':'once'}))")
        self._fake_argv(monkeypatch, script)
        s = store_env.create_session("hermes")
        asyncio.run(runtime_svc.send(s["id"], "ping"))
        assistant = [m for m in store_env.list_messages(s["id"])
                     if m["role"] == "assistant"]
        assert len(assistant) == 1
        assert assistant[0]["content"].count("once") == 1

    def test_unknown_session_returns_error(self, store_env):
        assert asyncio.run(runtime_svc.send("nope", "hi"))["ok"] is False

    def test_cancel_of_idle_turn_returns_false(self, store_env):
        assert asyncio.run(runtime_svc.cancel("no-such-session")) is False

    def test_notification_suppressed_when_disabled(self, store_env, monkeypatch):
        store_env.set_settings({"notifications_enabled": "false"})
        self._fake_argv(monkeypatch, self._emit({"type": "text", "text": "x"}))
        s = store_env.create_session("hermes")
        asyncio.run(runtime_svc.send(s["id"], "hi"))
        assert store_env.list_notifications() == []

    def test_notification_created_on_completion(self, store_env, monkeypatch):
        self._fake_argv(monkeypatch, self._emit({"type": "text", "text": "x"}))
        s = store_env.create_session("hermes")
        asyncio.run(runtime_svc.send(s["id"], "hi"))
        notes = store_env.list_notifications()
        assert len(notes) == 1
        assert notes[0]["kind"] == "done"
        assert notes[0]["session_id"] == s["id"]

    def test_tool_events_are_persisted_not_rendered(self, store_env, monkeypatch):
        script = ("import json;"
                  "print(json.dumps({'type':'tool_use','name':'terminal',"
                  "'tool_call_id':'c1','input':{'command':'ls'}}));"
                  "print(json.dumps({'type':'tool_result','name':'terminal',"
                  "'tool_call_id':'c1','output':'a','is_error':False}));"
                  "print(json.dumps({'type':'text','text':'done'}))")
        self._fake_argv(monkeypatch, script)
        s = store_env.create_session("hermes")
        asyncio.run(runtime_svc.send(s["id"], "go"))
        kinds = [e["kind"] for e in store_env.list_events(s["id"])]
        assert "tool_use" in kinds and "tool_result" in kinds
        # Tool output never becomes an assistant message.
        assistant = [m for m in store_env.list_messages(s["id"])
                     if m["role"] == "assistant"]
        assert "ls" not in assistant[0]["content"]

    def test_turn_id_cleared_and_reconciled(self, store_env, monkeypatch):
        self._fake_argv(monkeypatch, self._emit({"type": "text", "text": "x"}))
        s = store_env.create_session("hermes")
        asyncio.run(runtime_svc.send(s["id"], "hi"))
        assert store_env.get_session(s["id"])["turn_id"] == ""
        # A row orphaned by a dead process is recovered at boot.
        store_env.update_session(s["id"], status="active", turn_id="stuck")
        assert store_env.reconcile_active() == 1
        assert store_env.get_session(s["id"])["status"] == "failed"


