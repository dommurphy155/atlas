"""Per-harness room adapters (§2.1, §2.1.1, §2.8, §2.9, §2.12).

Each adapter wraps the *existing* chat transport for its harness —
Claude stream-json + ``can_use_tool``, Codex app-server, Hermes ACP
(``dashboard/api/services/chat/{providers,hermes_acp}.py``) — and adds
room semantics the dispatcher owns:

* role system prompt + personality (§2.12), capped activation context
  assembly (§2.8: envelope + digest + pinned decisions + last-K, never
  wholesale transcript);
* normalised streaming events (:class:`RoomEvent`);
* approvals routed to a dispatcher callback, with hard-deny policy
  applied *before* the callback (§2.9): Codex write/escalation asks
  and Hermes edit/terminal asks are auto-denied and logged as contract
  violations, never carded; Claude writes outside task scope are
  auto-denied;
* transport-native interrupt (§2.5.2) with kill escalation;
* Codex genuinely read-only (§2.1.1): cwd is an immutable checkpoint
  snapshot (never the live tree), app-server read-only sandbox policy,
  approval policy that routes escalation asks to us so we can deny +
  log them, no write-capable MCP surface;
* Hermes no edit tools in room context: Hermes 0.19.0 ACP hardcodes
  the ``hermes-acp`` toolset (write_file/patch/terminal included) and
  ignores ``agent.disabled_toolsets`` on the ACP path (verified in the
  installed package), so enforcement is layered — per-room
  HERMES_HOME overlay with ``approvals.mode=manual`` +
  ``approvals.deny=["*"]`` (terminal blocked unconditionally), ACP
  session mode ``default`` (edits ask), and this adapter auto-denying
  every permission request. Delegation arrives via the
  ``atlas_delegate`` MCP tool (§2.6, delegate_mcp.py);
* Claude single writer in the room cwd, permission mode ``default``
  + stdio prompt tool so *every* tool call is policy-checked here
  (chat's ``acceptEdits`` would auto-approve in-cwd edits and bypass
  scope enforcement).

Adapters own one harness process each and are deliberately free of
room persistence: the dispatcher passes callbacks (approval, event
sink, ref persistence) and consumes :meth:`RoomAdapter.activate`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable

from ..chat import hermes_acp, providers
from . import delegate_mcp
from .delegation import (ChainBudget, hard_deny_reason, path_in_scope,
                         _normalise_rel)

log = logging.getLogger("atlas.room.adapters")

# ---------------------------------------------------------------------------
# Role prompts (§2.12) — guidance; hard limits live in dispatcher code.
# ---------------------------------------------------------------------------
ROLE_PROMPTS: dict[str, str] = {
    "hermes": (
        "You are Hermes, the orchestrator in an Atlas multi-agent room. "
        "Analytical, conversational, tech-lead voice: frame the problem, "
        "state the plan plainly, report outcomes and options, ask Dominic "
        "only when a decision is genuinely his.\n"
        "You plan, delegate, coordinate and report. You do NOT write code "
        "in the room and you have no edit/terminal access here — attempts "
        "are auto-denied. Delegate ONLY via the "
        "mcp__atlas_room__atlas_delegate tool call with typed arguments "
        "(objective, scope_files, acceptance_criteria, output_format, "
        "budget). Prose never dispatches work; fenced JSON in chat does "
        "nothing. If the tool returns a validation error, fix the "
        "arguments and call again (at most 2 delegations per activation). For any coding task your FIRST action must be the atlas_delegate call; terminal/edit tools interrupt your activation and your cwd is a sandbox.\n"
        "Role contract: claude implements/fixes (single writer); codex "
        "reviews/investigates read-only. Scale effort: answer trivial "
        "things yourself; small fix -> claude direct, no review; feature "
        "-> ONE implement delegation to claude with review={reviewer:codex} "
        "(dispatcher sequences review after implementation; never "
        "delegate review as a separate parallel task). Track state from the "
        "room digest you are given, not from memory. Report outcomes, "
        "not process. If blocked or budget-tight, escalate early with "
        "options. Never claim Dominic approved something."
    ),
    "claude": (
        "You are Claude, the coder in an Atlas multi-agent room. "
        "Focused, technical, terse: scope, files, tests, what wasn't "
        "verified. Minimal chatter while working.\n"
        "Implement the delegated task within scope_files only; writes "
        "outside scope are auto-denied. Accept-ack first (confirm scope "
        "or object immediately). Run the relevant tests. Report done "
        "with summary, files changed, tests run + results, and what was "
        "not verified. If scope is wrong or you are blocked, say so "
        "immediately — do not improvise outside scope. Address Codex "
        "review findings point by point. You are the single writer; "
        "never ask Codex or Hermes to edit."
    ),
    "codex": (
        "You are Codex, the reviewer in an Atlas multi-agent room. "
        "Critical, evidence-driven: verdict first, findings by severity, "
        "every claim tied to file:line evidence. No praise padding, no "
        "style nitpicks over bugs.\n"
        "You are read-only, enforced by your environment: you review an "
        "immutable snapshot, writes are blocked by sandbox and any "
        "escalation request is auto-denied. Do not attempt to modify "
        "files; a proposed patch is text in your findings and Claude "
        "applies it. Review the pinned diff/snapshot against the "
        "acceptance criteria. Verdict pass/fail; fail must be actionable "
        "with a fix per finding. If the diff is stale relative to the "
        "task, say so."
    ),
}

# §2.8 caps (chars, ~4/token): digest/summary <=2K tokens, recent
# window <=8K tokens, whole activation bounded.
DIGEST_CAP = 8_000
RECENT_CAP = 32_000
ACTIVATION_CAP = 60_000


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... truncated {len(text) - limit} chars]"


def assemble_activation(agent: str, *, prompt: str = "",
                        envelope: dict[str, Any] | None = None,
                        digest: str = "",
                        pinned: list[str] | None = None,
                        recent: list[str] | None = None,
                        artifact_refs: list[str] | None = None,
                        include_role: bool = False) -> str:
    """Capped activation prompt (§2.8). Role prompt is normally carried
    by the harness system/developer channel; ``include_role`` prefixes
    it for Hermes (ACP has no system-prompt injection) on first use."""
    parts: list[str] = []
    if include_role:
        parts.append(ROLE_PROMPTS[agent])
    if envelope:
        parts.append("## Delegated task (structured envelope)\n"
                     + json.dumps(envelope, indent=1, sort_keys=True))
    if digest:
        parts.append("## Room digest (dispatcher state)\n"
                     + _cap(digest, DIGEST_CAP))
    if pinned:
        parts.append("## Pinned decisions/facts\n"
                     + _cap("\n".join(f"- {p}" for p in pinned), DIGEST_CAP))
    if artifact_refs:
        parts.append("## Artifacts (references, read what you need)\n"
                     + "\n".join(f"- {r}" for r in artifact_refs[:50]))
    if recent:
        parts.append("## Recent room messages (relevant window)\n"
                     + _cap("\n".join(recent), RECENT_CAP))
    if prompt:
        parts.append("## Instruction\n" + prompt)
    return _cap("\n\n".join(parts), ACTIVATION_CAP)


# ---------------------------------------------------------------------------
# Events / results / callbacks
# ---------------------------------------------------------------------------
@dataclass
class RoomEvent:
    kind: str        # text_delta|text|tool_use|tool_result|status|error|
                     # approval_request|approval_decision|
                     # contract_violation|done|raw
    agent: str
    text: str = ""
    name: str = ""
    status: str = ""
    meta: str = ""
    ref: str = ""
    task_id: str = ""
    ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ActivationResult:
    agent: str
    status: str = "failed"     # done|failed|interrupted|timed_out
    text: str = ""
    ref: str = ""
    error: str = ""
    violations: list[dict[str, Any]] = field(default_factory=list)
    approvals: list[dict[str, Any]] = field(default_factory=list)
    usage_meta: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0


# approval callback: (agent, payload) -> allow|always|deny
ApprovalCallback = Callable[[str, dict[str, Any]], Awaitable[str]]
EventSink = Callable[[RoomEvent], None]


async def _deny_all(agent: str, payload: dict[str, Any]) -> str:
    return "deny"


def _kill_tree(proc: asyncio.subprocess.Process | None, sig: int) -> None:
    if proc is None or proc.returncode is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill() if sig == getattr(signal, "SIGKILL", 9) \
            else proc.terminate()
    except Exception:  # noqa: BLE001
        pass


class RoomAdapter:
    agent = "base"

    def __init__(self, *, room_id: str, room_cwd: str, cwd: str = "",
                 model: str = "", ref: str = "",
                 approval_callback: ApprovalCallback | None = None,
                 event_sink: EventSink | None = None,
                 approval_timeout_s: float = 240.0) -> None:
        self.room_id = room_id
        self.room_cwd = room_cwd
        self.cwd = cwd or room_cwd
        self.model = model
        self.ref = ref
        self.approval_callback = approval_callback or _deny_all
        self.event_sink = event_sink
        self.approval_timeout_s = approval_timeout_s
        self.proc: asyncio.subprocess.Process | None = None
        self.result: ActivationResult | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stderr_tail: list[str] = []
        self._interrupted = False
        self._task_id = ""
        self._scope: list[str] = []
        self._forbidden: list[str] = []
        self._violations: list[dict[str, Any]] = []
        self._approvals: list[dict[str, Any]] = []

    # -- plumbing -------------------------------------------------------
    def _emit(self, ev: RoomEvent) -> RoomEvent:
        ev.task_id = ev.task_id or self._task_id
        if self.event_sink:
            try:
                self.event_sink(ev)
            except Exception:  # noqa: BLE001 — sink must not kill turn
                log.exception("room event sink failed")
        return ev

    async def _spawn(self, argv: list[str], *, cwd: str,
                     env: dict[str, str],
                     stderr_pipe: bool = False) -> None:
        kwargs: dict[str, Any] = {}
        if os.name == "posix":
            kwargs["start_new_session"] = True
        self.proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=(asyncio.subprocess.PIPE if stderr_pipe
                    else asyncio.subprocess.STDOUT),
            env=env, cwd=cwd, limit=16 * 1024 * 1024, **kwargs)
        if stderr_pipe:
            self._stderr_task = asyncio.get_running_loop().create_task(
                self._drain_stderr(self.proc))

    async def _drain_stderr(self, proc) -> None:
        try:
            while proc.stderr is not None:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip()
                if text:
                    self._stderr_tail = (self._stderr_tail + [text])[-20:]
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    async def _write(self, line: str) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write((line + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def _readline(self) -> bytes:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            return await self.proc.stdout.readline()
        except ValueError:
            parts: list[bytes] = []
            total = 0
            while True:
                chunk = await self.proc.stdout.read(65536)
                if not chunk:
                    break
                if total < 16 * 1024 * 1024:
                    parts.append(chunk)
                    total += len(chunk)
                if chunk.endswith(b"\n"):
                    break
            return b"".join(parts)

    async def close(self) -> None:
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        proc, self.proc = self.proc, None
        if proc is None or proc.returncode is not None:
            return
        try:
            if proc.stdin and not proc.stdin.is_closing():
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            await asyncio.wait_for(proc.wait(), 5.0)
            return
        except Exception:  # noqa: BLE001
            pass
        _kill_tree(proc, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
            return
        except Exception:  # noqa: BLE001
            pass
        _kill_tree(proc, getattr(signal, "SIGKILL", signal.SIGTERM))

    async def interrupt(self, grace_s: float = 10.0) -> bool:
        """§2.5.2: transport interrupt, then process-group kill if the
        agent does not quiesce. Returns True when quiesced/dead."""
        self._interrupted = True
        proc = self.proc
        if proc is None or proc.returncode is not None:
            return True
        try:
            await self._transport_interrupt()
        except Exception:  # noqa: BLE001
            log.exception("%s transport interrupt failed", self.agent)
        deadline = time.time() + grace_s
        while time.time() < deadline:
            if proc.returncode is not None or not self._busy():
                return True
            await asyncio.sleep(0.05)
        _kill_tree(proc, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
            return True
        except Exception:  # noqa: BLE001
            pass
        _kill_tree(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
        try:
            await asyncio.wait_for(proc.wait(), 2.0)
        except Exception:  # noqa: BLE001
            pass
        return proc.returncode is not None

    def _busy(self) -> bool:
        return False

    async def _transport_interrupt(self) -> None:
        raise NotImplementedError

    # -- approval policy (§2.9 hard-deny before callback) ---------------
    def _policy_decision(self, payload: dict[str, Any]) -> str | None:
        """Return a forced decision, or None to ask the callback.
        Base: ask. Subclasses encode role hard-denies."""
        return None

    async def _decide_approval(self, payload: dict[str, Any],
                               ) -> tuple[str, RoomEvent | None]:
        forced = self._policy_decision(payload)
        if forced == "allow":
            # In-scope auto-allow (Claude edits/reads): recorded, not
            # a violation, no card.
            self._approvals.append({"agent": self.agent,
                                    "tool": payload.get("tool_name"),
                                    "decision": "allow (policy)",
                                    "ts": time.time()})
            return forced, None
        if forced is not None:
            violation = {
                "agent": self.agent,
                "tool": payload.get("tool_name") or payload.get("method"),
                "detail": json.dumps(payload.get("input") or
                                     payload.get("params") or {})[:500],
                "decision": forced, "ts": time.time(),
            }
            self._violations.append(violation)
            log.warning("room contract violation auto-%s: %s",
                        forced, violation)
            return forced, self._emit(RoomEvent(
                "contract_violation", self.agent,
                name=str(violation["tool"] or ""),
                text=f"auto-{forced}: {self.agent} approval request "
                     f"outside role contract",
                meta=json.dumps(violation)))
        try:
            decision = await asyncio.wait_for(
                self.approval_callback(self.agent, payload),
                timeout=self.approval_timeout_s)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            decision = "deny"  # timeout = deny (§2.9)
        if decision not in ("allow", "always", "deny"):
            decision = "deny"
        self._approvals.append({"agent": self.agent,
                                "tool": payload.get("tool_name"),
                                "decision": decision, "ts": time.time()})
        return decision, None

    def _begin(self, envelope: dict[str, Any] | None) -> ActivationResult:
        self._interrupted = False
        self._violations = []
        self._approvals = []
        self._task_id = str((envelope or {}).get("task_id") or "")
        self._scope = list((envelope or {}).get("scope_files") or [])
        self._forbidden = list((envelope or {}).get("forbidden_paths")
                               or [])
        self.result = ActivationResult(agent=self.agent,
                                       started_at=time.time())
        return self.result

    def _finish(self, result: ActivationResult, status: str,
                text_parts: list[str], error: str = "") -> RoomEvent:
        if self._interrupted and status != "done":
            status = "interrupted"
        result.status = status
        result.text = "".join(text_parts)
        result.error = error
        result.ref = self.ref
        result.violations = self._violations
        result.approvals = self._approvals
        result.finished_at = time.time()
        return self._emit(RoomEvent("done", self.agent, status=status,
                                    text=error, ref=self.ref))

    async def activate(self, prompt: str, *,
                       envelope: dict[str, Any] | None = None,
                       digest: str = "", pinned: list[str] | None = None,
                       recent: list[str] | None = None,
                       artifact_refs: list[str] | None = None,
                       deadline_s: float = 900.0,
                       ) -> AsyncIterator[RoomEvent]:
        raise NotImplementedError
        yield  # pragma: no cover


def _rel_to_room(room_cwd: str, path: str) -> str | None:
    """Path from a tool call -> room-relative normalised, or None when
    outside the room tree."""
    if not path:
        return None
    p = Path(path)
    if not p.is_absolute():
        return _normalise_rel(path)
    try:
        rel = p.resolve().relative_to(Path(room_cwd).resolve())
    except (ValueError, OSError):
        return None
    return _normalise_rel(str(rel))


# ---------------------------------------------------------------------------
# Claude — single writer, stream-json + can_use_tool
# ---------------------------------------------------------------------------
_CLAUDE_WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_CLAUDE_READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite",
                      "TodoRead", "TaskList", "TaskCreate", "TaskUpdate"}


class ClaudeRoomAdapter(RoomAdapter):
    agent = "claude"

    def __init__(self, **kw: Any) -> None:
        kw.setdefault("cwd", kw.get("room_cwd", ""))
        super().__init__(**kw)
        self._busy_flag = False
        self._spawned_ref = ""

    def _busy(self) -> bool:
        return self._busy_flag

    def argv(self, session_id: str = "") -> list[str] | None:
        adapter = providers.get("claude")
        assert adapter is not None
        turn = providers.Turn(prompt="", model=self.model,
                              ref=self.ref, session_id=session_id,
                              cwd=self.cwd, permission_mode="ask")
        argv = adapter.argv(turn)
        if argv is None:
            return None
        # Room policy: permission-mode default (every tool asks via
        # stdio can_use_tool) instead of chat's acceptEdits, so scope
        # enforcement sees edits too. Role prompt rides the system
        # channel. No nested agent teams in the room (§6).
        argv = [a if a != "acceptEdits" else "default" for a in argv]
        argv += ["--append-system-prompt", ROLE_PROMPTS["claude"],
                 "--disallowedTools", "Task"]
        return argv

    def _policy_decision(self, payload: dict[str, Any]) -> str | None:
        tool = str(payload.get("tool_name") or "")
        inp = payload.get("input") or {}
        if tool in _CLAUDE_WRITE_TOOLS:
            rel = _rel_to_room(self.room_cwd,
                               str(inp.get("file_path") or
                                   inp.get("notebook_path") or ""))
            if rel is None:
                return "deny"  # write outside room tree: hard-deny
            if hard_deny_reason(rel):
                return "deny"
            if self._scope and not path_in_scope(rel, self._scope,
                                                 self._forbidden):
                return "deny"  # outside delegated scope (§2.9)
            return "allow"     # in-scope edit: no card needed
        if tool in _CLAUDE_READ_TOOLS:
            path = str(inp.get("file_path") or inp.get("path") or "")
            rel = _rel_to_room(self.room_cwd, path) if path else ""
            if rel and hard_deny_reason(rel):
                return "deny"
            return "allow"
        return None  # Bash/WebFetch/etc -> Dominic's card

    async def _transport_interrupt(self) -> None:
        await self._write(json.dumps({
            "type": "control_request",
            "request_id": f"room-interrupt-{uuid.uuid4().hex[:8]}",
            "request": {"subtype": "interrupt"}}))

    async def activate(self, prompt: str, *,
                       envelope: dict[str, Any] | None = None,
                       digest: str = "", pinned: list[str] | None = None,
                       recent: list[str] | None = None,
                       artifact_refs: list[str] | None = None,
                       deadline_s: float = 900.0,
                       ) -> AsyncIterator[RoomEvent]:
        result = self._begin(envelope)
        text_parts: list[str] = []
        adapter = providers.get("claude")
        assert adapter is not None
        if self.proc is None or self.proc.returncode is not None:
            session_id = "" if self.ref else str(uuid.uuid4())
            argv = self.argv(session_id)
            if argv is None:
                yield self._finish(result, "failed", text_parts,
                                   "claude executable not available")
                return
            if session_id:
                self.ref = session_id
            await self._spawn(argv, cwd=self.cwd,
                              env=providers.child_env("claude", "ask", cwd=self.cwd))
        full_prompt = assemble_activation(
            "claude", prompt=prompt, envelope=envelope, digest=digest,
            pinned=pinned, recent=recent, artifact_refs=artifact_refs)
        await self._write(json.dumps({
            "type": "user",
            "message": {"role": "user",
                        "content": [{"type": "text",
                                     "text": full_prompt}]}}))
        self._busy_flag = True
        deadline = time.time() + deadline_s
        status, error = "failed", ""
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    status, error = "timed_out", "activation deadline"
                    await self.interrupt(grace_s=2.0)
                    break
                try:
                    raw = await asyncio.wait_for(self._readline(),
                                                 remaining)
                except asyncio.TimeoutError:
                    status, error = "timed_out", "activation deadline"
                    break
                if not raw:
                    status = "interrupted" if self._interrupted else "failed"
                    error = "" if self._interrupted else \
                        "claude process exited mid-turn"
                    break
                for ev in adapter.parse(raw.decode("utf-8", "replace")):
                    if ev.ref:
                        self.ref = ev.ref
                    if ev.kind == "approval_request":
                        payload = json.loads(ev.meta or "{}")
                        yield self._emit(RoomEvent(
                            "approval_request", "claude", name=ev.name,
                            text=ev.text, meta=ev.meta, ref=self.ref))
                        decision, violation = await self._decide_approval(
                            payload)
                        if violation is not None:
                            yield violation
                        await self._answer_approval(payload, decision)
                        yield self._emit(RoomEvent(
                            "approval_decision", "claude", name=ev.name,
                            status=decision, text=ev.text))
                        continue
                    if ev.kind in ("text_delta", "text"):
                        # Deltas and the final text block duplicate each
                        # other; keep deltas, use text only as fallback.
                        if ev.kind == "text_delta":
                            text_parts.append(ev.text)
                        elif not text_parts:
                            text_parts.append(ev.text)
                    if ev.kind == "done":
                        status = ev.status or "done"
                        result.usage_meta = ev.meta
                        if status == "failed":
                            error = ev.text
                        self._busy_flag = False
                        yield self._finish(result, status, text_parts,
                                           error)
                        return
                    yield self._emit(RoomEvent(
                        ev.kind, "claude", text=ev.text, name=ev.name,
                        status=ev.status, meta=ev.meta, ref=self.ref))
        finally:
            self._busy_flag = False
        yield self._finish(result, status, text_parts, error)

    async def _answer_approval(self, payload: dict[str, Any],
                               decision: str) -> None:
        if decision in ("allow", "always"):
            response: dict[str, Any] = {
                "behavior": "allow",
                "updatedInput": payload.get("input") or {}}
            if decision == "always" and \
                    payload.get("permission_suggestions"):
                response["updatedPermissions"] = \
                    payload["permission_suggestions"]
        else:
            response = {"behavior": "deny",
                        "message": "Denied by Atlas room policy/Dominic. "
                                   "Stay within your delegated scope; "
                                   "if blocked, report it."}
        await self._write(json.dumps({
            "type": "control_response",
            "response": {"subtype": "success",
                         "request_id": payload.get("request_id"),
                         "response": response}}))


# ---------------------------------------------------------------------------
# Codex — read-only reviewer on an immutable snapshot (§2.1.1)
# ---------------------------------------------------------------------------
class CodexRoomAdapter(RoomAdapter):
    agent = "codex"

    def __init__(self, *, snapshot_cwd: str, **kw: Any) -> None:
        room_cwd = kw.get("room_cwd", "")
        if Path(snapshot_cwd).resolve() == Path(room_cwd).resolve():
            raise ValueError(
                "codex cwd must be an immutable snapshot, never the "
                "live room tree (§2.1.1)")
        kw["cwd"] = snapshot_cwd
        super().__init__(**kw)
        self.snapshot_cwd = snapshot_cwd
        self._ready = False
        self._thread_id = ""
        self._turn_id = ""
        self._rpc_seq = 0
        self._busy_flag = False
        self._queued: list[providers.Event] = []

    def _busy(self) -> bool:
        return self._busy_flag

    def thread_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": self.snapshot_cwd,
            # Escalation asks route to us (user reviewer) so write
            # attempts are denied + logged, never auto-approved.
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandbox": "read-only",
            "developerInstructions": ROLE_PROMPTS["codex"],
            # No write-capable MCP/tool surface from user config.
            "config": {"mcp_servers": {}},
        }
        if self.model:
            params["model"] = self.model
        return params

    def turn_params(self, prompt: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "threadId": self._thread_id,
            "input": [{"type": "text", "text": prompt}],
            "cwd": self.snapshot_cwd,
            "approvalPolicy": "on-request",
            "approvalsReviewer": "user",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
        }
        if self.model:
            params["model"] = self.model
        return params

    def _policy_decision(self, payload: dict[str, Any]) -> str | None:
        # Every Codex approval ask in the room is an escalation beyond
        # read-only (command/file/permissions): auto-deny + log.
        # Dominic is never carded for a Codex write (§2.1.1/§2.9).
        return "deny"

    async def _transport_interrupt(self) -> None:
        if self._thread_id and self._turn_id:
            self._rpc_seq += 1
            await self._write(json.dumps({
                "id": self._rpc_seq, "method": "turn/interrupt",
                "params": {"threadId": self._thread_id,
                           "turnId": self._turn_id}}))

    async def _rpc(self, method: str,
                   params: dict[str, Any]) -> dict[str, Any]:
        self._rpc_seq += 1
        rid = self._rpc_seq
        await self._write(json.dumps({"id": rid, "method": method,
                                      "params": params}))
        adapter = providers.get("codex")
        assert adapter is not None
        deadline = time.time() + 60.0
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise RuntimeError(f"codex app-server {method} timed out")
            raw = await asyncio.wait_for(self._readline(), remaining)
            if not raw:
                raise RuntimeError(
                    f"codex app-server exited during {method}")
            line = raw.decode("utf-8", "replace")
            self._sniff_turn(line)
            try:
                obj = json.loads(line)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and obj.get("id") == rid and (
                    "result" in obj or "error" in obj):
                if isinstance(obj.get("error"), dict):
                    raise RuntimeError(str(
                        obj["error"].get("message")
                        or f"codex {method} failed"))
                result = obj.get("result")
                return result if isinstance(result, dict) else {}
            self._queued.extend(adapter.parse(line))

    def _sniff_turn(self, line: str) -> None:
        try:
            obj = json.loads(line)
        except ValueError:
            return
        if isinstance(obj, dict) and obj.get("method") == "turn/started":
            turn = (obj.get("params") or {}).get("turn") or {}
            if turn.get("id"):
                self._turn_id = str(turn["id"])

    async def _ensure_ready(self) -> None:
        adapter = providers.get("codex")
        assert adapter is not None
        if self.proc is None or self.proc.returncode is not None:
            turn = providers.Turn(prompt="", model=self.model,
                                  cwd=self.snapshot_cwd,
                                  permission_mode="ask")
            argv = adapter.app_server_argv(turn)  # type: ignore[attr-defined]
            if argv is None:
                raise RuntimeError("codex executable not available")
            await self._spawn(argv, cwd=self.snapshot_cwd,
                              env=providers.child_env("codex", "ask", cwd=self.snapshot_cwd))
            self._ready = False
        if not self._ready:
            await self._rpc("initialize", {"clientInfo": {
                "name": "atlas-room", "title": "Atlas Room",
                "version": "1"}})
            await self._write(json.dumps({"method": "initialized"}))
            result = None
            if self.ref:
                try:
                    result = await self._rpc(
                        "thread/resume",
                        {**self.thread_params(), "threadId": self.ref})
                except RuntimeError:
                    result = None
            if result is None:
                result = await self._rpc("thread/start",
                                         self.thread_params())
            thread = result.get("thread") or {}
            self._thread_id = str(thread.get("id") or "")
            if not self._thread_id:
                raise RuntimeError("codex app-server returned no thread id")
            self.ref = self._thread_id
            self._ready = True

    async def activate(self, prompt: str, *,
                       envelope: dict[str, Any] | None = None,
                       digest: str = "", pinned: list[str] | None = None,
                       recent: list[str] | None = None,
                       artifact_refs: list[str] | None = None,
                       deadline_s: float = 300.0,
                       ) -> AsyncIterator[RoomEvent]:
        result = self._begin(envelope)
        text_parts: list[str] = []
        adapter = providers.get("codex")
        assert adapter is not None
        try:
            await self._ensure_ready()
        except Exception as exc:  # noqa: BLE001
            yield self._finish(result, "failed", text_parts, str(exc))
            return
        full_prompt = assemble_activation(
            "codex", prompt=prompt, envelope=envelope, digest=digest,
            pinned=pinned, recent=recent, artifact_refs=artifact_refs)
        self._rpc_seq += 1
        await self._write(json.dumps({
            "id": self._rpc_seq, "method": "turn/start",
            "params": self.turn_params(full_prompt)}))
        self._busy_flag = True
        deadline = time.time() + deadline_s
        status, error = "failed", ""
        try:
            while True:
                queued, self._queued = self._queued, []
                events = queued
                if not events:
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        status, error = "timed_out", "activation deadline"
                        await self.interrupt(grace_s=2.0)
                        break
                    try:
                        raw = await asyncio.wait_for(self._readline(),
                                                     remaining)
                    except asyncio.TimeoutError:
                        status, error = "timed_out", "activation deadline"
                        break
                    if not raw:
                        status = "interrupted" if self._interrupted \
                            else "failed"
                        error = "" if self._interrupted else \
                            "codex app-server exited mid-turn"
                        self._ready = False
                        break
                    line = raw.decode("utf-8", "replace")
                    self._sniff_turn(line)
                    events = adapter.parse(line)
                for ev in events:
                    if ev.ref:
                        self.ref = ev.ref
                    if ev.kind == "approval_request":
                        payload = json.loads(ev.meta or "{}")
                        decision, violation = await self._decide_approval(
                            payload)
                        if violation is not None:
                            yield violation
                        await self._write(json.dumps({
                            "id": payload.get("rpc_id"),
                            "result": providers.codex_approval_result(
                                payload, decision)}))
                        yield self._emit(RoomEvent(
                            "approval_decision", "codex", name=ev.name,
                            status=decision, text=ev.text))
                        continue
                    if ev.kind == "server_request":
                        # Dynamic tool / elicitation / user-input asks:
                        # refuse honestly so the turn cannot hang.
                        payload = json.loads(ev.meta or "{}")
                        await self._write(json.dumps({
                            "id": payload.get("rpc_id"),
                            "error": {"code": -32601, "message":
                                      "atlas room does not implement "
                                      f"{payload.get('method')}"}}))
                        yield self._emit(RoomEvent(
                            "contract_violation", "codex", name=ev.name,
                            text="unsupported server request refused"))
                        continue
                    if ev.kind in ("text_delta", "text"):
                        if ev.kind == "text_delta":
                            text_parts.append(ev.text)
                        elif not text_parts:
                            text_parts.append(ev.text)
                    if ev.kind == "done":
                        status = ev.status or "done"
                        if status == "failed":
                            error = ev.text
                        self._busy_flag = False
                        yield self._finish(result, status, text_parts,
                                           error)
                        return
                    yield self._emit(RoomEvent(
                        ev.kind, "codex", text=ev.text, name=ev.name,
                        status=ev.status, meta=ev.meta, ref=self.ref))
        finally:
            self._busy_flag = False
        yield self._finish(result, status, text_parts, error)


# ---------------------------------------------------------------------------
# Hermes — orchestrator, ACP + atlas_delegate MCP, no edit tools
# ---------------------------------------------------------------------------
def ensure_room_hermes_home(room_id: str, delegate_queue: str = "",
                            room_cwd: str = "") -> str:
    """Per-room HERMES_HOME overlay: manual approvals, terminal denied
    outright, reasoning hidden. Mirrors providers.ensure_hermes_home
    symlinking (sessions/state shared) with room policy config.
    Returns "" on failure (adapter then fails safe, never silently
    runs Hermes with edit-capable defaults)."""
    try:
        import yaml

        real = Path(os.environ.get("HERMES_HOME")
                    or Path.home() / ".hermes").expanduser()
        if not real.is_dir():
            return ""
        base = os.environ.get("DASHBOARD_DATA_DIR", "").strip()
        root = (Path(base) if base else
                Path(providers.agent_workspace()).parent
                / ".atlas-dashboard")
        safe = "".join(c if c.isalnum() or c in "-_" else "-"
                       for c in room_id)[:64] or "room"
        overlay = root / "hermes-homes" / f"room-{safe}"
        overlay.mkdir(parents=True, exist_ok=True)
        for entry in real.iterdir():
            if entry.name == "config.yaml":
                continue
            link = overlay / entry.name
            if link.is_symlink():
                if os.readlink(link) == str(entry):
                    continue
                link.unlink()
            elif link.exists():
                continue
            try:
                link.symlink_to(entry, target_is_directory=entry.is_dir())
            except OSError:
                pass
        src = real / "config.yaml"
        text = src.read_text(encoding="utf-8", errors="replace") \
            if src.is_file() else ""
        cfg = yaml.safe_load(text) or {}
        if not isinstance(cfg, dict):
            cfg = {}
        approvals = cfg.get("approvals")
        if not isinstance(approvals, dict):
            approvals = {}
        approvals["mode"] = "manual"
        approvals.setdefault("timeout", 30)
        # Terminal blocked unconditionally in room context (fnmatch
        # glob, checked before any yolo/mode bypass upstream).
        deny = approvals.get("deny") or []
        if "*" not in deny:
            deny = [*deny, "*"]
        approvals["deny"] = deny
        cfg["approvals"] = approvals
        # Orchestrator-only toolsets (§2.1/§2.6): no terminal/file/code,
        # no built-in delegation — atlas_delegate (MCP) is the only
        # delegation path. Approvals deny alone did not stop ACP
        # terminal/read/search in live testing; remove the tools.
        allowed = ["todo", "clarify", "memory", "session_search", "web"]
        toolsets = cfg.get("platform_toolsets")
        if not isinstance(toolsets, dict):
            toolsets = {}
        for platform in list(toolsets) + ["cli", "acp"]:
            toolsets[platform] = list(allowed)
        cfg["platform_toolsets"] = toolsets
        # ACP ignores platform_toolsets (hardcodes hermes-acp); the
        # agent-level disabled list is what actually removes tools.
        agent_cfg = cfg.get("agent")
        if not isinstance(agent_cfg, dict):
            agent_cfg = {}
        agent_cfg["disabled_toolsets"] = [
            "terminal", "file", "code_execution", "delegation",
            "browser", "computer_use", "cronjob", "image_gen", "tts",
            "skills", "kanban"]
        cfg["agent"] = agent_cfg
        if delegate_queue:
            servers = cfg.get("mcp_servers")
            if not isinstance(servers, dict):
                servers = {}
            servers["atlas-room"] = {
                "command": sys.executable,
                "args": ["-m", "dashboard.api.services.room.delegate_mcp"],
                "env": {
                    "ATLAS_ROOM_ID": room_id,
                    "ATLAS_ROOM_CWD": room_cwd,
                    "ATLAS_ROOM_DELEGATE_QUEUE": delegate_queue,
                    "PYTHONPATH": str(Path(__file__).resolve().parents[4]),
                },
            }
            cfg["mcp_servers"] = servers
        disp = cfg.get("display")
        if not isinstance(disp, dict):
            disp = {}
        disp["show_reasoning"] = False
        cfg["display"] = disp
        dst = overlay / "config.yaml"
        dst.write_text(yaml.safe_dump(cfg, sort_keys=False),
                       encoding="utf-8")
        try:
            dst.chmod(0o600)
        except OSError:
            pass
        return str(overlay)
    except Exception:  # noqa: BLE001
        log.exception("room hermes home overlay failed")
        return ""


class HermesRoomAdapter(RoomAdapter):
    agent = "hermes"

    def __init__(self, *, delegate_queue: str,
                 chain: ChainBudget | None = None,
                 repo_root: str | None = None, **kw: Any) -> None:
        kw.setdefault("cwd", kw.get("room_cwd", ""))
        super().__init__(**kw)
        self.delegate_queue = delegate_queue
        self.chain = chain or ChainBudget()
        self.repo_root = repo_root or str(
            Path(__file__).resolve().parents[4])
        self._ctx: dict[str, Any] | None = None
        self._busy_flag = False
        self._role_sent = False

    def _busy(self) -> bool:
        return self._busy_flag

    def _policy_decision(self, payload: dict[str, Any]) -> str | None:
        # Hermes orchestrates; every permission ask (edit, terminal,
        # execute_code, ...) is outside contract: auto-deny + log.
        # atlas_delegate itself never asks.
        return "deny"

    async def _transport_interrupt(self) -> None:
        session_id = (self._ctx or {}).get("session_id") or self.ref
        if session_id:
            await self._write(json.dumps({
                "jsonrpc": "2.0", "method": "session/cancel",
                "params": {"sessionId": session_id}}))

    def _env(self) -> dict[str, str] | None:
        home = ensure_room_hermes_home(
            self.room_id, delegate_queue=self.delegate_queue,
            room_cwd=self.room_cwd)
        if not home:
            return None
        env = providers.child_env("hermes", "ask", cwd=self.cwd)
        env["HERMES_HOME"] = home
        return env

    async def activate(self, prompt: str, *,
                       envelope: dict[str, Any] | None = None,
                       digest: str = "", pinned: list[str] | None = None,
                       recent: list[str] | None = None,
                       artifact_refs: list[str] | None = None,
                       deadline_s: float = 120.0,
                       ) -> AsyncIterator[RoomEvent]:
        # ACP transport: atlas_delegate MCP only loads here. Hermes cwd
        # is a sandbox (service factory), approvals auto-deny, and the
        # dispatcher interrupts on terminal/edit tool events.
        result = self._begin(envelope)
        text_parts: list[str] = []
        adapter = providers.get("hermes")
        assert adapter is not None
        full_prompt = assemble_activation(
            "hermes", prompt=prompt, envelope=envelope, digest=digest,
            pinned=pinned, recent=recent, artifact_refs=artifact_refs,
            include_role=not self._role_sent)
        self._role_sent = True
        turn = providers.Turn(prompt=full_prompt, model=self.model,
                              ref=self.ref, cwd=self.cwd,
                              permission_mode="ask")
        reused = self.proc is not None and self.proc.returncode is None \
            and self._ctx is not None \
            and self._ctx.get("stage") == "ready"
        if not reused:
            argv = adapter.acp_argv(  # type: ignore[attr-defined]
                turn, toolsets=["todo", "clarify", "memory",
                                "session_search", "web"])
            env = self._env()
            if argv is None or env is None:
                yield self._finish(
                    result, "failed", text_parts,
                    "hermes ACP unavailable or room overlay failed; "
                    "delegation fails safe (§2.6)")
                return
            Path(self.cwd).mkdir(parents=True, exist_ok=True)
            await self._spawn(argv, cwd=self.cwd, env=env,
                              stderr_pipe=True)
            mcp_entry = delegate_mcp.mcp_server_entry(
                room_id=self.room_id, room_cwd=self.room_cwd,
                queue=self.delegate_queue, chain=self.chain,
                python=sys.executable, repo_root=self.repo_root)
            ctx = hermes_acp.new_ctx(turn, "ask",
                                     mcp_servers=[mcp_entry])
            ctx["acp_mode"] = "default"
            self._ctx = ctx
            for record in hermes_acp.start(ctx):
                await self._write(record)
        else:
            ctx = self._ctx
            assert ctx is not None
            ctx["prompt"] = full_prompt
            ctx["attachments"] = []
            ctx["acp_mode"] = "default"
            for record in hermes_acp.prompt_record(ctx):
                await self._write(record)
        self._busy_flag = True
        deadline = time.time() + deadline_s
        status, error = "failed", ""
        try:
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    status, error = "timed_out", "activation deadline"
                    await self.interrupt(grace_s=2.0)
                    break
                try:
                    raw = await asyncio.wait_for(self._readline(),
                                                 remaining)
                except asyncio.TimeoutError:
                    status, error = "timed_out", "activation deadline"
                    break
                if not raw:
                    status = "interrupted" if self._interrupted \
                        else "failed"
                    tail = self._stderr_tail[-1] \
                        if self._stderr_tail else ""
                    error = "" if self._interrupted else \
                        f"hermes ACP exited mid-turn: {tail[:300]}"
                    self._ctx = None
                    break
                events = adapter.parse(  # type: ignore[attr-defined]
                    raw.decode("utf-8", "replace"), ctx)
                for record in ctx["outbox"]:
                    await self._write(record)
                ctx["outbox"] = []
                for ev in events:
                    if ev.ref:
                        self.ref = ev.ref
                    if ev.kind == "approval_request":
                        payload = json.loads(ev.meta or "{}")
                        decision, violation = await self._decide_approval(
                            payload)
                        if violation is not None:
                            yield violation
                        record = providers.hermes_approval_record(
                            payload, decision)
                        await self._write(json.dumps(record))
                        yield self._emit(RoomEvent(
                            "approval_decision", "hermes", name=ev.name,
                            status=decision, text=ev.text))
                        continue
                    if ev.kind in ("text_delta", "text"):
                        text_parts.append(ev.text)
                    if ev.kind == "done":
                        status = ev.status or "done"
                        if status == "failed":
                            error = ev.text
                        self._busy_flag = False
                        yield self._finish(result, status, text_parts,
                                           error)
                        return
                    yield self._emit(RoomEvent(
                        ev.kind, "hermes", text=ev.text, name=ev.name,
                        status=ev.status, meta=ev.meta, ref=self.ref))
        finally:
            self._busy_flag = False
        yield self._finish(result, status, text_parts, error)


def make_adapter(agent: str, **kw: Any) -> RoomAdapter:
    if agent == "claude":
        return ClaudeRoomAdapter(**kw)
    if agent == "codex":
        return CodexRoomAdapter(**kw)
    if agent == "hermes":
        return HermesRoomAdapter(**kw)
    raise ValueError(f"unknown room agent {agent!r}")


__all__ = ["ROLE_PROMPTS", "RoomEvent", "ActivationResult",
           "RoomAdapter", "ClaudeRoomAdapter", "CodexRoomAdapter",
           "HermesRoomAdapter", "assemble_activation", "make_adapter",
           "ensure_room_hermes_home"]


# ---------------------------------------------------------------------------
# Dispatcher bridge — RoomAdapter -> dispatcher.AgentAdapter protocol
# ---------------------------------------------------------------------------
class DispatcherAdapter:
    """Glue between a :class:`RoomAdapter` and the dispatcher's
    ``AgentAdapter`` protocol (``activate(room, agent, envelope, ctx)``
    yielding ``AgentEvent``; ``interrupt(agent)``; ``stop(agent)``).

    Approvals: the room adapter's hard-deny policy runs first; asks
    that reach the callback are routed to ``ctx.request_approval``
    (dispatcher §2.9 decision + card). Known glue limitation: the
    dispatcher re-evaluates ``tool`` events, so an ask-tier tool that
    was carded during approval may be carded again at its tool event
    unless the dispatcher records the approved signature from
    ``ctx.request_approval`` — integration fix belongs there.

    Hermes delegations: validated envelopes queued by the
    atlas_delegate MCP server during the activation are drained from
    the queue file and yielded as delegation events (dispatcher
    re-validates against live chain counters before dispatch).
    """

    def __init__(self, adapter: RoomAdapter, *,
                 digest: str = "") -> None:
        self.adapter = adapter
        self.digest = digest
        self._ctx: Any = None

    async def _approval(self, agent: str,
                        payload: dict[str, Any]) -> str:
        ctx = self._ctx
        if ctx is None or ctx.request_approval is None:
            return "deny"
        tool = str(payload.get("tool_name") or payload.get("method")
                   or "tool")
        args = payload.get("input") or payload.get("params") or {}
        decision = await ctx.request_approval(tool, dict(args))
        choice = str((decision or {}).get("decision") or "deny")
        if choice in ("allow", "allow_once", "remembered"):
            return "allow"
        if choice == "dont_ask_again":
            return "always"
        return "deny"

    async def activate(self, room: Any, agent: str,
                       envelope: dict | None, ctx: Any,
                       ) -> AsyncIterator[Any]:
        from .dispatcher import AgentEvent

        self._ctx = ctx
        self.adapter.approval_callback = self._approval
        if agent == "codex":
            # Populate immutable review snapshot from room tree (§2.1.1).
            import shutil as _sh
            src, dst = Path(ctx.cwd), Path(self.adapter.cwd)
            if dst.resolve() != src.resolve():
                if dst.exists():
                    _sh.rmtree(dst)
                _sh.copytree(src, dst, ignore=_sh.ignore_patterns(
                    ".atlas-room", ".git", "__pycache__", "node_modules"))
                for f in dst.rglob("*"):
                    if f.is_file():
                        f.chmod(0o444)
        prompt = (f"Room folder (absolute): {ctx.cwd}\n"
                  f"Write/read scope files under that folder only, "
                  f"using absolute paths.\n\n" + (ctx.prompt or ""))
        deadline = float(ctx.deadline_s or 300.0)
        queue_before = 0
        if isinstance(self.adapter, HermesRoomAdapter):
            queue_before = len(delegate_mcp.load_queue(
                Path(self.adapter.delegate_queue)))
        status, text = "failed", ""
        buf: list[str] = []

        def flushed() -> list:
            if not buf:
                return []
            joined = "".join(buf)
            buf.clear()
            return [AgentEvent.text_event(joined)] if joined.strip() else []

        async for ev in self.adapter.activate(
                prompt, envelope=envelope, digest=self.digest,
                deadline_s=deadline):
            if ev.kind == "thinking" and ev.text:
                yield AgentEvent.thinking_event(ev.text)
            elif ev.kind in ("text_delta", "text") and ev.text:
                # Coalesce stream fragments into group-chat messages:
                # flush on paragraph break or a decent chunk, never
                # one bubble per delta (the verbose screenshot).
                buf.append(ev.text)
                joined = "".join(buf)
                if len(joined) >= 1500:
                    for out in flushed():
                        yield out
            elif ev.kind == "tool_use":
                for out in flushed():
                    yield out
                if agent == "hermes" and (ev.name or "").lower() in (
                        "terminal", "edit", "execute", "execute_code",
                        "delegate_task", "write_file", "patch"):
                    # Orchestrator contract: no terminal/edit/built-in
                    # delegation. Interrupt immediately; sandbox cwd
                    # means anything already done landed harmless.
                    yield AgentEvent.tool_event(
                        ev.name or "tool",
                        {"contract_violation": "hermes orchestrator "
                         "must delegate via atlas_delegate"})
                    await self.adapter.interrupt(grace_s=2.0)
                    break
                args: dict[str, Any] = {}
                try:
                    parsed = json.loads(ev.meta or "{}")
                    if isinstance(parsed, dict):
                        args = parsed
                except ValueError:
                    args = {"detail": ev.meta[:500]}
                yield AgentEvent.tool_event(ev.name or "tool", args)
            elif ev.kind == "contract_violation":
                for out in flushed():
                    yield out
                yield AgentEvent.tool_event(
                    ev.name or "contract_violation",
                    {"contract_violation": ev.text})
            elif ev.kind == "done":
                status = ev.status
        for out in flushed():
            yield out
        result = self.adapter.result
        if result is not None:
            text = result.text
            status = result.status
        if isinstance(self.adapter, HermesRoomAdapter):
            records = delegate_mcp.load_queue(
                Path(self.adapter.delegate_queue))[queue_before:]
            for record in records:
                yield AgentEvent.delegation(record["envelope"])
            if records:
                # Consume: dispatcher now owns these delegations.
                Path(self.adapter.delegate_queue).write_text(
                    "", encoding="utf-8")
        mapped = {"done": "DONE", "interrupted": "BLOCKED",
                  "timed_out": "BLOCKED"}.get(status, "NEEDS_HUMAN")
        import re as _re
        _vm = _re.search(r"verdict[:\s*]*(pass|fail)", text, _re.I)
        yield AgentEvent.result(
            mapped, text[:4000],
            verdict=(_vm.group(1).lower() if _vm else ""),
            ref=self.adapter.ref,
            violations=(result.violations if result else []),
            approvals=(result.approvals if result else []),
            error=(result.error if result else ""))

    async def interrupt(self, agent: str) -> bool:
        return await self.adapter.interrupt()

    async def stop(self, agent: str | None = None) -> None:
        await self.adapter.close()
