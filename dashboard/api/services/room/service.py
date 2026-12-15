"""Room service: store <-> dispatcher bridge (spec v1.1 §2.3).

The router's StoreAdapter serves CRUD from store.py; this service adds
the dispatcher-owned half: waking agents on human posts, approval
cards resolved by Dominic, stop/resume/redirect, rollback approval.
Dispatcher records persist through PersistentRoomStore into the same
SQLite tables the router reads, so timeline/board survive restarts
and Hermes death (§2.3.1: Atlas controls Hermes).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ... import db
from . import digest as digest_mod
from . import store
from .dispatcher import (ApprovalRecord, ChainRecord, LedgerEntry,
                         MessageRecord, RoomDispatcher, TaskRecord)

_KIND_MAP = {"card": "system_note", "tool": "tool_group"}
_EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS room_chain (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_approval (
    id TEXT PRIMARY KEY, room_id TEXT NOT NULL, data TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS room_idempotency (key TEXT PRIMARY KEY);
"""


def _ensure_schema() -> None:
    store.init_room_tables()
    with db.write_lock() as conn:
        conn.executescript(_EXTRA_SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(room_message)")}
        if "meta" not in cols:
            conn.execute(
                "ALTER TABLE room_message ADD COLUMN meta TEXT DEFAULT '{}'")


class PersistentRoomStore:
    """Dispatcher RoomStore protocol over store.py tables."""

    def __init__(self) -> None:
        _ensure_schema()

    # messages -------------------------------------------------------
    def append_message(self, msg: MessageRecord) -> MessageRecord:
        row = store.append_message(
            msg.room_id, msg.author,
            _KIND_MAP.get(msg.kind, msg.kind if msg.kind in
                          store.MESSAGE_KINDS else "system_note"),
            msg.body, mentions=list(msg.meta.get("mentions") or []),
            task_id=msg.task_id or "", turn_id=msg.chain_id or "")
        with db.write_lock() as conn:
            conn.execute("UPDATE room_message SET meta=? WHERE id=?",
                         (json.dumps(msg.meta), row["id"]))
        msg.id, msg.seq = row["id"], row["seq"]
        return msg

    def list_messages(self, room_id: str) -> list[MessageRecord]:
        out = []
        for r in store.list_messages(room_id):
            try:
                meta = json.loads(r.get("meta") or "{}")
            except Exception:
                meta = {}
            out.append(MessageRecord(
                id=r["id"], room_id=room_id, author=r["author"],
                kind=r["kind"], body=r["body"],
                task_id=r.get("task_id") or None,
                chain_id=r.get("turn_id") or None, meta=meta,
                seq=r["seq"], ts=float(r["ts"])))
        return out

    def set_member_status(self, room_id: str, agent: str,
                          status: str) -> None:
        try:
            store.update_member(room_id, agent, status=status)
        except Exception:
            pass

    # tasks ----------------------------------------------------------
    def upsert_task(self, task: TaskRecord) -> TaskRecord:
        existing = store.get_task(task.id) if task.id else None
        envelope = {**task.envelope, "type": task.type, "to": task.to,
                    "intent": task.intent, "objective": task.objective,
                    "scope_files": task.scope_files,
                    "forbidden_paths": task.forbidden_paths,
                    "acceptance_criteria": task.acceptance_criteria,
                    "output_format": task.output_format,
                    "context_refs": task.context_refs,
                    "budget": task.budget, "review": task.review,
                    "idempotency_key": task.idempotency_key}
        if existing is None:
            row = store.create_task(task.room_id, envelope,
                                    chain_id=task.chain_id or "")
            task.id = row["id"]
            existing = row
        # Dispatcher owns state; write it directly (its state machine
        # already validated the move) with result/blocker/verdict.
        with db.write_lock() as conn:
            conn.execute(
                "UPDATE room_task SET state=?, chain_id=?, cycle=?, "
                "envelope=?, blocker=?, result=?, verdict=?, "
                "state_version=state_version+1, updated_at=?, "
                "state_changed_at=? WHERE id=?",
                (task.state, task.chain_id or "", task.cycle,
                 json.dumps(envelope),
                 json.dumps({"reason": task.blocker} if task.blocker else {}),
                 json.dumps({"summary": task.result_summary,
                             "findings": task.findings}),
                 json.dumps({"verdict": task.verdict} if task.verdict else {}),
                 int(time.time()), int(time.time()), task.id))
        task.state_version = int(existing.get("state_version") or 0) + 1
        return task

    def _to_task(self, r: dict) -> TaskRecord:
        env = r.get("envelope") or {}
        return TaskRecord(
            id=r["id"], room_id=r["room_id"], type=r["type"],
            to=r["to_agent"], intent=r["intent"], objective=r["objective"],
            state=r["state"], scope_files=env.get("scope_files") or [],
            forbidden_paths=env.get("forbidden_paths") or [],
            acceptance_criteria=env.get("acceptance_criteria") or [],
            output_format=env.get("output_format") or "",
            context_refs=env.get("context_refs") or [],
            budget=env.get("budget") or {}, review=env.get("review"),
            cycle=r.get("cycle") or 1, chain_id=r.get("chain_id") or None,
            idempotency_key=r.get("idempotency_key") or "",
            envelope=env,
            result_summary=(r.get("result") or {}).get("summary", ""),
            blocker=(r.get("blocker") or {}).get("reason", ""),
            verdict=(r.get("verdict") or {}).get("verdict", ""),
            findings=(r.get("result") or {}).get("findings") or [],
            state_version=r.get("state_version") or 0,
            created_at=float(r.get("created_at") or 0),
            updated_at=float(r.get("updated_at") or 0))

    def get_task(self, task_id: str) -> TaskRecord | None:
        row = store.get_task(task_id) if task_id else None
        return self._to_task(row) if row else None

    def list_tasks(self, room_id: str) -> list[TaskRecord]:
        return [self._to_task(r) for r in store.list_tasks(room_id)]

    # ledger / approvals / chains / idempotency ----------------------
    def append_ledger(self, entry: LedgerEntry) -> LedgerEntry:
        kind = {"activation": "activation", "delegation": "coordination_step",
                "result": "turn", "system": "turn"}.get(entry.kind, "turn")
        store.record_ledger(
            entry.room_id, kind, agent=entry.agent,
            task_id=entry.task_id or "", chain_id=entry.chain_id or "",
            tokens_in=entry.tokens_in, tokens_out=entry.tokens_out,
            harness_turns=entry.harness_turns,
            wall_clock_ms=int(entry.wall_s * 1000), outcome=entry.outcome,
            meta={"steps": entry.steps, "kind": entry.kind})
        return entry

    def list_ledger(self, room_id: str) -> list[LedgerEntry]:
        return [LedgerEntry(
            room_id=room_id, chain_id=r.get("chain_id") or None,
            kind=(r.get("meta") or {}).get("kind", r["kind"]),
            agent=r.get("agent") or "", task_id=r.get("task_id") or None,
            steps=(r.get("meta") or {}).get("steps", 0),
            harness_turns=r.get("harness_turns") or 0,
            tokens_in=r.get("tokens_in") or 0,
            tokens_out=r.get("tokens_out") or 0,
            wall_s=(r.get("wall_clock_ms") or 0) / 1000,
            outcome=r.get("outcome") or "", ts=float(r.get("ts") or 0))
            for r in store.list_ledger(room_id)]

    def record_approval(self, rec: ApprovalRecord) -> ApprovalRecord:
        with db.write_lock() as conn:
            conn.execute(
                "INSERT INTO room_approval (id,room_id,data,decision) "
                "VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "data=excluded.data, decision=excluded.decision",
                (rec.id, rec.room_id,
                 json.dumps(dataclasses.asdict(rec)), rec.decision))
        return rec

    def list_approvals(self, room_id: str) -> list[ApprovalRecord]:
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT data FROM room_approval WHERE room_id=?",
                (room_id,)).fetchall()
        return [ApprovalRecord(**json.loads(r[0])) for r in rows]

    def upsert_chain(self, chain: ChainRecord) -> ChainRecord:
        with db.write_lock() as conn:
            conn.execute(
                "INSERT INTO room_chain (id,room_id,data) VALUES (?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (chain.id, chain.room_id,
                 json.dumps(dataclasses.asdict(chain))))
        return chain

    def claim_idempotency(self, key: str) -> bool:
        with db.write_lock() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO room_idempotency (key) VALUES (?)",
                (key,))
            return cur.rowcount > 0

