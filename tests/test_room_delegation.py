"""Room delegation contract tests (§2.6): golden delegations,
malformed-argument fuzzing, role contract, scope/forbidden paths,
budget clamping vs remaining chain, plan/payload schemas, MCP tool
surface, fail-safe manual dispatch."""
from __future__ import annotations

import copy
import itertools
import json
import os
import subprocess
import sys

import pytest

from dashboard.api.services.room import delegate_mcp
from dashboard.api.services.room.delegation import (
    ATLAS_DELEGATE_TOOL, ChainBudget, delegation_unavailable_card,
    manual_dispatch, path_in_scope, validate_accept_ack,
    validate_blocked, validate_done, validate_envelope, validate_plan,
    validate_verdict)

GOLDEN_CLAUDE = {
    "type": "implement", "to": "claude",
    "intent": "Add session export button",
    "objective": "GET export endpoint + header button downloads .md",
    "scope_files": ["dashboard/api/routers/chat_pkg/",
                    "dashboard/web/src/pages/chat/"],
    "forbidden_paths": ["data/"],
    "acceptance_criteria": ["tests pass", "screenshot at 390px"],
    "context_refs": ["room_msg:m1", "file:dashboard/api/routers/chat.py"],
    "output_format": "summary + files changed + tests run",
    "budget": {"max_harness_turns": 25, "max_tokens": 200000,
               "deadline_min": 15},
    "review": {"reviewer": "codex", "max_cycles": 3},
}
GOLDEN_CODEX = {
    "type": "review", "to": "codex",
    "intent": "Review export diff",
    "objective": "Verdict pass/fail against acceptance criteria",
    "scope_files": ["dashboard/api/routers/chat_pkg/"],
    "acceptance_criteria": ["no IDOR", "markdown escaped"],
    "context_refs": ["diff:abc123", "checkpoint:cp_1"],
    "budget": {"max_harness_turns": 10, "deadline_min": 5},
}


@pytest.fixture()
def room(tmp_path):
    (tmp_path / "dashboard/api/routers/chat_pkg").mkdir(parents=True)
    (tmp_path / "dashboard/api/routers/chat.py").write_text("x=1\n")
    (tmp_path / "dashboard/web/src/pages/chat").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    return str(tmp_path)


def test_golden_claude(room):
    result = validate_envelope(copy.deepcopy(GOLDEN_CLAUDE),
                               room_cwd=room, delegator="hermes")
    assert result.ok, result.errors
    env = result.envelope
    assert env["from"] == "hermes" and env["to"] == "claude"
    assert env["task_id"].startswith("t_")
    assert env["idempotency_key"]
    assert env["review"] == {"reviewer": "codex", "max_cycles": 3}
    assert any("warn-only" in w for w in result.warnings)


