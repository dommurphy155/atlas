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

# Point the dashboard at a throwaway data dir before importing it.
import os
os.environ.setdefault("DASHBOARD_DATA_DIR", "/tmp/atlas-chat-pytest")

from dashboard.api.services.chat import events as ev  # noqa: E402
from dashboard.api.services.chat import agent as agent_svc  # noqa: E402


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
            frame = client.queue.get_nowait()
            assert frame["delta"] == "hello"

        asyncio.run(run())

    def test_ring_buffer_snapshot(self):
        hub = ev.EventHub()
        hub.publish("s2", {"t": "output", "sid": "s2", "delta": "abc"})
        hub.publish("s2", {"t": "output", "sid": "s2", "delta": "def"})
        client = ev.Client()
        hub.register(client)

        async def run():
            await hub.subscribe(client, "s2")
            snap = client.queue.get_nowait()
            assert snap["t"] == "snapshot"
            assert snap["data"] == "abcdef"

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
    def test_claude_assistant_text(self):
        line = json.dumps({"type": "assistant",
                           "message": {"content": [{"type": "text", "text": "Hi"}]}})
        text, ref = agent_svc._parse_line("claude", line)
        assert text == "Hi"

    def test_claude_session_id(self):
        line = json.dumps({"type": "system", "session_id": "abc123"})
        _text, ref = agent_svc._parse_line("claude", line)
        assert ref == "abc123"

    def test_claude_plain_fallback(self):
        text, _ = agent_svc._parse_line("claude", "not json at all")
        assert text == "not json at all"

    def test_codex_text(self):
        line = json.dumps({"msg": {"text": "working"}})
        text, _ = agent_svc._parse_line("codex", line)
        assert text == "working"

    def test_hermes_plain(self):
        text, ref = agent_svc._parse_line("hermes", "Plain reply")
        assert text == "Plain reply" and ref == ""

    def test_blank_line(self):
        assert agent_svc._parse_line("claude", "") == ("", "")


# ---------------------------------------------------------------------------
# argv building
# ---------------------------------------------------------------------------
class TestArgv:
    def test_claude_stream_json(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "_which", lambda n: "/usr/bin/claude")
        cmd = agent_svc._argv("claude", "hi", "", "")
        assert "--output-format" in cmd and "stream-json" in cmd
        assert cmd[cmd.index("-p") + 1] == "hi"

    def test_codex_exec_json(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "_which", lambda n: "/usr/bin/codex")
        cmd = agent_svc._argv("codex", "hi", "", "")
        assert cmd[:2] == ["/usr/bin/codex", "exec"]
        assert "--json" in cmd

    def test_hermes_oneshot(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "_which", lambda n: "/usr/bin/hermes")
        cmd = agent_svc._argv("hermes", "hi", "", "")
        assert "-z" in cmd

    def test_missing_binary_returns_none(self, monkeypatch):
        monkeypatch.setattr(agent_svc, "_which", lambda n: None)
        assert agent_svc._argv("claude", "hi", "", "") is None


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
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(Exception):
            with client.websocket_connect("/api/chat/ws"):
                pass