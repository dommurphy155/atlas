"""Tests for Pi as an Atlas agent: `atlas setup pi`, chat adapter, discovery.

Filesystem work in temp dirs (PI_CODING_AGENT_DIR); the real ~/.pi is
never touched and no Pi binary is required.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))
sys.path.insert(0, str(REPO / "dashboard"))

from harness import core  # noqa: E402
from harness.pi import PiAdapter, _openai_base  # noqa: E402


@pytest.fixture
def pi_home(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    return tmp_path


def _apply(adapter):
    result = adapter.inspect_and_plan()
    for change in result.changes:
        change.path.parent.mkdir(parents=True, exist_ok=True)
        change.path.write_text(change.new_content)
    return result


def test_registry_includes_pi():
    assert "pi" in core.available_harnesses()
    assert isinstance(core._load_adapter("pi"), PiAdapter)


def test_setup_writes_atlas_provider_and_default(pi_home):
    _apply(PiAdapter())
    models = json.loads((pi_home / "models.json").read_text())
    provider = models["providers"]["atlas"]
    assert provider["baseUrl"] == _openai_base()
    assert provider["api"] == "openai-completions"
    assert provider["apiKey"] == "atlas"
    assert provider["models"][0]["id"] == "atlas"
    settings = json.loads((pi_home / "settings.json").read_text())
    assert settings["defaultProvider"] == "atlas"
    assert settings["defaultModel"] == "atlas"
    assert PiAdapter().config_state()["points_at_proxy"] is True


def test_setup_preserves_other_providers_and_default(pi_home):
    (pi_home / "models.json").write_text(json.dumps(
        {"providers": {"mine": {"baseUrl": "http://x/v1"}}}))
    (pi_home / "settings.json").write_text(json.dumps(
        {"defaultProvider": "mine", "defaultModel": "m1", "theme": "dark"}))
    _apply(PiAdapter())
    models = json.loads((pi_home / "models.json").read_text())
    assert models["providers"]["mine"]["baseUrl"] == "http://x/v1"
    assert "atlas" in models["providers"]
    settings = json.loads((pi_home / "settings.json").read_text())
    assert settings["defaultProvider"] == "mine"
    assert settings["theme"] == "dark"


def test_setup_idempotent(pi_home):
    _apply(PiAdapter())
    assert PiAdapter().inspect_and_plan().changes == []


def test_setup_malformed_models_aborts(pi_home):
    (pi_home / "models.json").write_text("{not json")
    with pytest.raises(core.SetupError):
        PiAdapter().inspect_and_plan()


def test_chat_adapter_argv_and_parse(monkeypatch):
    from api.services.chat import providers
    adapter = providers.get("pi")
    assert adapter is not None and adapter.one_shot
    monkeypatch.setattr(adapter, "available", lambda: "/usr/bin/pi")
    argv = adapter.argv(providers.Turn(prompt="-hi", session_id="s1"))
    assert argv[:5] == ["/usr/bin/pi", "--offline", "--mode", "json", "-p"]
    assert "--session-id" in argv and "s1" in argv
    assert argv[-2:] == ["--", "-hi"]

    lines = [
        '{"type":"session","id":"s1","cwd":"/tmp"}',
        '{"type":"message_update","assistantMessageEvent":'
        '{"type":"thinking_delta","delta":"hmm"}}',
        '{"type":"message_update","assistantMessageEvent":'
        '{"type":"text_delta","delta":"Hello "}}',
        '{"type":"tool_execution_start","toolCallId":"c1",'
        '"toolName":"bash","args":{"command":"echo ok"}}',
        '{"type":"tool_execution_end","toolCallId":"c1","toolName":"bash",'
        '"result":{"content":[{"type":"text","text":"ok\\n"}]},"isError":false}',
        '{"type":"agent_settled","aborted":false}',
    ]
    events = [e for line in lines for e in adapter.parse(line)]
    assert [e.kind for e in events] == [
        "status", "thinking", "text_delta", "tool_use", "tool_result", "done"]
    assert events[0].ref == "s1"
    assert events[-1].status == "done"


def test_chat_adapter_retry_exhausted_is_failed():
    from api.services.chat import providers
    adapter = providers.get("pi")
    events = adapter.parse(
        '{"type":"auto_retry_end","success":false,"attempt":3,'
        '"finalError":"connect ECONNREFUSED"}')
    assert events[0].kind == "done" and events[0].status == "failed"
    assert "ECONNREFUSED" in events[0].text


def test_discovery_and_history(pi_home, monkeypatch):
    from api.services.chat import discovery
    sdir = pi_home / "sessions" / "--tmp-work--"
    sdir.mkdir(parents=True)
    rows = [
        {"type": "session", "version": 3, "id": "pi-sess-1",
         "timestamp": "2026-12-29T18:00:00Z", "cwd": "/tmp/work"},
        {"type": "message", "timestamp": "2026-12-29T18:00:01Z",
         "message": {"role": "user",
                     "content": [{"type": "text", "text": "fix the bug"}]}},
        {"type": "message", "timestamp": "2026-12-29T18:00:02Z",
         "message": {"role": "assistant",
                     "content": [{"type": "text", "text": "done"}]}},
    ]
    (sdir / "2026-12-29_pi-sess-1.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n")
    found = discovery.discover("pi")
    assert len(found) == 1
    assert found[0]["agent"] == "pi"
    assert found[0]["title"] == "fix the bug"
    assert found[0]["cwd"] == "/tmp/work"
    history = discovery.read_history("pi", "pi-sess-1")
    assert [(h["role"], h["content"]) for h in history] == [
        ("user", "fix the bug"), ("assistant", "done")]
