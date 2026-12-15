"""Room dispatcher — deterministic routing/counters/safeguards (spec §2.3–§2.7,
§2.9, §5 step 2). Atlas infrastructure, independent of Hermes (§2.3.1):
Hermes is a privileged client of this dispatcher, never its operator. All
routing, budgets, task state, approvals, kill switch and persistence live
here; agents never address each other except through dispatches issued here.

One ``RoomDispatcher`` per room (sequential floor is per room); several
dispatchers may share one store / kill switch / circuit breaker.

Counting model (§2.5.1), exactly as implemented and ledgered:
  * a *coordination step* is (a) one agent activation dispatched, or
    (b) one Hermes delegation issued (validated + queued). Dispatcher-internal
    review/fix re-queues and return-to-lead wakes count as their activation.
    ``@all`` = 3 activations = 3 steps. Activations are a subset of steps.
  * *harness turns* are tool events inside one activation, capped per task.
  * 12 soft (pause + ask) / 20 hard (stop) steps per chain (human prompt).
    A task budget is clamped at validation and can never raise the ceiling.
    Resume after a cap is an explicit human action with a raised budget,
    recorded as a new chain linked to the old.

Persistence: partition A's ``store.py`` had not landed when this was built,
so the dispatcher talks to the small ``RoomStore`` protocol below and ships
``InMemoryRoomStore`` for tests. The real store plugs in by implementing
the protocol (see ``adapt_store``); no dispatcher code changes needed.
"""
from __future__ import annotations

import asyncio
import inspect
import re
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from . import live as _live
from .safeguards import (
    AGENTS,
    CircuitBreaker,
    KillSwitch,
    RememberedApproval,
    RepeatDetector,
    evaluate_action,
    make_remembered,
    tool_call_hash,
)

RESULT_STATUSES = ("DONE", "BLOCKED", "NEEDS_HUMAN", "HANDOFF")
TASK_TYPES = ("implement", "review", "investigate", "fix")
# Role contract for delegation types (§2.1): implement/fix -> Claude only,
# review -> Codex only, investigate -> either worker.
_TYPE_ASSIGNEE = {
    "implement": ("claude",),
    "fix": ("claude",),
    "review": ("codex",),
    "investigate": ("claude", "codex"),
}

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@.])@([A-Za-z]+)(?![A-Za-z0-9_])")


class AgentDiedError(RuntimeError):
    """Adapter transport died / process exited mid-activation."""


class DelegationUnavailableError(RuntimeError):
    """Hermes cannot issue the delegation tool call (§2.6 fail-safe)."""


def _tool_detail(tool: str, args: dict) -> str:
    """One-line human detail for a tool call (never file content)."""
    if not isinstance(args, dict):
        return ""
    for key in ("file_path", "path", "notebook_path", "command",
                "pattern", "query", "url", "description"):
        v = args.get(key)
        if isinstance(v, str) and v:
            return v.splitlines()[0][:160]
    return ""


# ---------------------------------------------------------------------------
# Adapter interface (fake/scripted agents in tests; harness adapters later)
# ---------------------------------------------------------------------------

@dataclass
class AgentEvent:
    kind: str  # text|thinking|tool|approval_request|delegation|result|usage
    text: str = ""
    tool: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    status: str = ""  # result: DONE|BLOCKED|NEEDS_HUMAN|HANDOFF
    payload: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    request_id: str = ""

    @classmethod
    def text_event(cls, text: str) -> AgentEvent:
        return cls(kind="text", text=text)

    @classmethod
    def thinking_event(cls, text: str) -> AgentEvent:
        return cls(kind="thinking", text=text)

    @classmethod
    def tool_event(cls, tool: str, args: dict | None = None) -> AgentEvent:
        return cls(kind="tool", tool=tool, args=dict(args or {}))

    @classmethod
    def approval(cls, tool: str, args: dict | None = None,
                 request_id: str = "") -> AgentEvent:
        return cls(kind="approval_request", tool=tool, args=dict(args or {}),
                   request_id=request_id or ("apr_" + uuid.uuid4().hex[:10]))

    @classmethod
    def delegation(cls, envelope: dict) -> AgentEvent:
        return cls(kind="delegation", payload=dict(envelope))

    @classmethod
    def result(cls, status: str, summary: str = "", **payload: Any) -> AgentEvent:
        return cls(kind="result", status=status, text=summary, payload=payload)

    @classmethod
    def usage_event(cls, tokens_in: int = 0, tokens_out: int = 0) -> AgentEvent:
        return cls(kind="usage", usage={"tokens_in": tokens_in, "tokens_out": tokens_out})


@dataclass
class Room:
    id: str
    cwd: str
    title: str = ""


@dataclass
class ActivationContext:
    """Handed to the adapter for one activation. ``delegate`` and
    ``request_approval`` are the dispatcher's validated tool surface: a
    Hermes adapter calls ``await ctx.delegate(envelope)`` (or yields a
    delegation event, same path); any adapter must honour the decision
    returned by ``request_approval`` before running the tool."""
    room: Room
    agent: str
    chain_id: str
    task_id: str | None
    cycle: int
    attempt: int
    idempotency_key: str
    cwd: str
    harness_turn_cap: int
    deadline_s: float
    envelope: dict | None = None
    prompt: str = ""
    interrupted: bool = False
    interrupt_reason: str = ""
    delegation_results: list[dict] = field(default_factory=list)
    approval_decisions: dict[str, dict] = field(default_factory=dict)
    delegate: Callable | None = None        # async (envelope) -> dict
    request_approval: Callable | None = None  # async (tool, args) -> dict


class AgentAdapter(Protocol):
    """activate() may be an async generator, a coroutine returning an
    (async) iterable, or a plain sync iterable of AgentEvent. Async is
    required for a killable activation; sync iterables are only checked
    between events. interrupt()/stop() may be sync or async."""

    def activate(self, room: Room, agent: str, envelope: dict | None,
                 ctx: ActivationContext) -> Any: ...

    def interrupt(self, agent: str) -> Any: ...

    def stop(self, agent: str | None = None) -> Any: ...


# ---------------------------------------------------------------------------
# Records + store protocol
# ---------------------------------------------------------------------------

@dataclass
class MessageRecord:
    room_id: str
    author: str  # dominic|hermes|claude|codex|system
    kind: str    # text|delegation|plan|tool|approval|result|status|system_note|card
    body: str = ""
    task_id: str | None = None
    chain_id: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    ts: float = 0.0
    id: str = field(default_factory=lambda: "msg_" + uuid.uuid4().hex[:12])


@dataclass
class TaskRecord:
    id: str
    room_id: str
    type: str
    to: str
    intent: str
    objective: str
    state: str = "assigned"  # assigned|in_progress|blocked|done|verifying|approved|failed|cancelled|timed_out
    scope_files: list[str] = field(default_factory=list)
    forbidden_paths: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    output_format: str = ""
    context_refs: list[str] = field(default_factory=list)
    budget: dict[str, Any] = field(default_factory=dict)
    review: dict | None = None
    cycle: int = 1
    attempt: int = 1
    chain_id: str | None = None
    idempotency_key: str = ""
    envelope: dict[str, Any] = field(default_factory=dict)
    clamp_notes: list[str] = field(default_factory=list)
    result_summary: str = ""
    blocker: str = ""
    verdict: str = ""
    findings: list[Any] = field(default_factory=list)
    state_version: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class LedgerEntry:
    room_id: str
    chain_id: str | None
    kind: str  # activation|delegation|result|system
    agent: str = ""
    task_id: str | None = None
    steps: int = 0
    harness_turns: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    wall_s: float = 0.0
    outcome: str = ""
    ts: float = 0.0


@dataclass
class ApprovalRecord:
    id: str
    room_id: str
    agent: str
    tool: str
    args: dict[str, Any]
    cwd: str
    reason: str = ""
    risk: str = "ask"
    decision: str = "pending"  # pending|allow_once|dont_ask_again|deny|deny_timeout|hard_deny|remembered
    task_id: str | None = None
    chain_id: str | None = None
    scope_description: str = ""
    ts: float = 0.0


@dataclass
class ChainRecord:
    id: str
    room_id: str
    soft_limit: int
    hard_limit: int
    steps: int = 0
    activations: dict[str, int] = field(default_factory=dict)
    harness_turns: int = 0
    tokens: int = 0
    state: str = "running"  # running|paused|completed|stopped|redirected
    pause_reason: str = ""
    parent_chain_id: str | None = None
    malformed_delegations: int = 0
    created_at: float = 0.0


