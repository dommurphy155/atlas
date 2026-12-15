"""Tests for the Chat workspace backend (events, parsers, store, auth).

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_chat_backend.py -v
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# DASHBOARD_DATA_DIR is pinned for the whole session by tests/conftest.py
# (before any dashboard import), so no per-module /tmp default is needed.

from dashboard.api.services.chat import events as ev  # noqa: E402
from dashboard.api.services.chat import providers as agent_svc  # noqa: E402


# ---------------------------------------------------------------------------
# Event hub
# ---------------------------------------------------------------------------
class TestEventHub:
    def test_publish_reaches_subscriber(self):
        hub = ev.EventHub()
        client = ev.Client()
        hub.register(client)

        async def run():
            await hub.subscribe(client, "s1")
            hub.publish("s1", {"t": "output", "sid": "s1", "delta": "hello"})
            # The subscribe marker is queued first; the live frame follows.
            frames = []
            while not client.queue.empty():
                frames.append(client.queue.get_nowait())
            live = [f for f in frames if f["t"] == "output"]
            assert live and live[0]["delta"] == "hello"
            assert live[0]["seq"] == 1

        asyncio.run(run())

    def test_ring_buffer_replays_by_seq(self):
        hub = ev.EventHub()
        hub.publish("s2", {"t": "output", "sid": "s2", "delta": "abc"})
        hub.publish("s2", {"t": "output", "sid": "s2", "delta": "def"})
        client = ev.Client()
        hub.register(client)

        async def run():
            # A fresh subscriber replays the retained frames in order.
            await hub.subscribe(client, "s2")
            frames = []
            while not client.queue.empty():
                frames.append(client.queue.get_nowait())
            deltas = [f["delta"] for f in frames if f["t"] == "output"]
            assert deltas == ["abc", "def"]

        asyncio.run(run())

    def test_subscribe_after_resumes_past_frames(self):
        hub = ev.EventHub()
        for piece in ("a", "b", "c"):
            hub.publish("s3", {"t": "output", "sid": "s3", "delta": piece})
        client = ev.Client()
        hub.register(client)

        async def run():
            await hub.subscribe(client, "s3", after=2)
            frames = []
            while not client.queue.empty():
                frames.append(client.queue.get_nowait())
            deltas = [f["delta"] for f in frames if f["t"] == "output"]
            assert deltas == ["c"]  # already saw seq 1 and 2

        asyncio.run(run())

    def test_overflow_triggers_resync(self):
        client = ev.Client()
        client.queue = asyncio.Queue(2)
        client.offer({"t": "a"})
        client.offer({"t": "b"})
        client.offer({"t": "c"})  # overflow
        frames = []
        while not client.queue.empty():
            frames.append(client.queue.get_nowait())
        assert any(f.get("t") == "resync" for f in frames)


# ---------------------------------------------------------------------------
# Agent parsers
# ---------------------------------------------------------------------------
class TestParsers:
    """Provider parsers turn native CLI lines into normalised events."""

    def _kinds(self, agent, line):
        return [e.kind for e in agent_svc.get(agent).parse(line)]

    def test_claude_assistant_text(self):
        line = json.dumps({"type": "assistant",
                           "message": {"content": [{"type": "text", "text": "Hi"}]}})
        events = agent_svc.get("claude").parse(line)
        assert [e.text for e in events if e.kind == "text"] == ["Hi"]

    def test_claude_partial_delta(self):
        line = json.dumps({"type": "stream_event", "session_id": "abc123",
                           "event": {"type": "content_block_delta",
                                     "delta": {"type": "text_delta",
                                               "text": "Hel"}}})
        events = agent_svc.get("claude").parse(line)
        assert [(e.kind, e.text, e.ref) for e in events] == [
            ("text_delta", "Hel", "abc123")]

    def test_claude_tool_use_is_not_text(self):
        line = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "call_1", "name": "Read",
             "input": {"file_path": "/etc/hostname"}}]}})
        events = agent_svc.get("claude").parse(line)
        assert [e.kind for e in events] == ["tool_use"]
        assert events[0].name == "Read"
        assert events[0].meta == "/etc/hostname"

    def test_claude_tool_result_is_not_text(self):
        line = json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "call_1",
             "content": "vmi3208979"}]}})
        events = agent_svc.get("claude").parse(line)
        assert [e.kind for e in events] == ["tool_result"]
        assert events[0].status == "ok"

    def test_claude_result_is_terminal_not_text(self):
        line = json.dumps({"type": "result", "subtype": "success",
                           "result": "Hi", "session_id": "s"})
        events = agent_svc.get("claude").parse(line)
        assert [(e.kind, e.status) for e in events] == [("done", "done")]

    def test_claude_error_result_marks_failure(self):
        line = json.dumps({"type": "result", "subtype": "error_max_turns",
                           "is_error": True, "result": "boom"})
        events = agent_svc.get("claude").parse(line)
        assert events[0].kind == "done" and events[0].status == "failed"

    def test_claude_plain_line_is_raw_not_conversation(self):
        events = agent_svc.get("claude").parse("not json at all")
        assert [e.kind for e in events] == ["raw"]

    def test_codex_thread_id_captured(self):
        line = json.dumps({"type": "thread.started",
                           "thread_id": "01a22d9f"})
        events = agent_svc.get("codex").parse(line)
        assert events[0].ref == "01a22d9f"

    def test_codex_agent_message_is_text(self):
        line = json.dumps({"type": "item.completed", "item": {
            "id": "item_0", "type": "agent_message", "text": "working"}})
        events = agent_svc.get("codex").parse(line)
        assert [(e.kind, e.text) for e in events] == [("text", "working")]

    def test_codex_command_is_activity_not_text(self):
        line = json.dumps({"type": "item.completed", "item": {
            "id": "item_1", "type": "command_execution",
            "command": "ls", "aggregated_output": "a\nb", "exit_code": 0}})
        events = agent_svc.get("codex").parse(line)
        assert [e.kind for e in events] == ["tool_result"]
        assert events[0].status == "ok"

    def test_hermes_session_line(self):
        events = agent_svc.get("hermes").parse("Session: local-abc\n")
        assert events[0].ref == "local-abc"

    def test_hermes_tool_events(self):
        use = json.dumps({"type": "tool_use", "name": "terminal",
                          "tool_call_id": "c1", "input": {"command": "ls"}})
        res = json.dumps({"type": "tool_result", "name": "terminal",
                          "tool_call_id": "c1", "output": "x", "is_error": False})
        assert [e.kind for e in agent_svc.get("hermes").parse(use)] == ["tool_use"]
        assert [e.kind for e in agent_svc.get("hermes").parse(res)] == ["tool_result"]

    def test_blank_line(self):
        assert agent_svc.get("claude").parse("") == []
        assert agent_svc.get("claude").parse("   \n") == []


# ---------------------------------------------------------------------------
# argv building
# ---------------------------------------------------------------------------
class TestArgv:
    def test_claude_stream_json_input(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: "/usr/bin/claude")
        cmd = agent_svc.get("claude").argv(agent_svc.Turn(prompt="hi"))
        assert "--output-format" in cmd and "stream-json" in cmd
        assert "--input-format" in cmd
        assert "--include-partial-messages" in cmd
        assert "hi" not in cmd  # prompt arrives on stdin, not argv

    def test_claude_resume_and_session_id(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: "/usr/bin/claude")
        cmd = agent_svc.get("claude").argv(
            agent_svc.Turn(prompt="hi", session_id="sid-1"))
        assert cmd[cmd.index("--session-id") + 1] == "sid-1"
        cmd = agent_svc.get("claude").argv(
            agent_svc.Turn(prompt="hi", ref="r-1"))
        assert cmd[cmd.index("--resume") + 1] == "r-1"

    def test_codex_exec_json(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: "/usr/bin/codex")
        cmd = agent_svc.get("codex").argv(agent_svc.Turn(prompt="hi"))
        assert cmd[:2] == ["/usr/bin/codex", "exec"]
        assert "--json" in cmd

    def test_codex_resume_uses_thread_id(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: "/usr/bin/codex")
        cmd = agent_svc.get("codex").argv(
            agent_svc.Turn(prompt="hi", ref="01a22d9f"))
        assert cmd[:4] == ["/usr/bin/codex", "exec", "resume", "01a22d9f"]

    def test_hermes_structured_output(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: "/usr/bin/hermes")
        cmd = agent_svc.get("hermes").argv(agent_svc.Turn(prompt="hi"))
        # Hermes 0.19 has no --format stream-json (verified live: the
        # old argv died on argparse). -Q plain text is the contract.
        assert "chat" in cmd and "-Q" in cmd
        assert "--format" not in cmd and "--in" not in cmd

    def test_missing_binary_returns_none(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "which", lambda n: None)
        assert agent_svc.get("claude").argv(agent_svc.Turn(prompt="hi")) is None

    def test_unknown_agent(self):
        assert agent_svc.get("not-an-agent") is None


# ---------------------------------------------------------------------------
# Auth on routes
# ---------------------------------------------------------------------------
class TestRoutes:
    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
        from fastapi.testclient import TestClient

        from dashboard.api.main import app
        return TestClient(app)

    def test_agents_requires_session(self, client):
        assert client.get("/api/chat/agents").status_code == 401

    def test_sessions_requires_session(self, client):
        assert client.get("/api/chat/sessions").status_code == 401

    def test_terminals_requires_session(self, client):
        assert client.get("/api/chat/terminals").status_code == 401

    def test_ws_rejects_without_session(self, client):
        with pytest.raises(Exception):  # noqa: B017 — TestClient surfaces WS close as a transport exception
            with client.websocket_connect("/api/chat/ws"):
                pass