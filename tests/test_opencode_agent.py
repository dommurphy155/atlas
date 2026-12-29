"""OpenCode agent wiring: harness adapter, chat adapter, discovery.

Event shapes pinned from opencode 1.19.6 `run --format json` against a
mock OpenAI-compatible endpoint (step_start/reasoning/text/tool_use/
step_finish, sessionID on every line, stdin prompt, -s resume).
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from harness.core import HARNESS_IDS, _load_adapter, available_harnesses  # noqa: E402
from harness.opencode import OpenCodeAdapter as HarnessOpenCode  # noqa: E402


def test_registry_includes_opencode():
    assert "opencode" in HARNESS_IDS
    assert "opencode" in available_harnesses()
    assert isinstance(_load_adapter("opencode"), HarnessOpenCode)


def test_harness_plan_merges_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = tmp_path / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({
        "provider": {"other": {"npm": "x"}},
        "permission": {"bash": "ask"},
    }))
    a = HarnessOpenCode()
    plan = a.inspect_and_plan()
    assert len(plan.changes) == 1
    data = json.loads(plan.changes[0].new_content)
    assert data["provider"]["other"] == {"npm": "x"}  # preserved
    assert data["permission"] == {"bash": "ask"}       # preserved
    atlas = data["provider"]["atlas"]
    assert atlas["npm"] == "@ai-sdk/openai-compatible"
    assert atlas["options"]["baseURL"].endswith("/v1")
    assert "anthropic/claude-sonnet-4" in atlas["models"]
    assert data["model"] == "atlas/anthropic/claude-sonnet-4"
    cfg.write_text(plan.changes[0].new_content)
    assert a.inspect_and_plan().changes == []          # idempotent
    assert a.config_state()["points_at_proxy"] is True
    assert a.verify()[0] is True


def test_harness_plan_never_overrides_model(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = tmp_path / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"model": "opencode/some-free-model"}))
    plan = HarnessOpenCode().inspect_and_plan()
    data = json.loads(plan.changes[0].new_content)
    assert data["model"] == "opencode/some-free-model"


def test_harness_malformed_config_aborts(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = tmp_path / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{nope")
    import pytest
    from harness.core import SetupError
    with pytest.raises(SetupError):
        HarnessOpenCode().inspect_and_plan()


# ---------------------------------------------------------------------------
# Chat adapter
# ---------------------------------------------------------------------------
from dashboard.api.services.chat import providers  # noqa: E402


def test_chat_adapter_registered():
    adapter = providers.get("opencode")
    assert adapter is not None
    assert adapter.one_shot and adapter.stdin_prompt
    assert "opencode" in providers.names()


def test_chat_argv(monkeypatch):
    adapter = providers.get("opencode")
    monkeypatch.setattr(adapter, "available", lambda: "/usr/bin/opencode")
    turn = providers.Turn(prompt="hi", model="kilo-auto/free",
                          ref="ses_abc123", permission_mode="full")
    argv = adapter.argv(turn)
    assert argv[:4] == ["/usr/bin/opencode", "run", "--format", "json"]
    assert "--auto" in argv
    assert argv[argv.index("-m") + 1] == "atlas/kilo-auto/free"
    assert argv[argv.index("-s") + 1] == "ses_abc123"
    assert "hi" not in argv  # prompt goes on stdin, never argv
    ask = providers.Turn(prompt="hi", permission_mode="ask")
    assert "--auto" not in adapter.argv(ask)
    bad = providers.Turn(prompt="hi", ref="--dangerously-skip-permissions")
    assert adapter.argv(bad) is None


def test_chat_parse_events():
    adapter = providers.get("opencode")
    lines = [
        '{"type":"step_start","sessionID":"ses_1","part":{"type":"step-start"}}',
        '{"type":"reasoning","sessionID":"ses_1","part":{"type":"reasoning","text":"thinking"}}',
        '{"type":"text","sessionID":"ses_1","part":{"type":"text","text":"Hello"}}',
        '{"type":"tool_use","sessionID":"ses_1","part":{"type":"tool","tool":"bash","callID":"c1","state":{"status":"completed","input":{"command":"echo hi"},"output":"hi\\n"}}}',
        '{"type":"step_finish","sessionID":"ses_1","part":{"reason":"tool-calls","tokens":{"input":10,"output":5,"cache":{"read":0,"write":0}},"cost":0}}',
        '{"type":"step_finish","sessionID":"ses_1","part":{"reason":"stop","tokens":{"input":20,"output":3,"cache":{"read":2,"write":0}},"cost":0.01}}',
    ]
    events = [ev for line in lines for ev in adapter.parse(line)]
    kinds = [ev.kind for ev in events]
    assert kinds == ["status", "thinking", "text_delta", "tool_use",
                     "tool_result", "status", "done"]
    assert all(ev.ref == "ses_1" for ev in events)
    assert events[3].name == "bash" and events[3].meta == "echo hi"
    assert events[4].status == "ok"
    usage = json.loads(events[-1].meta)
    assert usage["usage"]["input_tokens"] == 22  # 20 + 2 cache read
    assert usage["usage"]["output_tokens"] == 3


def test_chat_parse_error():
    adapter = providers.get("opencode")
    events = adapter.parse(
        '{"type":"error","sessionID":"ses_1","error":{"name":"APIError",'
        '"data":{"message":"boom"}}}')
    assert [ev.kind for ev in events] == ["error", "done"]
    assert events[-1].status == "failed" and "boom" in events[-1].text


def test_child_env_injects_atlas_provider():
    env = providers.child_env("opencode", "full", model="kilo-auto/free")
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    atlas = cfg["provider"]["atlas"]
    assert atlas["options"]["baseURL"].endswith("/v1")
    assert "kilo-auto/free" in atlas["models"]


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def test_discovery_reads_sqlite_store(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db = tmp_path / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE session (id TEXT, parent_id TEXT, directory TEXT,"
        " title TEXT, time_updated INTEGER);"
        "CREATE TABLE message (id TEXT, session_id TEXT,"
        " time_created INTEGER, data TEXT);"
        "CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT,"
        " time_created INTEGER, data TEXT);")
    conn.execute("INSERT INTO session VALUES ('ses_1', NULL, '/work',"
                 " 'Fix bug', 1798568363000)")
    conn.execute("INSERT INTO message VALUES ('m1', 'ses_1', 1000, ?)",
                 (json.dumps({"role": "user"}),))
    conn.execute("INSERT INTO message VALUES ('m2', 'ses_1', 2000, ?)",
                 (json.dumps({"role": "assistant"}),))
    conn.execute("INSERT INTO part VALUES ('p1', 'm1', 'ses_1', 1000, ?)",
                 (json.dumps({"type": "text", "text": "fix it"}),))
    conn.execute("INSERT INTO part VALUES ('p2', 'm2', 'ses_1', 2000, ?)",
                 (json.dumps({"type": "text", "text": "done"}),))
    conn.commit(); conn.close()
    from dashboard.api.services.chat import discovery
    rows = discovery.discover("opencode", 10)
    assert len(rows) == 1
    assert rows[0]["id"] == "ses_1" and rows[0]["cwd"] == "/work"
    assert rows[0]["resumable"] is True
    history = discovery.read_history("opencode", "ses_1")
    assert [(h["role"], h["content"]) for h in history] == [
        ("user", "fix it"), ("assistant", "done")]


def test_chat_parse_error_v2_shape():
    # opencode 2.5.x: {type,message,status} — reading only the v1
    # {name,data.message} shape hid every failure behind "OpenCode error".
    adapter = providers.get("opencode")
    events = adapter.parse(
        '{"type":"error","sessionID":"ses_1","error":{'
        '"type":"provider.invalid-request","message":"context exceeded",'
        '"status":400}}')
    assert [ev.kind for ev in events] == ["error", "done"]
    assert "context exceeded" in events[-1].text
    assert "400" in events[-1].text


def test_chat_parse_retry_v2_visible():
    adapter = providers.get("opencode")
    events = adapter.parse(
        '{"type":"retry","sessionID":"ses_1","attempt":3,"error":{'
        '"type":"provider.rate-limit","message":"slow down","status":429}}')
    assert events[0].kind == "thinking"
    assert "attempt 3" in events[0].text and "slow down" in events[0].text


def test_discovery_reads_v2_sqlite_store(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    db = tmp_path / "opencode" / "opencode.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.executescript(
        "CREATE TABLE session_v2 (id TEXT, parent_id TEXT, directory TEXT,"
        " title TEXT, time_updated INTEGER, time_archived INTEGER);"
        "CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT,"
        " seq INTEGER, time_created INTEGER, data TEXT);"
        "CREATE TABLE session_part (message_id TEXT, session_id TEXT,"
        " ordinal INTEGER, type TEXT, time_created INTEGER, data TEXT);")
    conn.execute("INSERT INTO session_v2 VALUES ('ses_2', NULL, '/work',"
                 " NULL, 1798568363000, NULL)")
    conn.execute("INSERT INTO session_message VALUES ('m1', 'ses_2',"
                 " 'user', 1, 1000, ?)",
                 (json.dumps({"text": "fix the bug\n"}),))
    conn.execute("INSERT INTO session_message VALUES ('m2', 'ses_2',"
                 " 'assistant', 2, 2000, '{}')")
    conn.execute("INSERT INTO session_part VALUES ('m2', 'ses_2', 0,"
                 " 'text', 2000, ?)",
                 (json.dumps({"type": "text", "text": "done"}),))
    conn.commit(); conn.close()
    from dashboard.api.services.chat import discovery
    rows = discovery.discover("opencode", 10)
    assert len(rows) == 1
    assert rows[0]["id"] == "ses_2" and rows[0]["title"] == "fix the bug"
    history = discovery.read_history("opencode", "ses_2")
    assert [(h["role"], h["content"]) for h in history] == [
        ("user", "fix the bug"), ("assistant", "done")]