class RoomStore(Protocol):
    """Minimal persistence the dispatcher needs. Partition A's real store
    implements this (plus its own richer API); the dispatcher never reaches
    past it."""

    def append_message(self, msg: MessageRecord) -> MessageRecord: ...
    def list_messages(self, room_id: str) -> list[MessageRecord]: ...
    def upsert_task(self, task: TaskRecord) -> TaskRecord: ...
    def get_task(self, task_id: str) -> TaskRecord | None: ...
    def list_tasks(self, room_id: str) -> list[TaskRecord]: ...
    def append_ledger(self, entry: LedgerEntry) -> LedgerEntry: ...
    def list_ledger(self, room_id: str) -> list[LedgerEntry]: ...
    def record_approval(self, rec: ApprovalRecord) -> ApprovalRecord: ...
    def list_approvals(self, room_id: str) -> list[ApprovalRecord]: ...
    def upsert_chain(self, chain: ChainRecord) -> ChainRecord: ...
    def claim_idempotency(self, key: str) -> bool: ...


_STORE_METHODS = (
    "append_message", "list_messages", "upsert_task", "get_task", "list_tasks",
    "append_ledger", "list_ledger", "record_approval", "list_approvals",
    "upsert_chain", "claim_idempotency",
)


def adapt_store(obj: Any) -> RoomStore:
    """Validate a candidate store against the protocol; fail loudly listing
    what is missing rather than half-working."""
    missing = [m for m in _STORE_METHODS if not callable(getattr(obj, m, None))]
    if missing:
        raise TypeError(f"room store is missing protocol methods: {missing}")
    return obj


class InMemoryRoomStore:
    """Test/dev store. Append-only timeline with dispatcher-assigned seq."""

    def __init__(self) -> None:
        self.messages: list[MessageRecord] = []
        self.tasks: dict[str, TaskRecord] = {}
        self.ledger: list[LedgerEntry] = []
        self.approvals: list[ApprovalRecord] = []
        self.chains: dict[str, ChainRecord] = {}
        self._seq: dict[str, int] = {}
        self._idempotency: set[str] = set()

    def append_message(self, msg: MessageRecord) -> MessageRecord:
        self._seq[msg.room_id] = self._seq.get(msg.room_id, 0) + 1
        msg.seq = self._seq[msg.room_id]
        self.messages.append(msg)
        return msg

    def list_messages(self, room_id: str) -> list[MessageRecord]:
        return [m for m in self.messages if m.room_id == room_id]

    def upsert_task(self, task: TaskRecord) -> TaskRecord:
        task.state_version += 1
        self.tasks[task.id] = task
        return task

    def get_task(self, task_id: str) -> TaskRecord | None:
        return self.tasks.get(task_id)

    def list_tasks(self, room_id: str) -> list[TaskRecord]:
        return [t for t in self.tasks.values() if t.room_id == room_id]

    def append_ledger(self, entry: LedgerEntry) -> LedgerEntry:
        self.ledger.append(entry)
        return entry

    def list_ledger(self, room_id: str) -> list[LedgerEntry]:
        return [e for e in self.ledger if e.room_id == room_id]

    def record_approval(self, rec: ApprovalRecord) -> ApprovalRecord:
        for i, existing in enumerate(self.approvals):
            if existing.id == rec.id:
                self.approvals[i] = rec
                return rec
        self.approvals.append(rec)
        return rec

    def list_approvals(self, room_id: str) -> list[ApprovalRecord]:
        return [a for a in self.approvals if a.room_id == room_id]

    def upsert_chain(self, chain: ChainRecord) -> ChainRecord:
        self.chains[chain.id] = chain
        return chain

    def claim_idempotency(self, key: str) -> bool:
        if key in self._idempotency:
            return False
        self._idempotency.add(key)
        return True


# ---------------------------------------------------------------------------
# Config / routing parse
# ---------------------------------------------------------------------------

@dataclass
class DispatcherConfig:
    soft_steps: int = 12
    hard_steps: int = 20
    max_review_cycles: int = 3
    max_delegations_per_activation: int = 2
    max_malformed_per_chain: int = 3
    interrupt_grace_s: float = 10.0
    # Wall-clock per activation (§2.7); Claude warn 5m / hard 15m.
    wall_clock_s: dict[str, float] = field(default_factory=lambda: {
        "hermes": 120.0, "claude": 900.0, "codex": 300.0})
    wall_clock_warn_s: dict[str, float] = field(default_factory=lambda: {
        "claude": 300.0})
    default_harness_turns: dict[str, int] = field(default_factory=lambda: {
        "hermes": 10, "claude": 25, "codex": 15})
    harness_turns_ceiling: int = 50
    token_warn_budget: int = 0  # 0 = no configured figure; warn-only anyway
    breaker: CircuitBreaker | None = None
    kill_switch: KillSwitch | None = None


@dataclass
class RoutingResult:
    agents: list[str]
    unknown_mentions: list[str]
    chain_id: str | None
    message: MessageRecord | None = None
    warnings: list[str] = field(default_factory=list)


def parse_mentions(text: str) -> tuple[list[str], list[str]]:
    """Human-only @mention grammar (§2.4): case-insensitive, word-boundary,
    mention order preserved, duplicates collapsed, ``@all`` expands to the
    roster. Returns (agents, unknown_names)."""
    agents: list[str] = []
    unknown: list[str] = []
    for match in _MENTION_RE.finditer(text or ""):
        name = match.group(1).lower()
        if name == "all":
            for agent in AGENTS:
                if agent not in agents:
                    agents.append(agent)
        elif name in AGENTS:
            if name not in agents:
                agents.append(name)
        elif name not in unknown:
            unknown.append(name)
    return agents, unknown


@dataclass
class ActivationRequest:
    agent: str
    kind: str  # human|delegation|return_to_lead|review|fix|resume
    chain_id: str
    prompt: str = ""
    envelope: dict | None = None
    task_id: str | None = None
    cycle: int = 1
    attempt: int = 1
    idempotency_key: str = ""
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class _ActiveRun:
    request: ActivationRequest
    ctx: ActivationContext
    task: asyncio.Task | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    interrupt_reason: str = ""
    kill_after_grace: bool = False