def test_golden_codex_review_and_investigate(room):
    assert validate_envelope(copy.deepcopy(GOLDEN_CODEX),
                             room_cwd=room).ok
    inv = copy.deepcopy(GOLDEN_CODEX)
    inv["type"] = "investigate"
    assert validate_envelope(inv, room_cwd=room).ok


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(to="codex"),                    # codex implement
    lambda e: e.update(to="hermes"),                   # hermes assignee
    lambda e: e.update(type="review"),                 # claude review
    lambda e: e.update(**{"from": "claude"}),          # worker delegates
    lambda e: e.update(type="deploy"),
    lambda e: e.update(to="gpt"),
    lambda e: e.pop("intent"),
    lambda e: e.pop("objective"),
    lambda e: e.update(acceptance_criteria=[]),
    lambda e: e.update(scope_files=[]),
    lambda e: e.update(scope_files=["/etc/passwd"]),
    lambda e: e.update(scope_files=["../outside.py"]),
    lambda e: e.update(scope_files=["dashboard/../../etc/x"]),
    lambda e: e.update(scope_files=[".env"]),
    lambda e: e.update(scope_files=["config/.env.local"]),
    lambda e: e.update(scope_files=[".git/config"]),
    lambda e: e.update(scope_files=["keys/id_rsa"]),
    lambda e: e.update(scope_files=["certs/server.pem"]),
    lambda e: e.update(scope_files=["app_secret.py"]),
    lambda e: e.update(scope_files=["data/keys.txt"]),
    lambda e: e.update(forbidden_paths=["dashboard/api"]),
    lambda e: e.update(context_refs=["http://evil/x"]),
    lambda e: e.update(context_refs=["file:/etc/passwd"]),
    lambda e: e.update(context_refs=["file:.env"]),
    lambda e: e.update(budget={"max_harness_turns": 0}),
    lambda e: e.update(budget={"max_harness_turns": "25"}),
    lambda e: e.update(budget={"max_harness_turns": True}),
    lambda e: e.update(budget={"surprise": 1}),
    lambda e: e.update(review={"reviewer": "claude", "max_cycles": 2}),
    lambda e: e.update(review={"reviewer": "codex", "max_cycles": 0}),
    lambda e: e.update(unknown_field=1),
    lambda e: e.update(intent="x" * 301),
    lambda e: e.update(scope_files="dashboard/"),
    lambda e: e.update(acceptance_criteria="tests pass"),
])
def test_malformed_rejected(room, mutate):
    env = copy.deepcopy(GOLDEN_CLAUDE)
    mutate(env)
    result = validate_envelope(env, room_cwd=room, delegator="hermes")
    assert not result.ok
    assert result.envelope is None
    assert result.errors
    assert "REJECTED" in result.tool_result_text()


@pytest.mark.parametrize("raw", [None, "delegate to claude please",
                                 "```json\n{}\n```", 42, [], True])
def test_prose_never_dispatches(room, raw):
    assert not validate_envelope(raw, room_cwd=room).ok


def test_symlink_escape_rejected(room, tmp_path):
    outside = tmp_path.parent / "outside-room-target"
    outside.mkdir(exist_ok=True)
    link = tmp_path / "linkdir"
    if not link.exists():
        link.symlink_to(outside, target_is_directory=True)
    env = copy.deepcopy(GOLDEN_CLAUDE)
    env["scope_files"] = ["linkdir/evil.py"]
    assert not validate_envelope(env, room_cwd=room).ok


def test_budget_clamped_vs_chain(room):
    env = copy.deepcopy(GOLDEN_CLAUDE)
    env["budget"] = {"max_harness_turns": 500, "deadline_min": 999}
    env["review"] = {"reviewer": "codex", "max_cycles": 3}
    chain = ChainBudget(steps_used=10, review_cycles_used=2)
    result = validate_envelope(env, room_cwd=room, chain=chain)
    assert result.ok, result.errors
    assert result.envelope["budget"]["max_harness_turns"] == 50
    assert result.envelope["budget"]["deadline_min"] == 30
    assert result.envelope["review"]["max_cycles"] == 1
    assert len(result.clamped) == 3


def test_chain_hard_limit_and_fanout(room):
    env = copy.deepcopy(GOLDEN_CLAUDE)
    hard = validate_envelope(env, room_cwd=room,
                             chain=ChainBudget(steps_used=20))
    assert not hard.ok and any("hard limit" in e for e in hard.errors)
    fan = validate_envelope(env, room_cwd=room, chain=ChainBudget(
        delegations_this_activation=2))
    assert not fan.ok and any("fan-out" in e for e in fan.errors)
    cycles = validate_envelope(env, room_cwd=room, chain=ChainBudget(
        review_cycles_used=3))
    assert not cycles.ok and any("cycle" in e for e in cycles.errors)
    soft = validate_envelope(env, room_cwd=room,
                             chain=ChainBudget(steps_used=12))
    assert soft.ok and any("soft" in w for w in soft.warnings)


def test_forged_from_rejected(room):
    env = copy.deepcopy(GOLDEN_CLAUDE)
    env["from"] = "dominic"
    assert not validate_envelope(env, room_cwd=room,
                                 delegator="hermes").ok


