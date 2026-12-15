"""Room dispatcher tests (spec §2.3-2.7, §2.9, §5 step 2).

Scripted fake agents only — no live harness, no Hermes dependency.
Deterministic: injected fake clock, tiny real timeouts where asyncio
waiting is the mechanism under test.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dashboard.api.services.room.dispatcher import (  # noqa: E402
    AgentDiedError,
    AgentEvent,
    DispatcherConfig,
    InMemoryRoomStore,
    RoomDispatcher,
    adapt_store,
    parse_mentions,
)
from dashboard.api.services.room.safeguards import (  # noqa: E402
    evaluate_action,
    make_remembered,
)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class Tracker:
    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.order: list[str] = []


class ScriptedAdapter:
    """Each activation pops the next script: a list of AgentEvent, an
    exception to raise, or a callable(ctx) -> async/sync iterable.
    Exhausted scripts default to a unique DONE."""

    def __init__(self, agent, scripts=None, tracker=None):
        self.agent = agent
        self.scripts = list(scripts or [])
        self.tracker = tracker or Tracker()
        self.activations = []
        self.interrupt_calls = 0
        self.stop_calls = 0
        self._n = 0

    async def activate(self, room, agent, envelope, ctx):
        self._n += 1
        n = self._n
        self.activations.append(ctx)
        self.tracker.active += 1
        self.tracker.max_active = max(self.tracker.max_active, self.tracker.active)
        self.tracker.order.append(agent)
        try:
            script = self.scripts.pop(0) if self.scripts else None
            if script is None:
                yield AgentEvent.result("DONE", f"{agent} done {n}")
                return
            if isinstance(script, Exception):
                raise script
            if callable(script):
                produced = script(ctx)
                if hasattr(produced, "__aiter__"):
                    async for event in produced:
                        yield event
                else:
                    for event in produced:
                        yield event
                return
            for event in script:
                yield event
        finally:
            self.tracker.active -= 1

    def interrupt(self, agent):
        self.interrupt_calls += 1

    def stop(self, agent=None):
        self.stop_calls += 1


def envelope(**over):
    env = {
        "task_id": "t_1", "type": "implement", "from": "hermes", "to": "claude",
        "intent": "add export button", "objective": "button downloads markdown",
        "scope_files": ["src"], "forbidden_paths": ["data"],
        "acceptance_criteria": ["tests pass"],
        "output_format": "summary + files + tests",
        "budget": {"max_harness_turns": 25, "deadline_min": 15},
    }
    env.update(over)
    return env


def make(tmp_path, scripts=None, config=None, clock=None, decider=None):
    room_dir = tmp_path / "room"
    room_dir.mkdir(exist_ok=True)
    (room_dir / "src").mkdir(exist_ok=True)
    tracker = Tracker()
    scripts = scripts or {}
    adapters = {a: ScriptedAdapter(a, scripts.get(a), tracker)
                for a in ("hermes", "claude", "codex")}
    cfg = config or DispatcherConfig(interrupt_grace_s=0.2)
    disp = RoomDispatcher("room1", room_dir, adapters, config=cfg,
                          clock=clock or FakeClock(), approval_decider=decider)
    return disp, adapters, tracker


def run(coro):
    return asyncio.run(coro)


def cards(disp, card=None):
    return [m for m in disp.timeline()
            if m.kind == "card" and (card is None or m.meta.get("card") == card)]


# ---------------------------------------------------------------- routing

def test_parse_mentions_grammar():
    assert parse_mentions("hello") == ([], [])
    assert parse_mentions("@Claude fix it") == (["claude"], [])
    assert parse_mentions("@codex and @claude and @codex") == (["codex", "claude"], [])
    assert parse_mentions("@all standup") == (["hermes", "claude", "codex"], [])
    assert parse_mentions("@bob hi") == ([], ["bob"])
    assert parse_mentions("mail x@claude.example") == ([], [])  # email, not a mention
    assert parse_mentions("@claudex hi") == ([], ["claudex"])  # word boundary
    assert parse_mentions("(@codex) check") == (["codex"], [])


@pytest.mark.parametrize("text,expected", [
    ("add a button", ["hermes"]),
    ("@claude add a button", ["claude"]),
    ("@CODEX review this", ["codex"]),
    ("@hermes plan it", ["hermes"]),
    ("@codex check, @claude fix", ["codex", "claude"]),
    ("@all status?", ["hermes", "claude", "codex"]),
    ("@nobody hi", ["hermes"]),
])
def test_routing_matrix(tmp_path, text, expected):
    disp, adapters, tracker = make(tmp_path)
    result = run(disp.human_message(text))
    assert result.agents == expected
    assert tracker.order == expected
    assert tracker.max_active == 1  # sequential floor
    if "@nobody" in text:
        assert result.unknown_mentions == ["nobody"]
        assert result.warnings
        assert any("Unknown mention" in m.body for m in disp.timeline())


def test_all_counts_three_steps(tmp_path):
    disp, _, _ = make(tmp_path)
    run(disp.human_message("@all status?"))
    counters = disp.counters()
    assert counters["steps"] == 3
    assert counters["activations"] == {"hermes": 1, "claude": 1, "codex": 1}


def test_reply_to_agent_is_implicit_mention(tmp_path):
    disp, _, tracker = make(tmp_path)
    run(disp.human_message("and the other file?", reply_to_agent="codex"))
    assert tracker.order == ["codex"]


def test_agent_prose_mentions_never_wake(tmp_path):
    scripts = {"claude": [[
        AgentEvent.text_event("@codex @hermes @all please take over"),
        AgentEvent.result("DONE", "done, @codex should look"),
    ]]}
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("@claude do it"))
    assert tracker.order == ["claude"]


def test_hermes_prose_json_is_not_a_delegation(tmp_path):
    scripts = {"hermes": [[
        AgentEvent.text_event('Plan:\n```json\n{"to":"claude","type":"implement"}\n```'),
        AgentEvent.result("DONE", "plan posted"),
    ]]}
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("build it"))
    assert tracker.order == ["hermes"]
    assert disp.board() == []


def test_worker_completion_wakes_hermes_and_review_pass(tmp_path):
    env = envelope(review={"reviewer": "codex", "max_cycles": 3})
    scripts = {
        "hermes": [[AgentEvent.delegation(env),
                    AgentEvent.result("DONE", "delegated")],
                   [AgentEvent.result("DONE", "all verified, reporting")]],
        "claude": [[AgentEvent.result("DONE", "implemented", files_changed=["src/a.py"],
                                      tests="12 passed")]],
        "codex": [[AgentEvent.result("DONE", "looks good", verdict="pass", findings=[])]],
    }
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("add export button"))
    assert tracker.order == ["hermes", "claude", "codex", "hermes"]
    task = disp.board()[0]
    assert task.state == "approved" and task.verdict == "pass"
    # hermes act + delegation + claude + codex + return-to-lead
    assert disp.counters()["steps"] == 5
    assert disp.counters()["state"] == "completed"


def test_review_loop_fail_redelegates_claude_max_3_cycles(tmp_path):
    env = envelope(review={"reviewer": "codex", "max_cycles": 3})
    scripts = {
        "hermes": [[AgentEvent.delegation(env), AgentEvent.result("DONE", "delegated")],
                   [AgentEvent.result("DONE", "escalating to Dominic")]],
        "claude": [[AgentEvent.result("DONE", f"attempt {i}")] for i in range(3)],
        "codex": [[AgentEvent.result(
            "DONE", f"bugs found cycle {i}", verdict="fail",
            findings=[{"severity": "high", "where": "src/a.py:1"}])]
            for i in range(3)],
    }
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("add export button"))
    assert tracker.order == ["hermes", "claude", "codex", "claude", "codex",
                             "claude", "codex", "hermes"]
    task = disp.board()[0]
    assert task.cycle == 3 and task.state == "blocked"
    assert "review cycles exhausted" in task.blocker
    assert cards(disp, "review_exhausted")


def test_direct_review_task_fail_also_loops(tmp_path):
    env = envelope(type="review", to="codex")
    scripts = {
        "hermes": [[AgentEvent.delegation(env), AgentEvent.result("DONE", "delegated")],
                   [AgentEvent.result("DONE", "reported")]],
        "codex": [[AgentEvent.result("DONE", "fail", verdict="fail", findings=["x"])],
                  [AgentEvent.result("DONE", "pass now", verdict="pass", findings=[])]],
        "claude": [[AgentEvent.result("DONE", "fixed")]],
    }
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("review the diff"))
    assert tracker.order == ["hermes", "codex", "claude", "codex", "hermes"]
    assert disp.board()[0].state == "approved"


def test_worker_blocked_and_needs_human(tmp_path):
    scripts = {
        "hermes": [[AgentEvent.delegation(envelope()),
                    AgentEvent.result("DONE", "delegated")],
                   [AgentEvent.result("DONE", "replanning")]],
        "claude": [[AgentEvent.result("BLOCKED", "missing API key scope")]],
    }
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("build"))
    assert tracker.order == ["hermes", "claude", "hermes"]
    assert disp.board()[0].state == "blocked"

    scripts2 = {"claude": [[AgentEvent.result("NEEDS_HUMAN", "which database?")]]}
    disp2, _, _ = make(tmp_path, scripts2)
    run(disp2.human_message("@claude pick a db"))
    assert disp2.counters()["state"] == "paused"
    assert disp2.counters()["pause_reason"] == "needs_human"
    assert cards(disp2, "paused")[0].meta["options"] == [
        "resume_raised_budget", "redirect", "stop"]


# ---------------------------------------------------------------- counters / caps

def looping_scripts():
    counter = {"n": 0}

    def hermes_script(ctx):
        counter["n"] += 1
        n = counter["n"]
        return [AgentEvent.delegation(envelope(task_id=f"t_loop{n}")),
                AgentEvent.result("DONE", f"delegated round {n}")]

    return {"hermes": [hermes_script] * 50}


def test_deliberately_looping_task_stops_at_soft_cap_then_resume_raised(tmp_path):
    disp, _, tracker = make(tmp_path, looping_scripts())
    run(disp.human_message("loop forever"))
    counters = disp.counters()
    assert counters["steps"] == 12
    assert counters["state"] == "paused"
    assert counters["pause_reason"] == "soft_cap"
    assert counters["soft_limit"] == 12 and counters["hard_limit"] == 20
    cap_card = cards(disp, "cap_hit")[0]
    assert cap_card.meta["options"] == ["resume_raised_budget", "redirect", "stop"]
    assert len(disp.queued) == 1  # pending return-to-lead retained for resume

    old_chain = counters["chain_id"]
    new_chain = run(disp.resume(raised_soft=4, raised_hard=6))
    assert new_chain.parent_chain_id == old_chain
    assert disp.counters(new_chain.id)["steps"] == 4
    assert disp.counters(new_chain.id)["pause_reason"] == "soft_cap"
    assert tracker.max_active == 1


def test_hard_cap_is_absolute(tmp_path):
    cfg = DispatcherConfig(interrupt_grace_s=0.2, soft_steps=20, hard_steps=20)
    disp, _, _ = make(tmp_path, looping_scripts(), config=cfg)
    run(disp.human_message("loop forever"))
    counters = disp.counters()
    assert counters["steps"] == 20
    assert counters["pause_reason"] == "hard_cap"
    # Redirect: fresh human message cancels pending and opens a new chain.
    run(disp.human_message("@codex just answer this"))
    assert disp.counters()["steps"] == 1
    assert disp.counters()["state"] == "completed"


def test_task_budget_clamped_never_overrides_ceiling(tmp_path):
    env = envelope(budget={"max_harness_turns": 9999, "deadline_min": 9999},
                   review={"reviewer": "codex", "max_cycles": 99})
    disp, _, _ = make(tmp_path)
    errors, cleaned, clamps = disp.validate_envelope(env)
    assert errors == []
    assert cleaned["budget"]["max_harness_turns"] == 50
    assert cleaned["budget"]["deadline_min"] == 15
    assert cleaned["review"]["max_cycles"] == 3
    assert len(clamps) == 3
    assert disp.config.hard_steps == 20  # ceiling untouched


def test_fan_out_max_two_delegations_per_hermes_activation(tmp_path):
    envs = [envelope(task_id=f"t_{i}") for i in range(3)]
    hermes_script = [AgentEvent.delegation(e) for e in envs] + [
        AgentEvent.result("DONE", "delegated thrice")]
    scripts = {"hermes": [hermes_script]}
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("fan out"))
    assert len(disp.board()) == 2
    rejected = cards(disp, "delegation_rejected")
    assert rejected and "fan-out" in rejected[0].body
    assert tracker.order.count("claude") == 2


def test_harness_turn_cap_ends_activation_not_chain(tmp_path):
    env = envelope(budget={"max_harness_turns": 2})
    tools = [AgentEvent.tool_event("read", {"path": f"src/{i}.py"}) for i in range(17)]  # cap floor is 15
    scripts = {
        "hermes": [[AgentEvent.delegation(env), AgentEvent.result("DONE", "delegated")],
                   [AgentEvent.result("DONE", "noted the cap")]],
        "claude": [tools + [AgentEvent.result("DONE", "never reached")]],
    }
    disp, adapters, tracker = make(tmp_path, scripts)
    run(disp.human_message("build"))
    assert tracker.order == ["hermes", "claude", "hermes"]
    assert disp.board()[0].state == "blocked"
    assert "harness-turn cap" in disp.board()[0].blocker
    assert adapters["claude"].interrupt_calls >= 1


def test_wall_clock_per_activation(tmp_path):
    cfg = DispatcherConfig(interrupt_grace_s=0.2)
    cfg.wall_clock_s = {"hermes": 5, "claude": 0.05, "codex": 5}

    async def slow(ctx):
        yield AgentEvent.text_event("working…")
        await asyncio.sleep(2)
        yield AgentEvent.result("DONE", "too late")

    disp, adapters, _ = make(tmp_path, {"claude": [slow]}, config=cfg)
    run(disp.human_message("@claude slow thing"))
    assert cards(disp, "cap_hit")
    assert "wall-clock" in cards(disp, "cap_hit")[0].body


def test_token_limits_warn_only(tmp_path):
    cfg = DispatcherConfig(interrupt_grace_s=0.2, token_warn_budget=100)
    scripts = {"claude": [[AgentEvent.usage_event(60, 35),
                           AgentEvent.result("DONE", "done")]]}
    disp, _, _ = make(tmp_path, scripts, config=cfg)
    run(disp.human_message("@claude work"))
    assert disp.counters()["state"] == "completed"
    assert any("warn-only" in m.body for m in disp.timeline())


# ---------------------------------------------------------------- interruption

def test_human_interrupt_mid_run_no_second_writer(tmp_path):
    started = asyncio.Event()

    async def long_claude(ctx):
        yield AgentEvent.text_event("halfway through editing")
        started.set()
        while not ctx.interrupted:
            await asyncio.sleep(0.005)
        yield AgentEvent.result("DONE", "should be marked interrupted")

    scripts = {
        "hermes": [[AgentEvent.delegation(envelope()),
                    AgentEvent.result("DONE", "delegated")]],
        "claude": [long_claude],
        "codex": [[AgentEvent.result("DONE", "auth logic checked", verdict="pass")]],
    }
    disp, adapters, tracker = make(tmp_path, scripts)

    async def scenario():
        first = asyncio.ensure_future(disp.human_message("build the thing"))
        await asyncio.wait_for(started.wait(), 2)
        assert disp.active_agent == "claude"
        second = asyncio.ensure_future(
            disp.human_message("@codex check the authentication logic"))
        await asyncio.wait_for(asyncio.gather(first, second), 5)

    run(scenario())
    assert tracker.order == ["hermes", "claude", "codex"]
    assert tracker.max_active == 1
    assert adapters["claude"].interrupt_calls >= 1
    task = disp.board()[0]
    assert task.state == "blocked" and task.blocker == "human_interrupt"
    interrupted = cards(disp, "interrupted")
    assert interrupted and "halfway" in interrupted[0].meta["partial"]
    # Interrupted task is NOT auto-resumed after the side-check.
    assert tracker.order.count("claude") == 1


def test_interrupt_grace_then_kill_stubborn_agent(tmp_path):
    started = asyncio.Event()

    async def stubborn(ctx):
        yield AgentEvent.text_event("ignoring interrupts")
        started.set()
        await asyncio.sleep(30)
        yield AgentEvent.result("DONE", "never")

    cfg = DispatcherConfig(interrupt_grace_s=0.05)
    disp, adapters, tracker = make(
        tmp_path, {"claude": [stubborn]}, config=cfg)

    async def scenario():
        first = asyncio.ensure_future(disp.human_message("@claude long job"))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(
            disp.human_message("@codex quick check"), 5)
        first.cancel()

    run(scenario())
    assert adapters["claude"].stop_calls >= 1  # kill via adapter after grace
    assert tracker.order == ["claude", "codex"]
    assert tracker.max_active == 1


# ---------------------------------------------------------------- Hermes death / malformed

def test_hermes_death_board_intact_workers_dont_talk_then_recovery(tmp_path):
    async def delegate_then_die(ctx):
        yield AgentEvent.delegation(envelope())
        raise AgentDiedError("transport closed")

    scripts = {"hermes": [delegate_then_die]}
    disp, adapters, tracker = make(tmp_path, scripts)
    run(disp.human_message("build it"))
    assert tracker.order == ["hermes"]  # queued delegation held, not dispatched
    assert disp.counters()["pause_reason"] == "hermes_failed"
    assert disp.board()[0].state == "assigned"  # board intact
    assert cards(disp, "paused")

    # Dominic can still talk to workers directly while Hermes is dead.
    run(disp.human_message("@claude status?"))
    assert tracker.order == ["hermes", "claude"]
    assert disp.board()[0].state == "assigned"  # still held

    # Recovery: fresh Hermes adapter, coordination resumes from the board.
    fresh = ScriptedAdapter("hermes", [[AgentEvent.result("DONE", "recovered, reporting")]],
                            tracker)
    run(disp.recover_agent("hermes", fresh))
    assert tracker.order == ["hermes", "claude", "claude", "hermes"]
    assert disp.board()[0].state == "approved"


def test_malformed_delegation_rejected_pre_dispatch(tmp_path):
    bad = envelope(objective="", to="codex")  # implement->codex + empty objective
    scripts = {"hermes": [[AgentEvent.delegation(bad),
                           AgentEvent.result("DONE", "tried")]]}
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("build"))
    assert tracker.order == ["hermes"]  # nothing reached a worker
    assert disp.board() == []
    rejected = cards(disp, "delegation_rejected")
    assert rejected and "role contract" in rejected[0].body


@pytest.mark.parametrize("mutate", [
    lambda e: e.update(to="hermes"),
    lambda e: e.update(type="deploy"),
    lambda e: e.update(scope_files=["../outside"]),
    lambda e: e.update(scope_files=["/etc"]),
    lambda e: e.update(acceptance_criteria=[]),
    lambda e: e.update(budget={"max_harness_turns": -1}),
    lambda e: e.update(depth=3),
    lambda e: e.pop("intent"),
])
def test_validate_envelope_rejects(tmp_path, mutate):
    disp, _, _ = make(tmp_path)
    env = envelope()
    mutate(env)
    errors, _, _ = disp.validate_envelope(env)
    assert errors


def test_repeated_malformed_delegations_escalate(tmp_path):
    async def bad_thrice(ctx):
        for _ in range(3):
            await ctx.delegate(envelope(objective=""))
        yield AgentEvent.result("DONE", "gave up")

    disp, _, tracker = make(tmp_path, {"hermes": [bad_thrice]})
    run(disp.human_message("build"))
    assert tracker.order == ["hermes"]
    assert disp.counters()["pause_reason"] == "malformed_delegation"


def test_delegation_unavailable_fails_safe_no_prose_fallback(tmp_path):
    scripts = {"hermes": [[AgentEvent.result(
        "HANDOFF", "plan: claude should implement it",
        delegation_unavailable=True)]]}
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("build"))
    assert tracker.order == ["hermes"]
    assert cards(disp, "delegation_unavailable")
    assert disp.board() == []


def test_duplicate_delegation_idempotent(tmp_path):
    disp, _, tracker = make(tmp_path)

    async def scenario():
        first = await disp.delegate(envelope())
        second = await disp.delegate(envelope())
        await disp.wait_idle()
        return first, second

    first, second = run(scenario())
    assert first["ok"] and not second["ok"]
    assert tracker.order.count("claude") == 1
    assert len(disp.board()) == 1


# ---------------------------------------------------------------- safeguards

def test_repeat_tool_call_loop_pauses(tmp_path):
    tool = AgentEvent.tool_event("read", {"path": "src/a.py"})
    scripts = {"claude": [[tool, tool, tool, AgentEvent.result("DONE", "x")]]}
    disp, _, _ = make(tmp_path, scripts)
    run(disp.human_message("@claude read it"))
    assert disp.counters()["pause_reason"] == "repeat_loop"


def test_repeat_output_pauses_instead_of_looping(tmp_path):
    scripts = {
        "hermes": [[AgentEvent.delegation(envelope()),
                    AgentEvent.result("DONE", "same words")],
                   [AgentEvent.result("DONE", "same words")]],
    }
    disp, _, _ = make(tmp_path, scripts)
    run(disp.human_message("build"))
    assert disp.counters()["pause_reason"] == "repeat_loop"


def test_no_progress_unchanged_diff_escalates(tmp_path):
    env = envelope(review={"reviewer": "codex", "max_cycles": 3})
    scripts = {
        "hermes": [[AgentEvent.delegation(env), AgentEvent.result("DONE", "delegated")]],
        "claude": [[AgentEvent.result("DONE", "v1", diff_hash="abc")],
                   [AgentEvent.result("DONE", "v2", diff_hash="abc")]],
        "codex": [[AgentEvent.result("DONE", "fail", verdict="fail", findings=["x"])]],
    }
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("build"))
    assert tracker.order == ["hermes", "claude", "codex", "claude"]
    assert disp.counters()["pause_reason"] == "no_progress"


def test_kill_switch_hard_mid_run_and_freeze(tmp_path):
    started = asyncio.Event()

    async def long_claude(ctx):
        yield AgentEvent.text_event("working")
        started.set()
        await asyncio.sleep(30)
        yield AgentEvent.result("DONE", "never")

    cfg = DispatcherConfig(interrupt_grace_s=0.05)
    disp, adapters, tracker = make(tmp_path, {"claude": [long_claude]}, config=cfg)

    async def scenario():
        task = asyncio.ensure_future(disp.human_message("@claude long"))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(disp.kill_switch("hard", "room"), 5)
        task.cancel()
        # Frozen/hard room: new activations are held, fail-closed.
        await disp.human_message("@codex hi")
        assert tracker.order == ["claude"]
        await disp.clear_kill_switch("room")
        await disp.kick()
        assert tracker.order == ["claude", "codex"]

    run(scenario())
    assert adapters["claude"].stop_calls >= 1
    assert cards(disp, "kill_switch")


def test_kill_switch_soft_and_scoped_freeze(tmp_path):
    disp, _, tracker = make(tmp_path)

    async def scenario():
        await disp.kill_switch("freeze", "agent", "claude")
        await disp.human_message("@claude hi")
        assert tracker.order == []  # held
        await disp.human_message("@codex hi")
        assert tracker.order == ["codex"]  # other agents unaffected
        await disp.clear_kill_switch("agent", "claude")
        await disp.kick()
        assert tracker.order == ["codex", "claude"]

    run(scenario())


def test_circuit_breaker_opens_cooldown_probe(tmp_path):
    clock = FakeClock()
    failing = [RuntimeError("provider down")] * 5
    disp, _, tracker = make(tmp_path, {"claude": failing}, clock=clock)

    async def scenario():
        for _ in range(5):
            await disp.human_message("@claude try")
        assert disp.breaker.state("claude") == "open"
        assert cards(disp, "circuit_open")
        await disp.human_message("@claude try again")
        assert tracker.order.count("claude") == 5  # held while open
        clock.advance(31)  # cooldown over: one probe allowed
        await disp.kick()
        assert tracker.order.count("claude") == 6
        assert disp.breaker.state("claude") == "closed"  # probe succeeded

    run(scenario())


# ---------------------------------------------------------------- hard-deny / approvals

def test_codex_write_attempt_hard_denied_never_carded(tmp_path):
    env = envelope(type="review", to="codex")
    scripts = {
        "hermes": [[AgentEvent.delegation(env), AgentEvent.result("DONE", "delegated")],
                   [AgentEvent.result("DONE", "noted violation")]],
        "codex": [[AgentEvent.tool_event("write", {"path": "src/a.py"}),
                   AgentEvent.result("DONE", "patched it", verdict="pass")]],
    }
    disp, _, tracker = make(tmp_path, scripts)
    run(disp.human_message("review"))
    assert tracker.order == ["hermes", "codex", "hermes"]
    assert disp.board()[0].state == "failed"
    hard = [a for a in disp.approvals() if a.decision == "hard_deny"]
    assert hard and "read-only" in hard[0].reason
    assert not [m for m in disp.timeline() if m.kind == "approval"]  # never carded


@pytest.mark.parametrize("tool,args", [
    ("write", {"path": "/tmp/outside-room.py"}),
    ("write", {"path": "../escape.py"}),
    ("read", {"path": ".env"}),
    ("read", {"path": "src/.ssh/id_ed25519"}),
    ("bash", {"command": "git push --force origin main"}),
    ("bash", {"command": "cat ~/.aws/credentials"}),
    ("write", {"path": "data/secret.txt"}),  # task-forbidden path
])
def test_hard_deny_rules(tmp_path, tool, args):
    disp, _, _ = make(tmp_path)
    room = str(tmp_path / "room")
    decision = evaluate_action(agent="claude", tool=tool, args=args, cwd=room,
                               room_cwd=room, scope_files=["src"],
                               forbidden_paths=["data"])
    assert decision.hard_denied, decision


def test_hard_deny_outranks_remembered_and_full_access(tmp_path):
    # Even with a remembered approval in place, a hard deny still refuses.
    clock = FakeClock()
    decisions = []

    def decider(rec):
        decisions.append(rec)
        return "dont_ask_again"

    scripts = {"claude": [
        [AgentEvent.tool_event("bash", {"command": "git push origin main"}),
         AgentEvent.result("DONE", "pushed 1")],
        [AgentEvent.tool_event("bash", {"command": "git push --force origin main"}),
         AgentEvent.result("DONE", "force pushed")],
    ]}
    disp, _, _ = make(tmp_path, scripts, clock=clock, decider=decider)
    run(disp.human_message("@claude push"))
    run(disp.human_message("@claude force push"))
    assert len(decisions) == 1  # second never carded
    assert [a.decision for a in disp.approvals()][-1] == "hard_deny"


def test_approval_card_and_dont_ask_again_scope(tmp_path):
    clock = FakeClock()
    asked = []

    def decider(rec):
        asked.append(rec.args.get("command"))
        return {"decision": "dont_ask_again"}

    def push(cmd):
        return [AgentEvent.tool_event("bash", {"command": cmd}),
                AgentEvent.result("DONE", f"ran {cmd}")]
    scripts = {"claude": [push("git push origin main"), push("git push origin main"),
                          push("git push origin dev"),
                          push("git push origin main; echo pwned")]}
    disp, _, _ = make(tmp_path, scripts, clock=clock, decider=decider)
    for _ in range(4):
        run(disp.human_message("@claude push it"))
    # 1st carded+remembered, 2nd remembered (no card), 3rd variant carded,
    # 4th metachar variant carded (remembered never matches shell meta).
    assert asked == ["git push origin main", "git push origin dev",
                     "git push origin main; echo pwned"]
    remembered = disp.list_remembered()
    assert remembered and "claude" in remembered[0].describe()
    # Revocable, and expiry is capped at 24h.
    assert remembered[0].expires_at - clock.t <= 24 * 3600
    assert disp.revoke_remembered(remembered[0].id)
    assert remembered[0] not in disp.list_remembered()


def test_remembered_approval_matching_is_conservative(tmp_path):
    clock = FakeClock()
    room = str(tmp_path / "room")
    rec = make_remembered(agent="claude", tool="bash",
                          args={"command": "npm test src/a.test.ts"},
                          cwd=room, room_id="room1", now=clock.t,
                          variable_slots=[2])
    ok = dict(agent="claude", tool="bash", cwd=room, room_id="room1", now=clock.t)
    assert rec.matches(args={"command": "npm test src/b.test.ts"}, **ok)
    assert not rec.matches(args={"command": "npm test --watch"}, **ok)  # flag in slot
    assert not rec.matches(args={"command": "npm test a; rm x"}, **ok)  # metachars
    assert not rec.matches(args={"command": "npm run test"}, **ok)
    assert not rec.matches(args={"command": "npm test src/b.test.ts"},
                           **{**ok, "agent": "codex"})
    assert not rec.matches(args={"command": "npm test src/b.test.ts"},
                           **{**ok, "cwd": str(tmp_path)})
    assert not rec.matches(args={"command": "npm test src/b.test.ts"},
                           **{**ok, "now": clock.t + 25 * 3600})


def test_approval_without_decider_denies(tmp_path):
    scripts = {"claude": [[
        AgentEvent.approval("bash", {"command": "git push origin main"}),
        AgentEvent.result("DONE", "tried")]]}
    disp, _, _ = make(tmp_path, scripts)  # no decider: timeout = deny
    run(disp.human_message("@claude push"))
    assert disp.approvals()[0].decision == "deny_timeout"
    assert [m for m in disp.timeline() if m.kind == "approval"]


def test_write_outside_task_scope_cards_not_hard_deny(tmp_path):
    room = str(tmp_path / "room")
    decision = evaluate_action(agent="claude", tool="write",
                               args={"path": "docs/readme.md"}, cwd=room,
                               room_cwd=room, scope_files=["src"])
    assert decision.verdict == "needs_approval"


# ---------------------------------------------------------------- store / misc

def test_store_protocol_and_inmemory_seq():
    store = InMemoryRoomStore()
    assert adapt_store(store) is store
    with pytest.raises(TypeError, match="missing protocol methods"):
        adapt_store(object())


def test_sync_adapter_supported(tmp_path):
    class SyncAdapter:
        def activate(self, room, agent, envelope, ctx):
            yield AgentEvent.text_event("sync hello")
            yield AgentEvent.result("DONE", "sync done")

        def interrupt(self, agent):
            pass

        def stop(self, agent=None):
            pass

    disp, adapters, _ = make(tmp_path)
    disp.adapters["claude"] = SyncAdapter()
    run(disp.human_message("@claude hi"))
    assert any(m.body == "sync done" for m in disp.timeline())
    seqs = [m.seq for m in disp.timeline()]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


def test_no_result_status_is_failure_not_prose_inference(tmp_path):
    scripts = {"claude": [[AgentEvent.text_event("all done, trust me")]]}
    disp, _, _ = make(tmp_path, scripts)
    run(disp.human_message("@claude work"))
    assert cards(disp, "agent_failed")
    assert "machine-readable" in cards(disp, "agent_failed")[0].body


def test_default_config_matches_locked_spec():
    cfg = DispatcherConfig()
    assert (cfg.soft_steps, cfg.hard_steps) == (12, 20)
    assert cfg.max_review_cycles == 3
    assert cfg.max_delegations_per_activation == 2
    assert cfg.wall_clock_s == {"hermes": 120.0, "claude": 900.0, "codex": 300.0}
    assert cfg.wall_clock_warn_s["claude"] == 300.0
    assert cfg.interrupt_grace_s == 10.0


def test_kill_switch_soft_active_finishes_no_followups(tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_claude(ctx):
        yield AgentEvent.text_event("working")
        started.set()
        await release.wait()
        yield AgentEvent.result("DONE", "finished anyway")

    scripts = {
        "hermes": [[AgentEvent.delegation(envelope()),
                    AgentEvent.result("DONE", "delegated")]],
        "claude": [slow_claude],
    }
    disp, _, tracker = make(tmp_path, scripts)

    async def scenario():
        task = asyncio.ensure_future(disp.human_message("build"))
        await asyncio.wait_for(started.wait(), 2)
        await disp.kill_switch("soft", "room")
        release.set()
        await asyncio.wait_for(task, 5)

    run(scenario())
    # Claude finished, but return-to-lead wake was suppressed.
    assert tracker.order == ["hermes", "claude"]
    assert disp.board()[0].state == "approved"


def test_stop_cancels_queued_and_active(tmp_path):
    started = asyncio.Event()

    async def long_claude(ctx):
        yield AgentEvent.text_event("working")
        started.set()
        while not ctx.interrupted:
            await asyncio.sleep(0.005)
        yield AgentEvent.result("DONE", "stopped")

    disp, _, tracker = make(tmp_path, {"claude": [long_claude]})

    async def scenario():
        task = asyncio.ensure_future(disp.human_message("@claude long"))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(disp.stop(), 5)
        await asyncio.wait_for(task, 5)

    run(scenario())
    assert tracker.order == ["claude"]
    assert disp.counters()["state"] == "stopped"
    assert cards(disp, "stopped")


def test_ctx_request_approval_decision_honoured(tmp_path):
    async def careful_claude(ctx):
        decision = await ctx.request_approval(
            "bash", {"command": "git push origin main"})
        yield AgentEvent.text_event(f"decision={decision['decision']}")
        yield AgentEvent.result("DONE", "respected decision")

    disp, _, _ = make(tmp_path, {"claude": [careful_claude]},
                      decider=lambda rec: "allow_once")
    run(disp.human_message("@claude push"))
    assert any("decision=allow_once" in m.body for m in disp.timeline())


def test_circuit_breaker_probe_failure_reopens(tmp_path):
    from dashboard.api.services.room.safeguards import CircuitBreaker
    clock = FakeClock()
    breaker = CircuitBreaker(clock=clock)
    for _ in range(5):
        breaker.record_failure("claude")
    assert breaker.state("claude") == "open"
    assert not breaker.allow("claude")
    clock.advance(31)
    assert breaker.state("claude") == "half_open"
    assert breaker.allow("claude")       # the one probe
    assert not breaker.allow("claude")   # no second probe
    breaker.record_failure("claude")     # probe failed
    assert breaker.state("claude") == "open"