class RoomDispatcher:
    def __init__(
        self,
        room_id: str,
        cwd: str | Path,
        adapters: dict[str, AgentAdapter],
        store: RoomStore | None = None,
        config: DispatcherConfig | None = None,
        clock: Callable[[], float] = time.time,
        approval_decider: Callable | None = None,
        on_record: Callable[[MessageRecord], None] | None = None,
    ) -> None:
        self.room = Room(id=room_id, cwd=str(cwd))
        self.adapters = dict(adapters)
        self.store: RoomStore = adapt_store(store) if store is not None else InMemoryRoomStore()
        self.config = config or DispatcherConfig()
        self.clock = clock
        self.approval_decider = approval_decider
        self.on_record = on_record
        self.breaker = self.config.breaker or CircuitBreaker(clock=clock)
        self.kill = self.config.kill_switch or KillSwitch()
        self.repeat = RepeatDetector()
        self._queue: deque[ActivationRequest] = deque()
        self._chains: dict[str, ChainRecord] = {}
        self._active: _ActiveRun | None = None
        self._worker: asyncio.Task | None = None
        self._remembered: list[RememberedApproval] = []
        self._agent_failed: dict[str, str] = {}
        self._steps_since_transition: dict[str, int] = {}
        self._harness_cap_hits: dict[str, int] = {}
        self._token_warned: set[tuple[str, int]] = set()
        self._closed = False
        self._floor_hold = 0       # >0 while a human interrupt is landing
        self._worker_killed = False

    # -- small helpers ------------------------------------------------------
    def _now(self) -> float:
        return float(self.clock())

    def _post(self, author: str, kind: str, body: str = "",
              task_id: str | None = None, chain_id: str | None = None,
              **meta: Any) -> MessageRecord:
        msg = MessageRecord(room_id=self.room.id, author=author, kind=kind,
                            body=body, task_id=task_id, chain_id=chain_id,
                            meta=meta, ts=self._now())
        self.store.append_message(msg)
        if self.on_record:
            try:
                self.on_record(msg)
            except Exception:
                pass
        return msg

    def _member_status(self, agent: str, status: str) -> None:
        fn = getattr(self.store, "set_member_status", None)
        if fn:
            try:
                fn(self.room.id, agent, status)
            except Exception:
                pass

    def _system_card(self, card: str, body: str, chain_id: str | None = None,
                     task_id: str | None = None, **meta: Any) -> MessageRecord:
        return self._post("system", "card", body, task_id=task_id,
                          chain_id=chain_id, card=card, **meta)

    def _new_chain(self, soft: int | None = None, hard: int | None = None,
                   parent: str | None = None) -> ChainRecord:
        chain = ChainRecord(
            id="chain_" + uuid.uuid4().hex[:12], room_id=self.room.id,
            soft_limit=soft if soft is not None else self.config.soft_steps,
            hard_limit=hard if hard is not None else self.config.hard_steps,
            parent_chain_id=parent, created_at=self._now())
        self._chains[chain.id] = chain
        self.store.upsert_chain(chain)
        return chain

    def _chain(self, chain_id: str | None) -> ChainRecord | None:
        return self._chains.get(chain_id) if chain_id else None

    def _save_chain(self, chain: ChainRecord) -> None:
        self.store.upsert_chain(chain)

    def _set_task_state(self, task: TaskRecord, state: str, **kw: Any) -> None:
        task.state = state
        task.updated_at = self._now()
        for key, value in kw.items():
            setattr(task, key, value)
        self.store.upsert_task(task)
        self._steps_since_transition[task.id] = 0

    # -- public read views ---------------------------------------------------
    def timeline(self) -> list[MessageRecord]:
        return self.store.list_messages(self.room.id)

    def board(self) -> list[TaskRecord]:
        return self.store.list_tasks(self.room.id)

    def ledger(self) -> list[LedgerEntry]:
        return self.store.list_ledger(self.room.id)

    def approvals(self) -> list[ApprovalRecord]:
        return self.store.list_approvals(self.room.id)

    def chains(self) -> list[ChainRecord]:
        return list(self._chains.values())

    def counters(self, chain_id: str | None = None) -> dict[str, Any]:
        chain = self._chain(chain_id) if chain_id else (
            list(self._chains.values())[-1] if self._chains else None)
        if chain is None:
            return {"steps": 0, "activations": {}, "harness_turns": 0}
        return {
            "chain_id": chain.id, "steps": chain.steps,
            "soft_limit": chain.soft_limit, "hard_limit": chain.hard_limit,
            "activations": dict(chain.activations),
            "harness_turns": chain.harness_turns, "tokens": chain.tokens,
            "state": chain.state, "pause_reason": chain.pause_reason,
            "parent_chain_id": chain.parent_chain_id,
        }

    @property
    def active_agent(self) -> str | None:
        return self._active.request.agent if self._active else None

    @property
    def queued(self) -> list[ActivationRequest]:
        return list(self._queue)

    def mailbox(self, agent: str) -> list[ActivationRequest]:
        return [r for r in self._queue if r.agent == agent]

    def list_remembered(self) -> list[RememberedApproval]:
        now = self._now()
        return [r for r in self._remembered if r.expires_at > now]

    def revoke_remembered(self, approval_id: str) -> bool:
        before = len(self._remembered)
        self._remembered = [r for r in self._remembered if r.id != approval_id]
        return len(self._remembered) != before

    # -- human entry point (§2.3, §2.4, §2.5.2) ------------------------------
    async def human_message(self, text: str, reply_to_agent: str | None = None,
                            wait: bool = True) -> RoutingResult:
        """Accept immediately, persist, route. Mid-run this is the §2.5.2
        priority interrupt: the active agent is interrupted (grace, then
        kill via adapter), partial output persisted, and the requested
        activation queued next — the floor is released only once the
        interrupted run is confirmed quiesced, so there is never a second
        writer."""
        agents, unknown = parse_mentions(text)
        warnings: list[str] = []
        if unknown:
            warnings.append(f"unknown mention(s): {', '.join('@' + u for u in unknown)}")
        if not agents:
            if reply_to_agent in AGENTS:
                agents = [reply_to_agent]
            else:
                agents = ["hermes"]
        msg = self._post("dominic", "text", text, mentions=agents,
                         unknown_mentions=unknown)
        if unknown:
            self._post("system", "system_note",
                       f"Unknown mention(s) {', '.join('@' + u for u in unknown)} "
                       f"ignored; routed to {', '.join(agents)}.")

        active = self._active
        if active is not None:
            # Join the running chain; requested activation counts against it.
            chain = self._chain(active.request.chain_id) or self._new_chain()
            self._floor_hold += 1
            try:
                await self._interrupt_active("human_interrupt")
                # Queued agent chatter never jumps ahead of the human request.
                requests = [self._human_request(a, text, chain) for a in agents]
                for req in reversed(requests):
                    self._queue.appendleft(req)
            finally:
                self._floor_hold -= 1
        else:
            paused = [c for c in self._chains.values() if c.state == "paused"]
            hermes_dead_only = paused and all(
                c.pause_reason == "hermes_failed" for c in paused)
            if paused and not hermes_dead_only:
                # A fresh human message while cap/safeguard-paused is a
                # Redirect: pending work for the paused chain is cancelled,
                # the new message opens a fresh chain.
                for chain in paused:
                    self._cancel_queued(chain_id=chain.id)
                    chain.state = "redirected"
                    self._save_chain(chain)
                    self._system_card(
                        "redirect", "Human redirected; paused chain's queued "
                        "work cancelled.", chain_id=chain.id)
            # Hermes-dead pause: direct worker talk runs in a new chain
            # while delegated work stays queued/boarded for recovery.
            chain = self._new_chain()
            for agent in agents:
                self._queue.append(self._human_request(agent, text, chain))
        self._kick()
        if wait:
            await self.wait_idle()
        return RoutingResult(agents=agents, unknown_mentions=unknown,
                             chain_id=chain.id, message=msg, warnings=warnings)

    def _human_request(self, agent: str, text: str, chain: ChainRecord) -> ActivationRequest:
        return ActivationRequest(
            agent=agent, kind="human", chain_id=chain.id, prompt=text,
            idempotency_key=f"{self.room.id}:{chain.id}:human:{agent}:{uuid.uuid4().hex[:8]}")

    async def redirect(self, text: str, wait: bool = True) -> RoutingResult:
        return await self.human_message(text, wait=wait)

    # -- queue / worker loop ---------------------------------------------------
    def _kick(self) -> None:
        if self._closed:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.ensure_future(self._process_loop())

    async def kick(self, wait: bool = True) -> None:
        """Re-run the queue (e.g. after breaker cooldown / freeze cleared)."""
        self._kick()
        if wait:
            await self.wait_idle()

    async def wait_idle(self, timeout: float | None = None) -> None:
        async def _wait() -> None:
            while True:
                worker = self._worker
                if worker is not None and not worker.done():
                    await asyncio.shield(worker)
                    continue
                if self._active is not None or self._floor_hold:
                    await asyncio.sleep(0.001)
                    continue
                if any(self._eligible(r) is None for r in self._queue):
                    self._kick()
                    continue
                return
        if timeout is None:
            await _wait()
        else:
            await asyncio.wait_for(_wait(), timeout)

    async def run_until_idle(self) -> None:
        self._kick()
        await self.wait_idle()

    async def close(self) -> None:
        self._closed = True
        if self._active is not None:
            await self._interrupt_active("dispatcher_close", kill=True)
        if self._worker and not self._worker.done():
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass

    def _eligible(self, req: ActivationRequest) -> str | None:
        """None if dispatchable now, else a hold reason. Cap holds are
        handled by pausing the chain, not by silently skipping."""
        chain = self._chain(req.chain_id)
        if chain is None or chain.state in ("stopped", "redirected", "completed"):
            return "chain_closed"
        if chain.state == "paused":
            return "chain_paused"
        mode = self.kill.mode_for(room_id=self.room.id, agent=req.agent,
                                  task_id=req.task_id or "")
        if mode is not None:
            return f"kill_switch_{mode}"
        if req.agent in self._agent_failed and req.agent == "hermes":
            return "hermes_failed"
        if self.breaker.state(req.agent) == "open":
            return "circuit_open"
        if req.agent not in self.adapters:
            return "no_adapter"
        return None

    async def _process_loop(self) -> None:
        while self._queue and not self._closed and not self._floor_hold:
            req = None
            for candidate in list(self._queue):
                hold = self._eligible(candidate)
                if hold is None:
                    req = candidate
                    break
                if hold == "chain_closed":
                    self._queue.remove(candidate)
            if req is None:
                break  # everything held (paused / breaker / kill switch)
            self._queue.remove(req)
            chain = self._chain(req.chain_id)
            assert chain is not None
            if not self._try_count_step(chain, "activation", req):
                # Cap hit: retain the request at the head for Resume.
                self._queue.appendleft(req)
                break
            await self._run_activation(req)
            self._maybe_complete_chain(chain)
            if self._worker_killed:
                self._worker_killed = False
                break

    def _maybe_complete_chain(self, chain: ChainRecord) -> None:
        if chain.state != "running" or self._floor_hold:
            return
        if self._active is not None:
            return
        if any(r.chain_id == chain.id for r in self._queue):
            return
        chain.state = "completed"
        self._save_chain(chain)

    def _try_count_step(self, chain: ChainRecord, kind: str,
                        req: ActivationRequest | None = None,
                        agent: str = "", task_id: str | None = None) -> bool:
        """Count one coordination step, or pause the chain at the cap.
        Returns False when the step must not be dispatched."""
        if chain.state == "paused":
            return False
        nxt = chain.steps + 1
        if nxt > chain.hard_limit:
            self._pause_chain(chain, "hard_cap",
                              f"Hard cap hit: {chain.hard_limit} coordination "
                              f"steps. Stopped; Resume needs a raised budget.")
            return False
        if nxt > chain.soft_limit:
            self._pause_chain(chain, "soft_cap",
                              f"Soft cap hit: {chain.soft_limit} coordination "
                              f"steps. Paused — Resume (raised budget), "
                              f"Redirect, or Stop.")
            return False
        chain.steps = nxt
        agent = agent or (req.agent if req else "")
        task_id = task_id or (req.task_id if req else None)
        if kind == "activation" and agent:
            chain.activations[agent] = chain.activations.get(agent, 0) + 1
        if task_id:
            self._steps_since_transition[task_id] = (
                self._steps_since_transition.get(task_id, 0) + 1)
        self.store.append_ledger(LedgerEntry(
            room_id=self.room.id, chain_id=chain.id, kind=kind, agent=agent,
            task_id=task_id, steps=1, ts=self._now()))
        self._save_chain(chain)
        return True

    def _pause_chain(self, chain: ChainRecord, reason: str, body: str,
                     task_id: str | None = None, **meta: Any) -> None:
        if chain.state == "paused" and chain.pause_reason == reason:
            return
        chain.state = "paused"
        chain.pause_reason = reason
        self._save_chain(chain)
        self._system_card(
            "cap_hit" if reason in ("soft_cap", "hard_cap") else "paused",
            body, chain_id=chain.id, task_id=task_id,
            options=["resume_raised_budget", "redirect", "stop"],
            steps=chain.steps, soft_limit=chain.soft_limit,
            hard_limit=chain.hard_limit, reason=reason, **meta)

    def _cancel_queued(self, chain_id: str | None = None,
                       agent: str | None = None,
                       task_id: str | None = None) -> int:
        kept: deque[ActivationRequest] = deque()
        removed = 0
        for req in self._queue:
            if ((chain_id and req.chain_id == chain_id)
                    or (agent and req.agent == agent)
                    or (task_id and req.task_id == task_id)):
                removed += 1
                if req.task_id:
                    task = self.store.get_task(req.task_id)
                    if task and task.state in ("assigned", "in_progress", "blocked"):
                        self._set_task_state(task, "cancelled",
                                             blocker="queued work cancelled")
            else:
                kept.append(req)
        self._queue = kept
        return removed

    # -- activation execution --------------------------------------------------
    async def _run_activation(self, req: ActivationRequest) -> None:
        chain = self._chain(req.chain_id)
        task = self.store.get_task(req.task_id) if req.task_id else None
        if not self.store.claim_idempotency(req.idempotency_key):
            self._post("system", "system_note",
                       f"Duplicate dispatch suppressed (idempotency "
                       f"{req.idempotency_key}).", task_id=req.task_id,
                       chain_id=req.chain_id)
            return
        # Circuit breaker probe bookkeeping: allow() consumes the probe slot.
        self.breaker.allow(req.agent)
        envelope = req.envelope or (task.envelope if task else None)
        cap = self.config.default_harness_turns.get(req.agent, 10)
        if task and task.budget.get("max_harness_turns"):
            cap = int(task.budget["max_harness_turns"])
        ctx = ActivationContext(
            room=self.room, agent=req.agent, chain_id=req.chain_id,
            task_id=req.task_id, cycle=req.cycle, attempt=req.attempt,
            idempotency_key=req.idempotency_key, cwd=self.room.cwd,
            harness_turn_cap=cap,
            deadline_s=self.config.wall_clock_s.get(req.agent, 300.0),
            envelope=envelope, prompt=req.prompt)
        run = _ActiveRun(request=req, ctx=ctx)
        state: dict[str, Any] = {
            "text": [], "tool_calls": 0, "tokens_in": 0, "tokens_out": 0,
            "result": None, "delegations": 0, "approved_tools": set(),
            "outcome": "", "error": "", "warned_wall": False,
        }
        ctx.delegate = lambda env: self._handle_delegation(req, ctx, env, state=state)
        ctx.request_approval = lambda tool, args=None: self._decide_approval(
            req, ctx, tool, dict(args or {}))
        self._active = run
        if task and req.kind in ("delegation", "review", "fix"):
            # Return-to-lead / human activations carry task_id for context
            # only; they must not move the task back to in_progress.
            self._set_task_state(task, "in_progress")
        _live.begin(self.room.id, req.agent)
        self._member_status(req.agent, "active")
        started_clock, started_real = self._now(), asyncio.get_event_loop().time()
        run.task = asyncio.current_task()
        try:
            await self._consume(req, ctx, run, state)
        except asyncio.CancelledError:
            state["outcome"] = "interrupted"
            state["error"] = run.interrupt_reason or "cancelled"
            # Swallow only cancellations we issued (kill after grace);
            # a close() sets _closed first. External cancellation of the
            # worker still propagates via _closed check in _finish path.
            if not (run.kill_after_grace or self._closed):
                self._active = None
                run.done.set()
                raise
        except DelegationUnavailableError as exc:
            state["outcome"] = "delegation_unavailable"
            state["error"] = str(exc)
        except Exception as exc:  # adapter death / provider failure
            state["outcome"] = "failed"
            state["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            wall = max(self._now() - started_clock,
                       asyncio.get_event_loop().time() - started_real)
            self._active = None
            run.done.set()
        _live.finish(self.room.id, req.agent)
        self._member_status(req.agent, "idle")
        self._finish_activation(req, ctx, run, state, wall)
        if chain:
            chain.harness_turns += state["tool_calls"]
            chain.tokens += state["tokens_in"] + state["tokens_out"]
            self._save_chain(chain)
        self.store.append_ledger(LedgerEntry(
            room_id=self.room.id, chain_id=req.chain_id, kind="result",
            agent=req.agent, task_id=req.task_id,
            harness_turns=state["tool_calls"], tokens_in=state["tokens_in"],
            tokens_out=state["tokens_out"], wall_s=wall,
            outcome=state["outcome"] or (state["result"].status if state["result"] else ""),
            ts=self._now()))

    async def _consume(self, req: ActivationRequest, ctx: ActivationContext,
                       run: _ActiveRun, state: dict) -> None:
        adapter = self.adapters[req.agent]
        produced = adapter.activate(self.room, req.agent, ctx.envelope, ctx)
        if inspect.isawaitable(produced):
            produced = await produced
        deadline = self.config.wall_clock_s.get(req.agent, 300.0)
        warn_at = self.config.wall_clock_warn_s.get(req.agent)
        started = asyncio.get_event_loop().time()
        started_clock = self._now()

        def elapsed() -> float:
            return max(asyncio.get_event_loop().time() - started,
                       self._now() - started_clock)

        async def handle(event: AgentEvent) -> bool:
            """Returns False when consumption must stop."""
            if warn_at and not state["warned_wall"] and elapsed() > warn_at:
                state["warned_wall"] = True
                self._post("system", "system_note",
                           f"{req.agent} activation past wall-clock warning "
                           f"({warn_at:.0f}s); hard limit {deadline:.0f}s.",
                           task_id=req.task_id, chain_id=req.chain_id)
            if elapsed() > deadline:
                state["outcome"] = "timed_out"
                state["error"] = f"wall-clock hard limit {deadline:.0f}s exceeded"
                await self._call_adapter(req.agent, "interrupt")
                return False
            return await self._handle_event(req, ctx, run, state, event)

        if hasattr(produced, "__aiter__"):
            iterator = produced.__aiter__()
            while True:
                remaining = deadline - elapsed()
                if remaining <= 0:
                    state["outcome"] = "timed_out"
                    state["error"] = f"wall-clock hard limit {deadline:.0f}s exceeded"
                    await self._call_adapter(req.agent, "interrupt")
                    break
                try:
                    event = await asyncio.wait_for(iterator.__anext__(), remaining)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    state["outcome"] = "timed_out"
                    state["error"] = f"wall-clock hard limit {deadline:.0f}s exceeded"
                    await self._call_adapter(req.agent, "interrupt")
                    break
                if not await handle(event):
                    break
        elif isinstance(produced, Iterable):
            for event in produced:
                if not await handle(event):
                    break
                if ctx.interrupted:
                    state["outcome"] = state["outcome"] or "interrupted"
                    break
        else:
            raise AgentDiedError(
                f"adapter for {req.agent} returned non-iterable {type(produced).__name__}")

    async def _call_adapter(self, agent: str, method: str) -> None:
        adapter = self.adapters.get(agent)
        fn = getattr(adapter, method, None)
        if fn is None:
            return
        try:
            result = fn(agent) if method == "interrupt" else fn(agent)
            if inspect.isawaitable(result):
                await result
        except Exception:
            pass  # interrupt/stop are best-effort; kill path cancels the task

    async def _interrupt_active(self, reason: str, kill: bool = False) -> bool:
        """§2.5.2: interrupt, grace, then kill via adapter + task cancel.
        Returns only once the run is quiesced (floor safe to release)."""
        run = self._active
        if run is None:
            return False
        run.interrupt_reason = reason
        run.ctx.interrupted = True
        run.ctx.interrupt_reason = reason
        await self._call_adapter(run.request.agent, "interrupt")
        grace = 0.0 if kill else self.config.interrupt_grace_s
        try:
            await asyncio.wait_for(run.done.wait(), grace)
            return True
        except asyncio.TimeoutError:
            pass
        run.kill_after_grace = True
        self._worker_killed = True
        await self._call_adapter(run.request.agent, "stop")
        # The activation runs inside the worker task; cancelling it is the
        # process-group-kill equivalent for in-process adapters. Real
        # adapters kill their subprocess in stop() before this lands.
        worker = self._worker
        if worker is not None and worker is not asyncio.current_task():
            worker.cancel()
            try:
                await worker
            except (asyncio.CancelledError, Exception):
                pass
            self._worker = None
        await run.done.wait()
        return True

    async def interrupt_active(self, reason: str = "human_interrupt") -> bool:
        interrupted = await self._interrupt_active(reason)
        self._kick()
        return interrupted

    # -- event handling ----------------------------------------------------------
    async def _handle_event(self, req: ActivationRequest, ctx: ActivationContext,
                            run: _ActiveRun, state: dict, event: AgentEvent) -> bool:
        chain = self._chain(req.chain_id)
        if event.kind == "thinking":
            _live.thinking(self.room.id, req.agent, event.text)
            return True
        if event.kind == "text":
            # Agent prose is display-only: @mentions in it never wake anyone.
            if event.text:
                _live.text(self.room.id, req.agent, event.text)
                if state["text"] and \
                        " ".join(state["text"][-1].split()) == \
                        " ".join(event.text.split()):
                    return True
                state["text"].append(event.text)
                self._post(req.agent, "text", event.text,
                           task_id=req.task_id, chain_id=req.chain_id)
            return True
        if event.kind == "usage":
            state["tokens_in"] += int(event.usage.get("tokens_in", 0) or 0)
            state["tokens_out"] += int(event.usage.get("tokens_out", 0) or 0)
            _live.usage(self.room.id, req.agent,
                        int(event.usage.get("tokens_out", 0) or 0))
            self._token_warn(chain, state)
            return True
        if event.kind == "delegation":
            await self._handle_delegation(req, ctx, event.payload, state=state)
            return True
        if event.kind == "approval_request":
            decision = await self._decide_approval(
                req, ctx, event.tool, event.args, request_id=event.request_id)
            ctx.approval_decisions[event.request_id] = decision
            return True
        if event.kind == "tool":
            return await self._handle_tool(req, ctx, run, state, event)
        if event.kind == "result":
            state["result"] = event
            return True
        self._post("system", "system_note",
                   f"Ignored unknown event kind {event.kind!r} from {req.agent}.",
                   task_id=req.task_id, chain_id=req.chain_id)
        return True

    def _token_warn(self, chain: ChainRecord | None, state: dict) -> None:
        budget = self.config.token_warn_budget
        if not budget or chain is None:
            return
        total = chain.tokens + state["tokens_in"] + state["tokens_out"]
        for pct in (70, 90):
            if total >= budget * pct / 100 and (chain.id, pct) not in self._token_warned:
                self._token_warned.add((chain.id, pct))
                self._post("system", "system_note",
                           f"Token usage at {pct}% of configured figure "
                           f"({total}/{budget}); warn-only in v1, no hard stop.",
                           chain_id=chain.id)

    async def _handle_tool(self, req: ActivationRequest, ctx: ActivationContext,
                           run: _ActiveRun, state: dict, event: AgentEvent) -> bool:
        state["tool_calls"] += 1
        _live.tool(self.room.id, req.agent, event.tool,
                   _tool_detail(event.tool, event.args))
        self._post(req.agent, "tool", event.tool, task_id=req.task_id,
                   chain_id=req.chain_id, tool=event.tool, args=event.args)
        if state["tool_calls"] > ctx.harness_turn_cap:
            state["outcome"] = "harness_cap"
            state["error"] = (f"harness-turn cap {ctx.harness_turn_cap} exhausted "
                              f"inside activation")
            await self._call_adapter(req.agent, "interrupt")
            return False
        if self.repeat.observe_tool_call(
                f"{req.chain_id}:{req.agent}:{req.task_id}", event.tool, event.args):
            state["outcome"] = "repeat_loop"
            state["error"] = "same tool call repeated inside a 5-turn window"
            await self._call_adapter(req.agent, "interrupt")
            return False
        # Enforce hard-deny / approval at the tool event itself, so an
        # adapter that never asks still cannot run a denied action here.
        sig = tool_call_hash(event.tool, event.args)
        if sig in state["approved_tools"]:
            return True
        decision = await self._decide_approval(req, ctx, event.tool, event.args,
                                                from_tool_event=True)
        if decision["decision"] in ("allow", "allow_once", "dont_ask_again", "remembered"):
            state["approved_tools"].add(sig)
            return True
        state["outcome"] = ("contract_violation" if decision["decision"] == "hard_deny"
                            else "approval_denied")
        state["error"] = decision.get("reason", "action denied")
        await self._call_adapter(req.agent, "interrupt")
        return False

    # -- approvals (§2.9) ---------------------------------------------------------
    async def _decide_approval(self, req: ActivationRequest, ctx: ActivationContext,
                               tool: str, args: dict, request_id: str = "",
                               from_tool_event: bool = False) -> dict:
        task = self.store.get_task(req.task_id) if req.task_id else None
        kill_mode = self.kill.mode_for(room_id=self.room.id, agent=req.agent,
                                       task_id=req.task_id or "", tool=tool)
        frozen = kill_mode in ("freeze", "hard")
        decision = evaluate_action(
            agent=req.agent, tool=tool, args=args, cwd=ctx.cwd,
            room_cwd=self.room.cwd,
            scope_files=task.scope_files if task else (),
            forbidden_paths=task.forbidden_paths if task else (),
            frozen=frozen)
        if kill_mode == "soft" and self.kill.mode_for(tool=tool) == "soft":
            decision = type(decision)("hard_deny",
                                      f"tool {tool} soft-stopped by kill switch", "deny")
        rec = ApprovalRecord(
            id=request_id or ("apr_" + uuid.uuid4().hex[:10]),
            room_id=self.room.id, agent=req.agent, tool=tool, args=dict(args),
            cwd=ctx.cwd, reason=decision.reason, risk=decision.risk,
            task_id=req.task_id, chain_id=req.chain_id, ts=self._now())
        if decision.hard_denied:
            # Refused and logged, never carded for approval.
            rec.decision = "hard_deny"
            self.store.record_approval(rec)
            self._post("system", "system_note",
                       f"Hard-denied {req.agent} {tool}: {decision.reason}",
                       task_id=req.task_id, chain_id=req.chain_id,
                       card="hard_deny", tool=tool)
            return {"decision": "hard_deny", "reason": decision.reason, "id": rec.id}
        if decision.allowed:
            rec.decision = "allow_once"
            self.store.record_approval(rec)
            return {"decision": "allow", "reason": decision.reason, "id": rec.id}
        # Remembered "don't ask again" — narrow scope only (§2.9).
        now = self._now()
        for remembered in self.list_remembered():
            if remembered.matches(agent=req.agent, tool=tool, args=args,
                                  cwd=ctx.cwd, room_id=self.room.id, now=now):
                rec.decision = "remembered"
                rec.scope_description = remembered.describe()
                self.store.record_approval(rec)
                return {"decision": "remembered", "reason": remembered.describe(),
                        "id": rec.id}
        # Needs Dominic. Card first; no decider / timeout = deny.
        rec.scope_description = (
            f"Don't-ask-again would bind: {req.agent} + {tool} + exact "
            f"command pattern + cwd {ctx.cwd} + expiry (max 24h), revocable.")
        self.store.record_approval(rec)
        _live.awaiting_approval(self.room.id, req.agent, tool)
        self._post("system", "approval",
                   f"{req.agent} requests {tool}: {decision.reason}",
                   task_id=req.task_id, chain_id=req.chain_id,
                   approval_id=rec.id, tool=tool, args=args,
                   options=["allow_once", "dont_ask_again", "deny"],
                   scope=rec.scope_description)
        verdict: Any = None
        if self.approval_decider is not None:
            try:
                verdict = self.approval_decider(rec)
                if inspect.isawaitable(verdict):
                    verdict = await verdict
            except Exception:
                verdict = None
        if isinstance(verdict, dict):
            choice = str(verdict.get("decision", "deny"))
            slots = verdict.get("variable_slots", ())
            ttl = verdict.get("ttl_s")
        else:
            choice, slots, ttl = str(verdict or "deny_timeout"), (), None
        if choice not in ("allow_once", "dont_ask_again", "deny", "deny_timeout"):
            choice = "deny"
        rec.decision = choice
        self.store.record_approval(rec)
        if choice == "dont_ask_again":
            remembered = make_remembered(
                agent=req.agent, tool=tool, args=args, cwd=ctx.cwd,
                room_id=self.room.id, now=now, ttl_s=ttl, variable_slots=slots)
            self._remembered.append(remembered)
            rec.scope_description = remembered.describe()
            self.store.record_approval(rec)
        return {"decision": choice, "reason": decision.reason, "id": rec.id}

    # -- delegation (§2.6): validated tool call, never prose -----------------------
    def validate_envelope(self, envelope: Any) -> tuple[list[str], dict, list[str]]:
        """Returns (errors, cleaned_envelope, clamp_notes). Invalid tasks
        never reach workers; budgets are clamped, never ceiling-raising."""
        errors: list[str] = []
        clamps: list[str] = []
        if not isinstance(envelope, dict):
            return ["envelope must be an object"], {}, []
        env = dict(envelope)
        to = str(env.get("to", "")).lower()
        typ = str(env.get("type", "")).lower()
        if to not in ("claude", "codex"):
            errors.append(f"'to' must be claude|codex, got {env.get('to')!r}")
        if typ not in TASK_TYPES:
            errors.append(f"'type' must be one of {TASK_TYPES}, got {env.get('type')!r}")
        elif to in ("claude", "codex") and to not in _TYPE_ASSIGNEE[typ]:
            errors.append(f"role contract: type {typ!r} cannot be assigned to {to}")
        if env.get("from") not in (None, "hermes"):
            errors.append("only hermes may delegate in the room")
        for field_name in ("intent", "objective", "output_format"):
            value = env.get(field_name)
            if not isinstance(value, str) or not value.strip():
                errors.append(f"'{field_name}' must be a non-empty string")
            elif len(value) > 4000:
                errors.append(f"'{field_name}' exceeds 4000 chars")
        for field_name in ("scope_files", "forbidden_paths", "context_refs"):
            value = env.get(field_name, [])
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                errors.append(f"'{field_name}' must be a list of strings")
                env[field_name] = []
        criteria = env.get("acceptance_criteria")
        if (not isinstance(criteria, list) or not criteria
                or not all(isinstance(x, str) and x.strip() for x in criteria)):
            errors.append("'acceptance_criteria' must be a non-empty list of strings")
        room_root = Path(self.room.cwd)
        for path in env.get("scope_files", []) if isinstance(env.get("scope_files"), list) else []:
            p = Path(path)
            resolved = p if p.is_absolute() else room_root / p
            try:
                resolved.resolve(strict=False).relative_to(room_root.resolve(strict=False))
            except ValueError:
                errors.append(f"scope_files path escapes room folder: {path}")
        budget = env.get("budget", {})
        if not isinstance(budget, dict):
            errors.append("'budget' must be an object")
            budget = {}
        budget = dict(budget)
        for key in ("max_harness_turns", "max_tokens", "deadline_min"):
            if key in budget:
                value = budget[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                    errors.append(f"budget.{key} must be a positive number")
        if isinstance(budget.get("max_harness_turns"), (int, float)):
            asked = int(budget["max_harness_turns"])
            clamped = max(15, min(asked, self.config.harness_turns_ceiling))
            if clamped != asked:
                clamps.append(f"max_harness_turns {asked} clamped to {clamped} "
                              f"(per-activation ceiling; chain hard cap unchanged)")
            budget["max_harness_turns"] = clamped
        if isinstance(budget.get("deadline_min"), (int, float)) and to in AGENTS:
            ceiling_min = self.config.wall_clock_s.get(to, 300.0) / 60.0
            if float(budget["deadline_min"]) > ceiling_min:
                clamps.append(f"deadline_min {budget['deadline_min']} clamped to "
                              f"{ceiling_min:g} ({to} wall-clock hard limit)")
                budget["deadline_min"] = ceiling_min
        env["budget"] = budget
        review = env.get("review")
        if review is not None:
            if not isinstance(review, dict):
                errors.append("'review' must be an object")
            else:
                review = dict(review)
                reviewer = str(review.get("reviewer", "codex")).lower()
                if reviewer != "codex":
                    errors.append("review.reviewer must be codex (read-only reviewer)")
                cycles = review.get("max_cycles", self.config.max_review_cycles)
                if isinstance(cycles, bool) or not isinstance(cycles, int) or cycles <= 0:
                    errors.append("review.max_cycles must be a positive integer")
                elif cycles > self.config.max_review_cycles:
                    clamps.append(f"review.max_cycles {cycles} clamped to "
                                  f"{self.config.max_review_cycles} (locked)")
                    review["max_cycles"] = self.config.max_review_cycles
                review["reviewer"] = reviewer
                env["review"] = review
        depth = env.get("depth", 1)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth > 2:
            errors.append("delegation depth must be an integer <= 2")
        env["to"], env["type"] = to, typ
        return errors, env, clamps

    async def _handle_delegation(self, req: ActivationRequest, ctx: ActivationContext,
                                 envelope: Any, state: dict | None = None) -> dict:
        chain = self._chain(req.chain_id)
        assert chain is not None

        def reject(errors: list[str], malformed: bool = True) -> dict:
            result = {"ok": False, "errors": errors}
            ctx.delegation_results.append(result)
            self._post("system", "card",
                       "Delegation rejected: " + "; ".join(errors),
                       chain_id=req.chain_id, card="delegation_rejected",
                       errors=errors)
            if malformed:
                chain.malformed_delegations += 1
                self._save_chain(chain)
                if self.breaker.record_failure("hermes"):
                    self._system_card("circuit_open",
                                      "Circuit breaker opened for hermes "
                                      "(repeated failures/malformed delegations).",
                                      chain_id=req.chain_id)
                if chain.malformed_delegations >= self.config.max_malformed_per_chain:
                    self._pause_chain(
                        chain, "malformed_delegation",
                        "Repeated malformed delegations; escalated to Dominic "
                        "with raw attempts on the timeline.")
            return result

        if req.agent != "hermes":
            return reject([f"{req.agent} may not delegate; workers never wake "
                           f"each other"], malformed=False)
        mode = self.kill.mode_for(room_id=self.room.id, agent="hermes")
        if mode is not None:
            return reject([f"kill switch engaged ({mode}); delegation refused"],
                          malformed=False)
        errors, env, clamps = self.validate_envelope(envelope)
        if errors:
            return reject(errors)
        if state is not None and state["delegations"] >= \
                self.config.max_delegations_per_activation:
            return reject([f"fan-out cap: max "
                           f"{self.config.max_delegations_per_activation} "
                           f"delegations per Hermes activation"], malformed=False)
        task_id = str(env.get("task_id") or ("t_" + uuid.uuid4().hex[:12]))
        idem = str(env.get("idempotency_key")
                   or f"{self.room.id}:{task_id}:1:1")
        if self.store.get_task(task_id) is not None:
            return reject([f"duplicate task_id {task_id}"], malformed=False)
        if not self._try_count_step(chain, "delegation", agent="hermes",
                                    task_id=task_id):
            return reject(["coordination-step cap reached; delegation not issued"],
                          malformed=False)
        task = TaskRecord(
            id=task_id, room_id=self.room.id, type=env["type"], to=env["to"],
            intent=env["intent"], objective=env["objective"],
            scope_files=list(env.get("scope_files", [])),
            forbidden_paths=list(env.get("forbidden_paths", [])),
            acceptance_criteria=list(env["acceptance_criteria"]),
            output_format=env["output_format"],
            context_refs=list(env.get("context_refs", [])),
            budget=dict(env.get("budget", {})), review=env.get("review"),
            chain_id=req.chain_id, idempotency_key=idem, envelope=env,
            clamp_notes=clamps, created_at=self._now(), updated_at=self._now())
        self.store.upsert_task(task)
        self._post("hermes", "delegation",
                   f"Hermes → {task.to}: {task.intent}",
                   task_id=task.id, chain_id=req.chain_id,
                   envelope=env, clamp_notes=clamps)
        if state is not None:
            state["delegations"] += 1
        self._queue.append(ActivationRequest(
            agent=task.to, kind="delegation", chain_id=req.chain_id,
            prompt=task.objective, envelope=env, task_id=task.id,
            cycle=1, attempt=1, idempotency_key=idem))
        result = {"ok": True, "task_id": task.id, "clamp_notes": clamps}
        ctx.delegation_results.append(result)
        return result

    async def delegate(self, envelope: dict, chain_id: str | None = None) -> dict:
        """Tool-surface entry for a Hermes adapter running outside an
        activation event stream. Same validation; counts one step."""
        chain = self._chain(chain_id) if chain_id else self._new_chain()
        req = ActivationRequest(agent="hermes", kind="human", chain_id=chain.id)
        ctx = ActivationContext(
            room=self.room, agent="hermes", chain_id=chain.id, task_id=None,
            cycle=1, attempt=1, idempotency_key="", cwd=self.room.cwd,
            harness_turn_cap=0, deadline_s=0)
        result = await self._handle_delegation(req, ctx, envelope)
        if result.get("ok"):
            self._kick()
        return result

    def delegation_unavailable(self, reason: str = "") -> MessageRecord:
        """§2.6 fail-safe: no prose-parsing fallback, Dominic dispatches."""
        return self._system_card(
            "delegation_unavailable",
            "Delegation tool unavailable; Hermes' plan stands as prose and "
            "nothing was dispatched. Dispatch manually via @mention. "
            + reason)

    # -- activation completion / return-to-lead / review loop ----------------------
    def _finish_activation(self, req: ActivationRequest, ctx: ActivationContext,
                           run: _ActiveRun, state: dict, wall: float) -> None:
        chain = self._chain(req.chain_id)
        task = self.store.get_task(req.task_id) if req.task_id else None
        result: AgentEvent | None = state["result"]
        outcome = state["outcome"]
        partial = "\n".join(state["text"])
        if not outcome and result is None:
            outcome = "no_status"
            state["error"] = "activation ended without machine-readable status"
        if not outcome and result is not None and result.status not in RESULT_STATUSES:
            outcome = "no_status"
            state["error"] = f"invalid result status {result.status!r}"
        state["outcome"] = outcome or (result.status if result else "")
        delegated = req.kind in ("delegation", "review", "fix") and task is not None

        # --- interrupted / killed: persist partial, never route follow-ups.
        if outcome == "interrupted" or run.interrupt_reason:
            reason = run.interrupt_reason or state["error"] or "interrupted"
            if task:
                self._set_task_state(task, "blocked", blocker=reason,
                                     result_summary=partial)
            self._post("system", "card",
                       f"{req.agent} activation interrupted ({reason}); partial "
                       f"output persisted, task state preserved on the board.",
                       task_id=req.task_id, chain_id=req.chain_id,
                       card="interrupted", partial=partial)
            return

        # --- adapter failure / death (§2.3.1).
        if outcome in ("failed", "no_status", "contract_violation",
                       "approval_denied", "delegation_unavailable"):
            opened = self.breaker.record_failure(req.agent)
            if task:
                self._set_task_state(
                    task, "failed" if outcome != "delegation_unavailable" else "blocked",
                    blocker=state["error"], result_summary=partial)
            if req.agent == "hermes":
                self._agent_failed["hermes"] = state["error"]
                if chain:
                    self._pause_chain(
                        chain, "hermes_failed",
                        f"Hermes failed ({state['error']}). Board and pending "
                        f"tasks intact; workers will not message each other. "
                        f"Direct @claude/@codex still works; recover Hermes "
                        f"to resume coordination.", task_id=req.task_id)
            else:
                self._system_card(
                    "agent_failed",
                    f"{req.agent} activation {outcome}: {state['error']}",
                    chain_id=req.chain_id, task_id=req.task_id)
                if delegated and chain and chain.state == "running":
                    self._wake_hermes(req, f"{req.agent} failed on task "
                                      f"{task.id}: {state['error']}")
            if opened:
                self._system_card(
                    "circuit_open",
                    f"Circuit breaker opened for {req.agent} "
                    f"({self.breaker.failure_threshold} failures/"
                    f"{self.breaker.window_s:.0f}s); cooldown "
                    f"{self.breaker.cooldown_s:.0f}s, then one probe.",
                    chain_id=req.chain_id)
            return

        # --- caps inside the activation: end it, never extend the chain.
        if outcome in ("timed_out", "harness_cap", "repeat_loop"):
            if task:
                self._set_task_state(task, "timed_out" if outcome == "timed_out"
                                     else "blocked",
                                     blocker=state["error"],
                                     result_summary=partial)
            self._system_card(
                "cap_hit",
                f"{req.agent} activation stopped: {state['error']}. Partial "
                f"result preserved. Resume (raised budget) / Redirect / Stop.",
                chain_id=req.chain_id, task_id=req.task_id,
                options=["resume_raised_budget", "redirect", "stop"],
                reason=outcome, partial=partial)
            if outcome == "repeat_loop" and chain:
                self._pause_chain(chain, "repeat_loop",
                                  "Repeat detection fired; chain paused "
                                  "instead of looping.", task_id=req.task_id)
                return
            if outcome == "harness_cap" and task:
                hits = self._harness_cap_hits.get(task.id, 0) + 1
                self._harness_cap_hits[task.id] = hits
                if hits >= 2 and chain:
                    self._pause_chain(
                        chain, "no_progress",
                        "Harness-turn cap burned twice on the same task; "
                        "line terminated and escalated.", task_id=task.id)
                    return
            if delegated and chain and chain.state == "running":
                self._wake_hermes(req, f"{req.agent} stopped on task {task.id}: "
                                  f"{state['error']}")
            return

        assert result is not None
        self.breaker.record_success(req.agent)
        if req.agent == "hermes":
            self._agent_failed.pop("hermes", None)
        summary = result.text or partial
        # Dedupe: the agent's prose already posted as text message(s).
        # A RESULT card repeating identical text (plain chat reply, no
        # task/verdict/files) is a duplicate — suppress it. Task results
        # keep their card (verdict/checkpoint/handover live there).
        _norm = lambda t: " ".join((t or "").split())
        _dup = (not result.payload.get("verdict")
                and not result.payload.get("files_changed")
                and summary.strip()
                and (_norm(summary) in _norm(partial)
                     or _norm(summary)[:120] in _norm(partial)))
        if not _dup:
            self._post(req.agent, "result", summary, task_id=req.task_id,
                       chain_id=req.chain_id, status=result.status,
                       verdict=result.payload.get("verdict", ""),
                       findings=result.payload.get("findings", []),
                       files_changed=result.payload.get("files_changed", []),
                       tests=result.payload.get("tests", ""))

        # Repeat / no-progress across activations (§2.7).
        repeat_key = (f"{req.chain_id}:{req.agent}:"
                      f"{req.task_id if req.agent != 'hermes' else ''}")
        if chain and self.repeat.observe_output(repeat_key, summary):
            if task:
                self._set_task_state(task, "blocked", blocker="repeat_output",
                                     result_summary=summary)
            self._pause_chain(chain, "repeat_loop",
                              f"{req.agent} repeated identical output; chain "
                              f"paused and surfaced instead of looping.",
                              task_id=req.task_id)
            return
        if task and self.repeat.observe_progress(
                task.id, result.payload.get("diff_hash")
                or result.payload.get("findings_hash")):
            self._set_task_state(task, "blocked", blocker="no_progress",
                                 result_summary=summary)
            if chain:
                self._pause_chain(chain, "no_progress",
                                  "Two consecutive activations with unchanged "
                                  "diff/findings; terminated and escalated.",
                                  task_id=task.id)
            return
        if (task and chain
                and self._steps_since_transition.get(task.id, 0) >= 3
                and result.status not in ("DONE",)):
            self._pause_chain(chain, "no_progress",
                              "3 coordination steps on one task with no state "
                              "transition; escalated.", task_id=task.id)
            return

        if result.status == "NEEDS_HUMAN":
            if task:
                self._set_task_state(task, "blocked", blocker="needs_human",
                                     result_summary=summary)
            if chain:
                self._pause_chain(chain, "needs_human",
                                  f"{req.agent} needs Dominic: {summary}",
                                  task_id=req.task_id)
            return
        if result.status == "BLOCKED":
            if task:
                self._set_task_state(task, "blocked",
                                     blocker=summary or "blocked",
                                     result_summary=summary)
            if delegated and chain and chain.state == "running":
                self._wake_hermes(req, f"{req.agent} blocked on task "
                                  f"{task.id}: {summary}")
            elif req.agent == "hermes" and chain:
                self._pause_chain(chain, "blocked",
                                  f"Hermes blocked: {summary}")
            return
        if result.status == "HANDOFF":
            if result.payload.get("delegation_unavailable"):
                self.delegation_unavailable(summary)
                if chain:
                    self._pause_chain(chain, "delegation_unavailable",
                                      "Delegation unavailable; awaiting "
                                      "Dominic's manual dispatch.")
                return
            if delegated and chain and chain.state == "running":
                self._wake_hermes(req, f"{req.agent} handed off task "
                                  f"{task.id}: {summary}")
            return

        # DONE.
        if req.agent == "hermes":
            return  # queued delegations (if any) run next; else chain completes
        if not delegated:
            return  # human-direct worker answer; no return-to-lead noise
        assert task is not None and chain is not None
        if req.kind == "review" or (task.type == "review" and req.agent == "codex"):
            self._handle_verdict(req, task, result, summary)
            return
        review = task.review or {}
        if (review.get("reviewer") == "codex" or task.type == "review") \
                and req.agent == "claude":
            self._set_task_state(task, "verifying", result_summary=summary)
            self._queue.append(ActivationRequest(
                agent="codex", kind="review", chain_id=req.chain_id,
                prompt=f"Review task {task.id} cycle {task.cycle}: {summary}",
                envelope=task.envelope, task_id=task.id, cycle=task.cycle,
                attempt=task.attempt,
                idempotency_key=f"{self.room.id}:{task.id}:{task.cycle}:"
                                f"{task.attempt}:review"))
            return
        self._set_task_state(task, "approved", result_summary=summary)
        if chain.state == "running":
            self._wake_hermes(req, f"{req.agent} completed task {task.id}: {summary}")

    def _handle_verdict(self, req: ActivationRequest, task: TaskRecord,
                        result: AgentEvent, summary: str) -> None:
        chain = self._chain(req.chain_id)
        verdict = str(result.payload.get("verdict", "")).lower()
        findings = result.payload.get("findings", [])
        max_cycles = int((task.review or {}).get(
            "max_cycles", self.config.max_review_cycles))
        max_cycles = min(max_cycles, self.config.max_review_cycles)
        if verdict == "pass":
            self._set_task_state(task, "approved", verdict="pass",
                                 findings=findings, result_summary=summary)
            if chain and chain.state == "running":
                self._wake_hermes(req, f"Codex verdict PASS on task {task.id} "
                                  f"(cycle {task.cycle}): {summary}")
            return
        if verdict != "fail":
            self._set_task_state(task, "blocked", blocker="verdict_missing",
                                 result_summary=summary)
            if chain:
                self._pause_chain(chain, "verdict_missing",
                                  "Codex review returned no pass/fail verdict; "
                                  "escalated rather than guessing.",
                                  task_id=task.id)
            return
        self._set_task_state(task, "verifying", verdict="fail",
                             findings=findings, result_summary=summary)
        if task.cycle >= max_cycles:
            self._set_task_state(task, "blocked",
                                 blocker=f"review cycles exhausted ({max_cycles})",
                                 verdict="fail", findings=findings)
            self._system_card(
                "review_exhausted",
                f"Review loop exhausted {max_cycles} cycles on task "
                f"{task.id}; escalated with findings.",
                chain_id=req.chain_id, task_id=task.id, findings=findings)
            if chain and chain.state == "running":
                self._wake_hermes(req, f"Review exhausted on task {task.id} "
                                  f"after {max_cycles} cycles: {summary}")
            return
        # Fail inside budget: dispatcher re-delegates to Claude (single
        # writer applies fixes; Codex never edits). Only ever under this
        # Hermes-issued review task — workers do not wake each other.
        task.cycle += 1
        task.attempt += 1
        self.store.upsert_task(task)
        self._post("system", "card",
                   f"Codex verdict FAIL (cycle {task.cycle - 1}); re-delegating "
                   f"fix to Claude, cycle {task.cycle}/{max_cycles}.",
                   task_id=task.id, chain_id=req.chain_id, card="review_cycle",
                   findings=findings)
        self._queue.append(ActivationRequest(
            agent="claude", kind="fix", chain_id=req.chain_id,
            prompt=f"Fix Codex findings on task {task.id}: {findings}",
            envelope=task.envelope, task_id=task.id, cycle=task.cycle,
            attempt=task.attempt,
            idempotency_key=f"{self.room.id}:{task.id}:{task.cycle}:"
                            f"{task.attempt}:fix"))

    def _wake_hermes(self, req: ActivationRequest, prompt: str) -> None:
        if "hermes" in self._agent_failed:
            self._post("system", "system_note",
                       "Return-to-lead held: Hermes is failed; result is on "
                       "the board for recovery.", task_id=req.task_id,
                       chain_id=req.chain_id)
            return
        self._queue.append(ActivationRequest(
            agent="hermes", kind="return_to_lead", chain_id=req.chain_id,
            prompt=prompt, task_id=req.task_id, cycle=req.cycle,
            attempt=req.attempt,
            idempotency_key=f"{self.room.id}:{req.chain_id}:return:"
                            f"{req.task_id}:{req.cycle}:{req.attempt}:"
                            f"{uuid.uuid4().hex[:6]}"))

    # -- resume / stop / kill switch / recovery -------------------------------------
    async def resume(self, chain_id: str | None = None,
                     raised_soft: int | None = None,
                     raised_hard: int | None = None,
                     wait: bool = True) -> ChainRecord | None:
        """Dominic's explicit Resume. After a cap: new chain linked to the
        old, raised budget, pending work carried over. After a safeguard /
        needs-human pause: same chain unpaused. Never auto-raised."""
        chain = self._chain(chain_id) if chain_id else next(
            (c for c in reversed(list(self._chains.values()))
             if c.state == "paused"), None)
        if chain is None:
            return None
        if chain.pause_reason in ("soft_cap", "hard_cap"):
            soft = raised_soft if raised_soft is not None else chain.hard_limit
            hard = raised_hard if raised_hard is not None else max(
                chain.hard_limit + 8, soft)
            if hard < soft:
                raise ValueError("raised_hard must be >= raised_soft")
            new_chain = self._new_chain(soft=soft, hard=hard, parent=chain.id)
            for req in self._queue:
                if req.chain_id == chain.id:
                    req.chain_id = new_chain.id
                    if req.task_id:
                        task = self.store.get_task(req.task_id)
                        if task:
                            task.chain_id = new_chain.id
                            self.store.upsert_task(task)
            chain.state = "stopped"
            chain.pause_reason = "resumed_with_raised_budget"
            self._save_chain(chain)
            self._system_card(
                "resumed",
                f"Resumed with raised budget ({soft} soft / {hard} hard) as "
                f"new chain linked to {chain.id}.",
                chain_id=new_chain.id)
            chain = new_chain
        else:
            chain.state = "running"
            chain.pause_reason = ""
            self._save_chain(chain)
            self._system_card("resumed", "Chain resumed by Dominic.",
                              chain_id=chain.id)
        self._kick()
        if wait:
            await self.wait_idle()
        return chain

    async def stop(self, chain_id: str | None = None) -> None:
        """Stop one chain (or the active/latest): interrupt active run,
        cancel queued work. Same machinery as interruption, no queued
        activation afterwards (§2.5.2)."""
        chain = self._chain(chain_id) if chain_id else (
            self._chain(self._active.request.chain_id) if self._active
            else (list(self._chains.values())[-1] if self._chains else None))
        if self._active is not None and (
                chain is None or self._active.request.chain_id == chain.id):
            await self._interrupt_active("stop")
        if chain is not None:
            self._cancel_queued(chain_id=chain.id)
            chain.state = "stopped"
            self._save_chain(chain)
            self._system_card("stopped", "Chain stopped by Dominic.",
                              chain_id=chain.id)
        self._kick()

    async def kill_switch(self, mode: str, scope: str = "room",
                          scope_id: str = "") -> None:
        """Soft: no new turns, queues cleared, active run may finish but
        spawns no follow-ups. Hard: kill active now. Freeze: read-only —
        interrupt active, refuse writes/activations until cleared.
        Scoped global/room/agent/task/tool, fail-closed (§2.7)."""
        if scope == "room" and not scope_id:
            scope_id = self.room.id
        self.kill.engage(mode, scope, scope_id)
        self._system_card("kill_switch",
                          f"Kill switch {mode} engaged (scope {scope}"
                          f"{':' + scope_id if scope_id else ''}); queues cleared.")
        if scope == "agent":
            self._cancel_queued(agent=scope_id)
        elif scope == "task":
            self._cancel_queued(task_id=scope_id)
        elif scope in ("room", "global"):
            self._queue.clear()
            for task in self.board():
                if task.state in ("assigned",):
                    self._set_task_state(task, "cancelled",
                                         blocker=f"kill switch {mode}")
        active = self._active
        if active is not None and mode in ("hard", "freeze"):
            matches = (
                scope in ("room", "global")
                or (scope == "agent" and active.request.agent == scope_id)
                or (scope == "task" and active.request.task_id == scope_id))
            if matches:
                await self._interrupt_active(f"kill_switch_{mode}", kill=(mode == "hard"))
        if mode == "soft" and active is not None:
            # Follow-ups from the finishing activation are suppressed by
            # the kill check at dispatch; mark its chain stopped after.
            chain = self._chain(active.request.chain_id)
            if chain and scope in ("room", "global"):
                chain.state = "stopped"
                chain.pause_reason = "kill_switch_soft"
                self._save_chain(chain)
        self._kick()

    async def clear_kill_switch(self, scope: str = "room", scope_id: str = "",
                                wait: bool = False) -> None:
        if scope == "room" and not scope_id:
            scope_id = self.room.id
        self.kill.clear(scope, scope_id)
        self._system_card("kill_switch_cleared",
                          f"Kill switch cleared (scope {scope}"
                          f"{':' + scope_id if scope_id else ''}).")
        self._kick()
        if wait:
            await self.wait_idle()

    async def recover_agent(self, agent: str,
                            adapter: AgentAdapter | None = None,
                            wait: bool = True) -> None:
        """Replace/restart a failed agent (Hermes recovery §2.3.1: re-brief
        from board/digest is the adapter's job; dispatcher state was never
        lost). Unpauses chains held by that agent's failure."""
        if adapter is not None:
            self.adapters[agent] = adapter
        self._agent_failed.pop(agent, None)
        self.breaker.record_success(agent)
        for chain in self._chains.values():
            if chain.state == "paused" and chain.pause_reason == f"{agent}_failed":
                chain.state = "running"
                chain.pause_reason = ""
                self._save_chain(chain)
        self._system_card("agent_recovered",
                          f"{agent} recovered; coordination resumes from "
                          f"board state.")
        self._kick()
        if wait:
            await self.wait_idle()