class HermesApiAdapter:
    """Hermes orchestrator via Atlas proxy chat-completions.

    Why not the Hermes CLI: ACP ignores toolset config upstream
    (terminal/file/delegation stay live, verified), and chat -t
    excludes MCP tools. Here the ONLY tool exposed is atlas_delegate,
    dispatched through ctx.delegate (dispatcher-validated). Set
    ATLAS_ROOM_HERMES_TRANSPORT=acp to use the CLI adapter instead
    (e.g. once Hermes A2A/toolset enforcement lands, phase 3).
    """

    def __init__(self, room: dict):
        self.room = room
        self._interrupted = False

    async def activate(self, room, agent, envelope, ctx):
        import httpx
        from .adapters import ROLE_PROMPTS, assemble_activation
        from .delegate_mcp import ATLAS_DELEGATE_TOOL
        from .dispatcher import AgentEvent
        prompt = assemble_activation(
            "hermes", prompt=ctx.prompt, envelope=envelope,
            include_role=True)
        tool = {"type": "function", "function": {
            "name": "atlas_delegate",
            "description": ATLAS_DELEGATE_TOOL["description"],
            "parameters": ATLAS_DELEGATE_TOOL["inputSchema"]}}
        messages = [{"role": "system", "content": ROLE_PROMPTS["hermes"]},
                    {"role": "user", "content": prompt}]
        text = ""
        for _ in range(4):
            if self._interrupted:
                yield AgentEvent.result("BLOCKED", "interrupted")
                return
            # Stream: thinking + text live, tool calls assembled.
            calls_by_idx: dict[int, dict] = {}
            round_text = ""
            buf: list[str] = []
            async with httpx.AsyncClient(timeout=180, trust_env=False) as c:
                async with c.stream(
                        "POST",
                        "http://127.0.0.1:8788/v1/chat/completions",
                        headers={"Authorization": "Bearer <redacted>"},
                        json={"model": "meta/muse-ember-1.1:free",
                              "messages": messages, "tools": [tool],
                              "stream": True}) as r:
                    r.raise_for_status()
                    async for line in r.aiter_lines():
                        if self._interrupted:
                            yield AgentEvent.result("BLOCKED",
                                                    "interrupted")
                            return
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data)
                        except ValueError:
                            continue
                        delta = ((chunk.get("choices") or [{}])[0]
                                 .get("delta") or {})
                        think = (delta.get("reasoning_content")
                                 or delta.get("reasoning") or "")
                        if think:
                            yield AgentEvent.thinking_event(str(think))
                        piece = delta.get("content") or ""
                        if piece:
                            round_text += piece
                            buf.append(piece)
                            if sum(map(len, buf)) >= 1500:
                                yield AgentEvent.text_event(
                                    "".join(buf))
                                buf.clear()
                        for tc in delta.get("tool_calls") or []:
                            idx = int(tc.get("index") or 0)
                            slot = calls_by_idx.setdefault(idx, {
                                "id": "", "type": "function",
                                "function": {"name": "",
                                             "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["function"]["name"] = fn["name"]
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += \
                                    fn["arguments"]
            if buf:
                yield AgentEvent.text_event("".join(buf))
                buf.clear()
            calls = [calls_by_idx[k] for k in sorted(calls_by_idx)]
            if round_text:
                text = round_text
            if not calls:
                break
            messages.append({"role": "assistant",
                             "content": round_text or None,
                             "tool_calls": calls})
            for call in calls:
                try:
                    env = json.loads(call["function"]["arguments"])
                except Exception:
                    env = {}
                env.setdefault("from", "hermes")
                result = await ctx.delegate(env) if ctx.delegate else {
                    "ok": False, "errors": ["delegation unavailable"]}
                messages.append({
                    "role": "tool", "tool_call_id": call.get("id", ""),
                    "content": json.dumps(result)[:2000]})
            # After delegating, Hermes gets one short closing round;
            # the dispatcher already posted the delegation card, so
            # instruct against dispatch boilerplate repeats.
            messages.append({"role": "system", "content":
                "Delegation dispatched and already shown in the room. "
                "Reply with at most one short sentence, or nothing. "
                "No task ids, no recap of what you sent."})
        yield AgentEvent.result("DONE", text[:4000])

    async def interrupt(self, agent):
        self._interrupted = True
        return True

    async def stop(self, agent=None):
        self._interrupted = True



def _real_adapters(room: dict) -> dict:
    from .adapters import DispatcherAdapter, make_adapter
    cwd = room.get("cwd") or str(Path.home())
    snapshot = Path(cwd) / ".atlas-room" / "codex-snapshot"
    snapshot.mkdir(parents=True, exist_ok=True)
    queue = Path(cwd) / ".atlas-room" / f"delegate-{room['id']}.jsonl"
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.touch(exist_ok=True)
    return {
        # Hermes cwd is a sandbox, never the room tree: ACP editor
        # writes bypass tool policy, so its writes must land harmless.
        "hermes": (DispatcherAdapter(make_adapter(
            "hermes", room_id=room["id"], room_cwd=cwd,
            cwd=str(Path(cwd) / ".atlas-room" / "hermes-sandbox"),
            delegate_queue=str(queue)))
            if __import__("os").environ.get(
                "ATLAS_ROOM_HERMES_TRANSPORT") == "acp"
            else HermesApiAdapter(room)),
        "claude": DispatcherAdapter(make_adapter(
            "claude", room_id=room["id"], room_cwd=cwd)),
        "codex": DispatcherAdapter(make_adapter(
            "codex", room_id=room["id"], room_cwd=cwd,
            snapshot_cwd=str(snapshot))),
    }


class RoomService:
    """Router seam: StoreAdapter CRUD + dispatcher-owned operations."""

    def __init__(self, adapter_factory: Callable[[dict], dict] | None = None):
        from ...routers.room import StoreAdapter
        _ensure_schema()
        self._crud = StoreAdapter(store, digest_mod)
        self._factory = adapter_factory or _real_adapters
        self._dispatchers: dict[str, RoomDispatcher] = {}
        self._pending: dict[str, asyncio.Future] = {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, daemon=True, name="room-loop")
        self._thread.start()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._crud, name)

    # -- dispatcher lifecycle ------------------------------------------
    def _dispatcher_for(self, room: dict) -> RoomDispatcher:
        disp = self._dispatchers.get(room["id"])
        if disp is None:
            disp = RoomDispatcher(
                room["id"], room.get("cwd") or str(Path.home()),
                self._factory(room), store=PersistentRoomStore(),
                approval_decider=self._decide)
            self._dispatchers[room["id"]] = disp
        return disp

    async def _decide(self, rec: ApprovalRecord) -> dict:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rec.id] = fut
        try:
            return await asyncio.wait_for(fut, timeout=240)
        except asyncio.TimeoutError:
            return {"decision": "deny_timeout"}
        finally:
            self._pending.pop(rec.id, None)

    def _run(self, coro, timeout: float | None = None):
        return asyncio.run_coroutine_threadsafe(
            coro, self._loop).result(timeout)

    def wait_idle(self, room_id: str, timeout: float = 30) -> None:
        disp = self._dispatchers.get(room_id)
        if disp is not None:
            self._run(disp.wait_idle(), timeout=timeout)

    # -- router ops ------------------------------------------------------
    def post_human_message(self, owner, room_id, content, mentions,
                           unknown, routed, reply_to):
        room = self._crud._require(owner, room_id)
        disp = self._dispatcher_for(room)
        result = self._run(
            disp.human_message(content, wait=False), timeout=30)
        return {"message": dataclasses.asdict(result.message),
                "mentions": mentions, "unknown_mentions": unknown,
                "routed_to": result.agents, "dispatch": "started",
                "chain_id": result.chain_id}

    def list_approvals(self, owner, room_id, status):
        self._crud._require(owner, room_id)
        recs = PersistentRoomStore().list_approvals(room_id)
        if status:
            recs = [r for r in recs if r.decision == status]
        return {"approvals": [dataclasses.asdict(r) for r in recs],
                "available": True}

    def resolve_approval(self, owner, room_id, approval_id, decision):
        self._crud._require(owner, room_id)
        choice = {"allow_once": "allow_once", "always": "dont_ask_again",
                  "deny": "deny"}.get(decision, "deny")
        fut = self._pending.get(approval_id)
        if fut is None or fut.done():
            raise KeyError(approval_id)
        self._loop.call_soon_threadsafe(
            fut.set_result, {"decision": choice})
        return {"ok": True, "approval_id": approval_id, "decision": choice}

    def stop_agent(self, owner, room_id, agent):
        room = self._crud._require(owner, room_id)
        disp = self._dispatcher_for(room)
        self._run(disp.kill_switch("hard", scope="agent", scope_id=agent),
                  timeout=30)
        return {"ok": True, "agent": agent}

    def stop_all(self, owner, room_id):
        room = self._crud._require(owner, room_id)
        disp = self._dispatcher_for(room)
        self._run(disp.kill_switch("hard", scope="room"), timeout=30)
        return {"ok": True}

    def resume_room(self, owner, room_id, agent, task_id, budget_raise):
        room = self._crud._require(owner, room_id)
        disp = self._dispatcher_for(room)
        raise_by = int(budget_raise or 0)
        chain = self._run(disp.resume(
            raised_soft=(12 + raise_by) if raise_by else None,
            raised_hard=(20 + raise_by) if raise_by else None,
            wait=False), timeout=30)
        return {"ok": True, "chain_id": chain.id if chain else None}

    def redirect_room(self, owner, room_id, content, agent, mentions, routed):
        return self.post_human_message(
            owner, room_id, content, mentions, [], routed, None)

    def request_rollback(self, owner, room_id, checkpoint_id):
        self._crud._require(owner, room_id)
        cp = store.get_checkpoint(checkpoint_id)
        if cp is None or cp.get("room_id") != room_id:
            raise KeyError(checkpoint_id)
        # §2.15: Dominic's approval card only; never executes inline.
        rec = ApprovalRecord(
            id="apr_rb_" + checkpoint_id[:12], room_id=room_id,
            agent="system", tool="rollback", args={"checkpoint_id": checkpoint_id},
            cwd="", reason="Rollback requires Dominic's approval",
            risk="ask", ts=time.time())
        PersistentRoomStore().record_approval(rec)
        store.append_message(
            room_id, "system", "approval",
            f"Rollback to checkpoint {checkpoint_id} requested — "
            "approval required before anything changes.",
            task_id=cp.get("task_id") or "")
        return {"approval": dataclasses.asdict(rec), "ok": True}


room_service = RoomService()
service = room_service
