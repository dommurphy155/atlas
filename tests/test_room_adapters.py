"""Room adapter unit tests: context assembly caps, role policy
hard-denies, Codex read-only params, Hermes overlay, Claude argv.
Live harness tests are separate (scratch repos, real binaries)."""
from __future__ import annotations

import os

import pytest

from dashboard.api.services.room import adapters
from dashboard.api.services.room.adapters import (
    ClaudeRoomAdapter, CodexRoomAdapter, HermesRoomAdapter,
    assemble_activation)


def test_activation_assembly_caps():
    text = assemble_activation(
        "hermes", prompt="do it", digest="d" * 50000,
        recent=["r" * 5000] * 20, pinned=["fact"],
        artifact_refs=["diff:abc"], include_role=True)
    assert len(text) <= adapters.ACTIVATION_CAP + 100
    assert "atlas_delegate" in text          # role prompt
    assert "truncated" in text
    assert "do it" in text


def test_role_prompts_carry_contract():
    assert "single writer" in adapters.ROLE_PROMPTS["claude"]
    assert "read-only" in adapters.ROLE_PROMPTS["codex"]
    assert "mcp__atlas_room__atlas_delegate" in \
        adapters.ROLE_PROMPTS["hermes"]


def test_claude_policy_scope(tmp_path):
    room = str(tmp_path)
    adapter = ClaudeRoomAdapter(room_id="r", room_cwd=room)
    adapter._scope = ["src"]
    adapter._forbidden = ["src/secret_dir"]
    edit = lambda p: {"tool_name": "Edit", "input": {"file_path": p}}
    assert adapter._policy_decision(
        edit(str(tmp_path / "src/a.py"))) == "allow"
    assert adapter._policy_decision(
        edit(str(tmp_path / "other/a.py"))) == "deny"
    assert adapter._policy_decision(edit("/etc/passwd")) == "deny"
    assert adapter._policy_decision(
        edit(str(tmp_path / "src/.env"))) == "deny"
    assert adapter._policy_decision(
        edit(str(tmp_path / "src/secret_dir/k.py"))) == "deny"
    assert adapter._policy_decision(
        {"tool_name": "Read",
         "input": {"file_path": str(tmp_path / "x.py")}}) == "allow"
    # Shell goes to Dominic's card (callback), not auto-decided.
    assert adapter._policy_decision(
        {"tool_name": "Bash", "input": {"command": "pytest"}}) is None


def test_claude_argv_room_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.path.expanduser("~/.local/bin")
                       + os.pathsep + os.environ.get("PATH", ""))
    adapter = ClaudeRoomAdapter(room_id="r", room_cwd=str(tmp_path))
    argv = adapter.argv("123e4567-e89b-12d3-a456-426614174000")
    if argv is None:
        pytest.skip("claude not installed")
    assert "acceptEdits" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "default"
    assert "--permission-prompt-tool" in argv
    assert "--append-system-prompt" in argv
    assert "Task" in argv  # disallowed nested teams


def test_codex_readonly_params(tmp_path):
    snap = tmp_path / "snap"
    snap.mkdir()
    adapter = CodexRoomAdapter(room_id="r", room_cwd=str(tmp_path),
                               snapshot_cwd=str(snap))
    thread = adapter.thread_params()
    assert thread["sandbox"] == "read-only"
    assert thread["cwd"] == str(snap)
    assert thread["config"] == {"mcp_servers": {}}
    assert thread["approvalsReviewer"] == "user"
    adapter._thread_id = "th1"
    turn = adapter.turn_params("review")
    assert turn["sandboxPolicy"] == {"type": "readOnly",
                                     "networkAccess": False}
    # Every approval ask auto-denied (escalation), never carded.
    assert adapter._policy_decision(
        {"tool_name": "file_change", "input": {}}) == "deny"
    assert adapter._policy_decision(
        {"tool_name": "command_execution",
         "input": {"command": "ls"}}) == "deny"


def test_codex_refuses_live_tree(tmp_path):
    with pytest.raises(ValueError, match="snapshot"):
        CodexRoomAdapter(room_id="r", room_cwd=str(tmp_path),
                         snapshot_cwd=str(tmp_path))


def test_hermes_policy_and_overlay(tmp_path, monkeypatch):
    adapter = HermesRoomAdapter(room_id="r-test",
                                room_cwd=str(tmp_path),
                                delegate_queue=str(tmp_path / "q.jsonl"))
    assert adapter._policy_decision(
        {"tool_name": "edit", "input": {}}) == "deny"
    assert adapter._policy_decision(
        {"tool_name": "terminal", "input": {}}) == "deny"
    # Overlay: manual approvals + terminal deny-all, in a temp data dir.
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path / "data"))
    home = adapters.ensure_room_hermes_home("r-test")
    if not home:
        pytest.skip("no ~/.hermes on this machine")
    import yaml
    cfg = yaml.safe_load(open(os.path.join(home, "config.yaml")))
    assert cfg["approvals"]["mode"] == "manual"
    assert "*" in cfg["approvals"]["deny"]


def test_make_adapter_unknown():
    with pytest.raises(ValueError):
        adapters.make_adapter("gpt", room_id="r", room_cwd="/tmp")