def test_manual_dispatch_fail_safe(room):
    card = delegation_unavailable_card("tool unavailable", "plan text")
    assert card["needs_human"] and "manual_dispatch" in card["actions"]
    result = manual_dispatch(copy.deepcopy(GOLDEN_CLAUDE), room_cwd=room)
    assert result.ok and result.envelope["from"] == "dominic"


def test_path_in_scope():
    scope = ["dashboard/api", "README.md"]
    forbidden = ["dashboard/api/secrets_dir"]
    assert path_in_scope("dashboard/api/x.py", scope, forbidden)
    assert path_in_scope("README.md", scope, forbidden)
    assert not path_in_scope("dashboard/web/x.py", scope, forbidden)
    assert not path_in_scope("dashboard/api/secrets_dir/k", scope,
                             forbidden)
    assert not path_in_scope("../x.py", scope, forbidden)
    assert not path_in_scope("dashboard/api/.env", scope, forbidden)


# -- plan + payloads ---------------------------------------------------------
def test_plan_card():
    plan, errors = validate_plan({
        "title": "Export feature",
        "items": [
            {"id": "p1", "title": "Implement", "owner": "claude",
             "kind": "implement"},
            {"id": "p2", "title": "Review", "owner": "codex",
             "kind": "review", "depends_on": ["p1"]},
            {"id": "p3", "title": "Report", "owner": "hermes",
             "depends_on": ["p2"]},
        ]})
    assert not errors and plan is not None
    card = plan.to_card()
    assert card["kind"] == "plan" and card["auto_proceed"] is True
    assert card["items"][1]["depends_on"] == ["p1"]


@pytest.mark.parametrize("raw", [
    {"title": "x", "items": [{"title": "a", "owner": "codex",
                              "kind": "implement"}]},
    {"title": "x", "items": [{"title": "a", "owner": "hermes",
                              "kind": "fix"}]},
    {"title": "x", "items": [
        {"id": "a", "title": "a", "owner": "claude",
         "depends_on": ["b"]},
        {"id": "b", "title": "b", "owner": "claude",
         "depends_on": ["a"]}]},
    {"title": "x", "items": [{"title": "a", "owner": "claude",
                              "depends_on": ["nope"]}]},
    {"items": [{"title": "a", "owner": "claude"}]},
    {"title": "x", "items": []},
])
def test_plan_rejected(raw):
    plan, errors = validate_plan(raw)
    assert plan is None and errors


def test_payloads():
    assert validate_accept_ack({"task_id": "t_1", "accepted": True}) == []
    assert validate_accept_ack({"task_id": "t_1", "accepted": False})
    assert validate_accept_ack({"task_id": "t_1", "accepted": False,
                                "objection": "scope wrong"}) == []
    assert validate_blocked({"task_id": "t_1", "blocker": "no key",
                             "needs": "decision",
                             "from_whom": "dominic"}) == []
    assert validate_blocked({"task_id": "t_1", "blocker": "x"})
    assert validate_done({
        "task_id": "t_1", "summary": "done", "files_changed": ["a.py"],
        "tests_run": [{"command": "pytest", "result": "pass"}],
        "not_verified": ["huge sessions"]}) == []
    assert validate_done({"task_id": "t_1", "summary": "done"})
    assert validate_done({
        "task_id": "t_1", "summary": "s", "files_changed": [],
        "tests_run": [{"command": "pytest", "result": "green"}],
        "not_verified": []})
    assert validate_verdict({"task_id": "t_1", "verdict": "pass",
                             "findings": []}) == []
    assert validate_verdict({
        "task_id": "t_1", "verdict": "fail",
        "findings": [{"severity": "high", "summary": "IDOR",
                      "evidence": "api/export.py:42",
                      "fix": "check ownership"}]}) == []
    assert validate_verdict({"task_id": "t_1", "verdict": "fail",
                             "findings": []})
    assert validate_verdict({
        "task_id": "t_1", "verdict": "fail",
        "findings": [{"severity": "high", "summary": "IDOR",
                      "evidence": "somewhere in export"}]})


# -- MCP tool surface ---------------------------------------------------------
def test_mcp_handle_delegate(room, tmp_path, monkeypatch):
    queue = tmp_path / "queue.jsonl"
    monkeypatch.setenv("ATLAS_ROOM_CWD", room)
    monkeypatch.setenv("ATLAS_ROOM_ID", "room-test")
    monkeypatch.setenv("ATLAS_ROOM_DELEGATE_QUEUE", str(queue))
    bad = delegate_mcp.handle_delegate({"to": "codex",
                                        "type": "implement"})
    assert bad["isError"] is True
    assert delegate_mcp.load_queue(queue) == []
    good = delegate_mcp.handle_delegate(copy.deepcopy(GOLDEN_CLAUDE))
    assert good["isError"] is False
    records = delegate_mcp.load_queue(queue)
    assert len(records) == 1
    assert records[0]["room_id"] == "room-test"
    assert records[0]["envelope"]["to"] == "claude"


def test_mcp_protocol(room, tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_ROOM_CWD", room)
    monkeypatch.setenv("ATLAS_ROOM_DELEGATE_QUEUE",
                       str(tmp_path / "q.jsonl"))
    init = delegate_mcp.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05"}})
    assert init["result"]["serverInfo"]["name"] == "atlas-room"
    tools = delegate_mcp.handle_request(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert tools["result"]["tools"][0]["name"] == "atlas_delegate"
    schema = tools["result"]["tools"][0]["inputSchema"]
    assert schema["properties"]["to"]["enum"] == ["claude", "codex"]
    assert delegate_mcp.handle_request(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    unknown = delegate_mcp.handle_request(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "rm_rf", "arguments": {}}})
    assert unknown["result"]["isError"] is True


def test_mcp_stdio_subprocess(room, tmp_path):
    """The real stdio server Hermes spawns: initialize, list, call."""
    queue = tmp_path / "queue.jsonl"
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {**os.environ, "PYTHONPATH": repo, "ATLAS_ROOM_CWD": room,
           "ATLAS_ROOM_ID": "room-stdio",
           "ATLAS_ROOM_DELEGATE_QUEUE": str(queue)}
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2024-11-05",
                    "capabilities": {}, "clientInfo": {"name": "t"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "atlas_delegate",
                    "arguments": GOLDEN_CODEX}},
    ]
    proc = subprocess.run(
        [sys.executable, "-m",
         "dashboard.api.services.room.delegate_mcp"],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True, text=True, timeout=30, env=env, cwd=repo)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines()
               if line.strip()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert replies[2]["result"]["isError"] is False
    assert len(delegate_mcp.load_queue(queue)) == 1


def test_fuzz_never_crashes(room):
    """Malformed-argument fuzz: random mutations must yield a clean
    ok/reject, never an exception (weak-model contract, §2.6)."""
    import random
    rng = random.Random(20261215)
    junk = [None, True, 0, -1, 3.5, "", "x", [], {}, ["a"], {"a": 1},
            ["../x"], "claude", "implement", 10 ** 9]
    keys = list(GOLDEN_CLAUDE) + ["budget", "review", "from"]
    for _ in range(400):
        env = copy.deepcopy(GOLDEN_CLAUDE)
        for _ in range(rng.randint(1, 3)):
            key = rng.choice(keys)
            if rng.random() < 0.3:
                env.pop(key, None)
            else:
                env[key] = copy.deepcopy(rng.choice(junk))
        result = validate_envelope(env, room_cwd=room,
                                   delegator="hermes")
        assert isinstance(result.ok, bool)
        if result.ok:
            assert result.envelope["to"] in ("claude", "codex")
            assert result.envelope["budget"]["max_harness_turns"] <= 50
    for a, b in itertools.product(junk, repeat=2):
        validate_envelope({"to": a, "type": b}, room_cwd=room)
