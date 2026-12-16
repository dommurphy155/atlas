"""Multi-Agent Room routes (spec §2.2/2.4/2.9–2.11/2.13/2.14/2.16).

This router is the HTTP/WebSocket face only. All room state, routing,
budgets, approvals and audit live in the room service layer
(``dashboard.api.services.room`` — store/dispatcher/delegation/adapters,
built in parallel partitions). The router resolves that service lazily
through :func:`get_room_service` so it can land before/after the backend
without import-time coupling, and so tests can inject a fake.

INTEGRATION SEAM — the service object (module-level ``room_service`` /
``service`` in ``services.room[.service|.api|.facade|.store|.dispatcher]``,
or the package itself) must provide these callables. Each may be sync
(run in a worker thread) or async. ``owner`` is the stable per-admin
ownership key (same derivation as chat); the service MUST enforce room
ownership against it and raise ``KeyError``/``LookupError`` (or an
exception class named ``*NotFound*``) for missing/foreign rooms,
``ValueError`` for invalid input, ``PermissionError`` for refused
actions. Return plain JSON-able dicts/lists; the shapes the UI consumes
are documented per-route below and normalised defensively in
``dashboard/web/src/pages/chat/room/roomTypes.ts``.

    list_rooms(owner, q, archived, limit, offset) -> {rooms, total}
    create_room(owner, title, cwd, permission_modes, budgets) -> {room}
    get_room(owner, room_id) -> {room, members, budget, counts}
    update_room(owner, room_id, patch: dict) -> {room}
    archive_room / restore_room / delete_room(owner, room_id) -> {ok, room?}
    post_human_message(owner, room_id, content, mentions,
                       unknown_mentions, routed_to, reply_to)
        -> {message, mentions, unknown_mentions, routed_to}
    get_timeline(owner, room_id, after_seq, limit) -> {items, ...}
    list_tasks(owner, room_id) -> {tasks, board?}
    get_task(owner, room_id, task_id) -> {task}   (handover record §2.14)
    list_approvals(owner, room_id, status) -> {approvals}
    resolve_approval(owner, room_id, approval_id, decision) -> {ok, approval?}
    stop_agent(owner, room_id, agent) / stop_all(owner, room_id)
    resume_room(owner, room_id, agent, task_id, budget_raise)
    redirect_room(owner, room_id, content, agent, mentions, routed_to)
    set_member_permission(owner, room_id, agent, permission_mode)
    list_checkpoints(owner, room_id) -> {checkpoints}
    compare_checkpoints(owner, room_id, a, b) -> {files, diff?, summary?}
    request_rollback(owner, room_id, checkpoint_id) -> {approval|request}
        (§2.15: creates Dominic's approval card; never executes inline)
    get_digest(owner, room_id) -> {digest}
    get_changes(owner, room_id) -> {files, ...}   (optional; 503 if absent)

Partition A landed ``services.room.store`` + ``digest`` first, so the
default service is :class:`StoreAdapter` over that documented API:
rooms/search/archive, timeline, tasks/board/handover, checkpoints,
digest and member permissions are real today. Dispatcher-owned ops
(approvals, stop/resume/redirect, rollback execution, agent wake on
post) answer an honest 503 / ``dispatch: "unavailable"`` until the
dispatcher partition lands, at which point ``_dispatcher()`` picks it
up. @mention parsing (§2.4) is done here,
server-side, for human messages only: agent prose never routes.
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import re
import time
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from .. import security
from ..deps import client_ip, rate_limit, require_csrf, require_session
from .chat_pkg.sessions import _owner_of

router = APIRouter(prefix="/api/room", tags=["room"])

AGENTS = ("hermes", "claude", "codex")
PERMISSION_MODES = ("ask", "approve_for_me", "full")
APPROVAL_DECISIONS = ("allow_once", "always", "deny")

# ---------------------------------------------------------------------------
# Service seam
# ---------------------------------------------------------------------------

_service_override: Any = None  # tests inject here via set_room_service()


def set_room_service(service: Any) -> None:
    """Inject the room service (integration/tests). None restores lookup."""
    global _service_override
    _service_override = service


def get_room_service() -> Any:
    """Resolve the room service lazily; None while backend not landed."""
    if _service_override is not None:
        return _service_override
    importlib.invalidate_caches()
    for mod_name in (
        "dashboard.api.services.room.service",
        "dashboard.api.services.room.api",
        "dashboard.api.services.room.facade",
        "dashboard.api.services.room",
        "dashboard.api.services.room.dispatcher",
        "dashboard.api.services.room.store",
    ):
        try:
            mod = importlib.import_module(mod_name)
        except Exception:  # noqa: BLE001 — absent backend is a state, not a crash
            continue
        for attr in ("room_service", "service", "RoomService"):
            obj = getattr(mod, attr, None)
            if obj is None:
                continue
            if inspect.isclass(obj):
                try:
                    obj = obj()
                except Exception:  # noqa: BLE001
                    continue
            if callable(getattr(obj, "list_rooms", None)):
                return obj
        if callable(getattr(mod, "post_human_message", None)):
            return mod
    try:
        from ..services.room import digest as _digest
        from ..services.room import store as _store
        return StoreAdapter(_store, _digest)
    except Exception:  # noqa: BLE001 — backend genuinely absent
        return None


# ---------------------------------------------------------------------------
# Store adapter (partition A landed first) + dispatcher detection.
# ---------------------------------------------------------------------------

_ROLES = {"hermes": "Orchestrator", "claude": "Coder", "codex": "Reviewer"}
_BOARD_KEY = {"Pending": "pending", "In progress": "in_progress",
              "Awaiting review": "awaiting_review", "Blocked": "blocked",
              "Completed": "completed", "Failed": "failed"}


def _dispatcher() -> Any:
    """The dispatcher partition's module/object, once it lands."""
    importlib.invalidate_caches()
    for mod_name in ("dashboard.api.services.room.dispatcher",
                     "dashboard.api.services.room.service"):
        try:
            mod = importlib.import_module(mod_name)
        except Exception:  # noqa: BLE001
            continue
        for attr in ("dispatcher", "room_dispatcher", "Dispatcher"):
            obj = getattr(mod, attr, None)
            if obj is not None:
                if inspect.isclass(obj):
                    try:
                        return obj()
                    except Exception:  # noqa: BLE001
                        continue
                return obj
        # Module-level functions count if any known entry point exists.
        if any(callable(getattr(mod, n, None)) for n in (
                "post_human_message", "handle_human_message",
                "submit_human_message", "stop_all", "resolve_approval")):
            return mod
    return None


def _dispatch_call(names: tuple[str, ...], *args: Any) -> Any:
    """Call the first matching dispatcher entry point, else 503."""
    disp = _dispatcher()
    if disp is not None:
        for name in names:
            fn = getattr(disp, name, None)
            if callable(fn):
                return fn(*args)
    raise RoomUnavailable(
        "Room dispatcher is not available yet — this action needs it")


class StoreAdapter:
    """Room service over services.room.store/digest (partition A API).

    Ownership: every op gates on store.get_room(room_id, owner) first —
    child-row store writers take room_id only, per the store contract.
    """

    def __init__(self, store: Any, digest: Any):
        self.store = store
        self.digest = digest
        store.init_room_tables()

    def _require(self, owner: str, room_id: str) -> dict:
        room = self.store.get_room(room_id, owner)
        if room is None:
            raise KeyError(room_id)
        return room

    # -- rooms ---------------------------------------------------------
    def list_rooms(self, owner, q, archived, limit, offset):
        if q:
            rooms = self.store.search_rooms(
                owner, q, limit=limit + offset, include_archived=True)
        else:
            rooms = self.store.list_rooms(owner, include_archived=True)
        rooms = [r for r in rooms
                 if (r.get("status") == "archived") == bool(archived)]
        return {"rooms": rooms[offset:offset + limit], "total": len(rooms)}

    def create_room(self, owner, title, cwd, permission_modes, budgets):
        room = self.store.create_room(
            title=title, cwd=cwd, owner=owner, budgets=budgets or None,
            permission_modes=permission_modes or None)
        members = [self.store.upsert_member(room["id"], agent,
                                            role=_ROLES[agent])
                   for agent in AGENTS]
        return {"room": room, "members": members}

    def get_room(self, owner, room_id):
        room = self._require(owner, room_id)
        members = self.store.list_members(room_id)
        try:
            from ..services.room import live as _live
            members = _live.merge_members(members, room_id)
        except Exception:
            pass
        agg = self.store.ledger_aggregate(room_id)
        budgets = room.get("budgets") or {}
        board = self.store.board(room_id)
        counts = {_BOARD_KEY.get(k, k): len(v) for k, v in board.items()}
        return {
            "room": room,
            "members": members,
            "budget": {
                "steps": agg.get("coordination_steps", 0),
                "soft_steps": budgets.get("coordination_soft", 12),
                "hard_steps": budgets.get("coordination_hard", 20),
                "activations": agg.get("activations", 0),
                "harness_turns": agg.get("harness_turns", 0),
                "tokens": agg.get("tokens_total", 0),
                "tokens_in": agg.get("tokens_in", 0),
                "tokens_out": agg.get("tokens_out", 0),
                "cycles": max([t.get("cycle", 0) for col in board.values()
                               for t in col] or [0]),
                "max_cycles": budgets.get("max_review_cycles", 3),
                "by_agent": agg.get("by_agent", {}),
            },
            "counts": counts,
        }

    def update_room(self, owner, room_id, patch):
        self._require(owner, room_id)
        if not self.store.update_room(room_id, owner, **patch):
            raise KeyError(room_id)
        return {"room": self.store.get_room(room_id, owner)}

    def archive_room(self, owner, room_id):
        self._require(owner, room_id)
        self.store.archive_room(room_id, owner)
        return {"room": self.store.get_room(room_id, owner)}

    def restore_room(self, owner, room_id):
        self._require(owner, room_id)
        self.store.unarchive_room(room_id, owner)
        return {"room": self.store.get_room(room_id, owner)}

    def delete_room(self, owner, room_id):
        # The store deliberately has no hard delete (§2.2: archive keeps
        # state). DELETE archives and says so — never a silent fake.
        result = self.archive_room(owner, room_id)
        return {**result, "ok": True, "deleted": False, "archived": True}

    # -- messages / timeline -------------------------------------------
    def post_human_message(self, owner, room_id, content, mentions,
                           unknown, routed, reply_to):
        self._require(owner, room_id)
        disp = _dispatcher()
        if disp is not None:
            for name in ("post_human_message", "handle_human_message",
                         "submit_human_message", "on_human_message"):
                fn = getattr(disp, name, None)
                if callable(fn):
                    return fn(owner, room_id, content, mentions, unknown,
                              routed, reply_to)
        message = self.store.append_message(
            room_id, "dominic", "text", content, mentions=routed,
            reply_to=reply_to or "")
        self.store.append_message(
            room_id, "system", "system_note",
            "Dispatcher not available yet — message saved, "
            f"no agent woken (would route to {', '.join(routed)}).")
        return {"message": message, "mentions": mentions,
                "unknown_mentions": unknown, "routed_to": routed,
                "dispatch": "unavailable"}

    def get_timeline(self, owner, room_id, after_seq, limit):
        self._require(owner, room_id)
        items = self.store.list_messages(room_id, after_seq=after_seq,
                                         limit=limit)
        return {"items": items,
                "max_seq": self.store.max_message_seq(room_id)}

    # -- tasks / board / handover ---------------------------------------
    def list_tasks(self, owner, room_id):
        self._require(owner, room_id)
        board = self.store.board(room_id)
        tasks = [t for col in board.values() for t in col]
        return {"tasks": tasks,
                "board": {_BOARD_KEY.get(k, k): v for k, v in board.items()}}

    def get_task(self, owner, room_id, task_id):
        self._require(owner, room_id)
        task = self.store.get_task(task_id)
        if task is None or task.get("room_id") != room_id:
            raise KeyError(task_id)
        events = self.store.list_events(room_id, task_id=task_id)
        checkpoints = self.store.list_checkpoints(room_id, task_id=task_id)
        messages = [m for m in self.store.list_messages(room_id)
                    if m.get("task_id") == task_id]
        return {"task": task, "handover": {
            "envelope": task.get("envelope") or {},
            "events": events, "checkpoints": checkpoints,
            "messages": messages}}

    # -- approvals / control (dispatcher-owned) --------------------------
    def list_approvals(self, owner, room_id, status):
        self._require(owner, room_id)
        disp = _dispatcher()
        if disp is not None and callable(getattr(disp, "list_approvals", None)):
            return disp.list_approvals(owner, room_id, status)
        return {"approvals": [], "available": False}

    def resolve_approval(self, owner, room_id, approval_id, decision):
        self._require(owner, room_id)
        return _dispatch_call(("resolve_approval",), owner, room_id,
                              approval_id, decision)

    def stop_agent(self, owner, room_id, agent):
        self._require(owner, room_id)
        return _dispatch_call(("stop_agent", "stop"), owner, room_id, agent)

    def stop_all(self, owner, room_id):
        self._require(owner, room_id)
        return _dispatch_call(("stop_all",), owner, room_id)

    def resume_room(self, owner, room_id, agent, task_id, budget_raise):
        self._require(owner, room_id)
        return _dispatch_call(("resume_room", "resume"), owner, room_id,
                              agent, task_id, budget_raise)

    def redirect_room(self, owner, room_id, content, agent, mentions, routed):
        self._require(owner, room_id)
        return _dispatch_call(("redirect_room", "redirect"), owner, room_id,
                              content, agent, mentions, routed)

    def set_member_permission(self, owner, room_id, agent, mode):
        room = self._require(owner, room_id)
        modes = dict(room.get("permission_modes") or {})
        modes[agent] = mode
        self.store.update_room(room_id, owner, permission_modes=modes)
        member = self.store.get_member(room_id, agent) or \
            self.store.upsert_member(room_id, agent, role=_ROLES[agent])
        return {"member": {**member, "permission_mode": mode},
                "permission_modes": modes}

    # -- checkpoints / digest / changes ----------------------------------
    def list_checkpoints(self, owner, room_id):
        self._require(owner, room_id)
        return {"checkpoints": self.store.list_checkpoints(room_id)}

    def compare_checkpoints(self, owner, room_id, a, b):
        self._require(owner, room_id)
        disp = _dispatcher()
        if disp is not None and callable(
                getattr(disp, "compare_checkpoints", None)):
            return disp.compare_checkpoints(owner, room_id, a, b)
        ca, cb = self.store.get_checkpoint(a), self.store.get_checkpoint(b)
        if not ca or not cb or ca.get("room_id") != room_id \
                or cb.get("room_id") != room_id:
            raise KeyError("checkpoint")
        # Records + recorded diff stats only; a live file diff needs the
        # checkpoint partition's compare — labelled, not fabricated.
        return {"a": ca, "b": cb, "files": [], "available": False}

    def request_rollback(self, owner, room_id, checkpoint_id):
        self._require(owner, room_id)
        return _dispatch_call(
            ("request_rollback", "rollback_request"), owner, room_id,
            checkpoint_id)

    def get_digest(self, owner, room_id):
        self._require(owner, room_id)
        built = self.digest.build_digest(room_id)
        latest = self.store.get_latest_digest(room_id)
        return {"digest": {**built,
                           "version": (latest or {}).get("version", 0)}}

    def get_changes(self, owner, room_id):
        self._require(owner, room_id)
        checkpoints = self.store.list_checkpoints(room_id)
        latest = checkpoints[-1] if checkpoints else None
        stats = (latest or {}).get("diff_stats") or {}
        files = stats.get("files") if isinstance(stats, dict) else None
        return {"files": files or [], "available": bool(files),
                "checkpoint": latest, "diff_stats": stats}


class RoomUnavailable(HTTPException):
    def __init__(self, detail: str = "Room backend is not available yet"):
        super().__init__(503, detail)


async def _call(op: str, *args: Any, **kwargs: Any) -> Any:
    """Invoke one service operation with uniform error mapping."""
    svc = get_room_service()
    if svc is None:
        raise RoomUnavailable()
    fn = getattr(svc, op, None)
    if not callable(fn):
        raise RoomUnavailable(f"Room backend does not provide {op} yet")
    try:
        if inspect.iscoroutinefunction(fn):
            return await fn(*args, **kwargs)
        result = await asyncio.to_thread(fn, *args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result
    except HTTPException:
        raise
    except (KeyError, LookupError):
        raise HTTPException(404, "Room not found") from None
    except PermissionError as exc:
        raise HTTPException(403, str(exc) or "Refused") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc) or "Invalid request") from None
    except Exception as exc:  # noqa: BLE001 — map by class name for seam errors
        name = type(exc).__name__
        if "NotFound" in name:
            raise HTTPException(404, str(exc) or "Not found") from None
        if "Conflict" in name or "Busy" in name:
            raise HTTPException(409, str(exc) or "Conflict") from None
        if "Unavailable" in name:
            raise RoomUnavailable(str(exc) or "Room backend unavailable") from None
        raise


def _as_dict(result: Any, key: str) -> dict:
    if isinstance(result, dict):
        return result
    if isinstance(result, (list, tuple)):
        return {key: list(result)}
    if result is None:
        return {"ok": True}
    return {key: result}


# ---------------------------------------------------------------------------
# @mention grammar (§2.4) — human messages only, parsed server-side.
# Mentions inside fenced code, inline code or blockquotes never route
# (injection/echo vector, §2.3 rule 7).
# ---------------------------------------------------------------------------

_MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z][A-Za-z0-9_-]*)")
_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def parse_mentions(content: str) -> tuple[list[str], list[str], list[str]]:
    """Return (mentions, unknown_mentions, routed_to) for a human message.

    No mention -> Hermes (lead). @all -> all three in roster order.
    Multiple mentions keep mention order, deduped. Unknown @name is
    reported for an inline warning; the message still sends (to Hermes
    if nothing known was mentioned).
    """
    text = _FENCE_RE.sub(" ", content or "")
    text = _INLINE_CODE_RE.sub(" ", text)
    text = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith(">")
    )
    mentions: list[str] = []
    unknown: list[str] = []
    for raw in _MENTION_RE.findall(text):
        name = raw.lower()
        if name in AGENTS or name == "all":
            if name not in mentions:
                mentions.append(name)
        elif name not in unknown:
            unknown.append(name)
    routed: list[str] = []
    for name in mentions:
        for agent in AGENTS if name == "all" else (name,):
            if agent not in routed:
                routed.append(agent)
    if not routed:
        routed = ["hermes"]
    return mentions, unknown, routed


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------

class CreateRoom(BaseModel):
    title: str = Field(default="", max_length=300)
    cwd: str = Field(default="", max_length=4096)
    permission_modes: dict[str, str] = Field(default_factory=dict)
    budgets: dict[str, Any] = Field(default_factory=dict)


class PatchRoom(BaseModel):
    title: Optional[str] = Field(default=None, max_length=300)
    cwd: Optional[str] = Field(default=None, max_length=4096)
    status: Optional[str] = Field(default=None, max_length=64)
    permission_modes: Optional[dict[str, str]] = None
    budgets: Optional[dict[str, Any]] = None


class PostMessage(BaseModel):
    content: str = Field(min_length=1, max_length=100_000)
    reply_to: Optional[str] = Field(default=None, max_length=256)
    # Author of the replied-to message, for the implicit mention (§2.4).
    # Validated against the roster here; removable chip in the UI means
    # the client simply omits it.
    reply_to_agent: Optional[str] = Field(default=None, max_length=32)


class ApprovalDecision(BaseModel):
    decision: str = Field(max_length=32)


class StopBody(BaseModel):
    agent: Optional[str] = Field(default=None, max_length=32)


class ResumeBody(BaseModel):
    agent: Optional[str] = Field(default=None, max_length=32)
    task_id: Optional[str] = Field(default=None, max_length=256)
    budget_raise: Optional[int] = Field(default=None, ge=1, le=100)


class RedirectBody(BaseModel):
    content: str = Field(min_length=1, max_length=100_000)
    agent: Optional[str] = Field(default=None, max_length=32)


class MemberPermission(BaseModel):
    permission_mode: str = Field(max_length=32)


def _check_modes(modes: dict[str, str] | None) -> None:
    for agent, mode in (modes or {}).items():
        if agent not in AGENTS:
            raise HTTPException(400, f"Unknown agent: {agent}")
        if mode not in PERMISSION_MODES:
            raise HTTPException(400, f"Unknown permission mode: {mode}")
        # §2.1.1: Codex is read-only by construction; full access for
        # Codex is never a room setting.
        if agent == "codex" and mode == "full":
            raise HTTPException(400, "Codex is read-only in the room; full access is not available")


def _check_agent(agent: str | None, required: bool = False) -> str | None:
    if agent is None:
        if required:
            raise HTTPException(400, "agent is required")
        return None
    agent = agent.lower()
    if agent not in AGENTS:
        raise HTTPException(400, f"Unknown agent: {agent}")
    return agent


def _read(request: Request, limit: int = 120) -> str:
    require_session(request)
    rate_limit(request, limit, window=60)
    return _owner_of(request)


def _write(request: Request, limit: int = 60) -> str:
    require_session(request)
    require_csrf(request)
    rate_limit(request, limit, window=60)
    return _owner_of(request)


def _audit(request: Request, event: str, detail: str) -> None:
    security.audit(event, "", client_ip(request), detail[:300])


# ---------------------------------------------------------------------------
# Rooms CRUD / search / archive (§2.2)
# ---------------------------------------------------------------------------

@router.get("/rooms")
async def list_rooms(request: Request, q: str = "", archived: bool = False,
                     limit: int = 50, offset: int = 0) -> dict:
    owner = _read(request)
    if len(q) > 512:
        raise HTTPException(400, "query too long")
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    return _as_dict(await _call("list_rooms", owner, q, archived, limit, offset), "rooms")


@router.get("/search")
async def search_rooms(request: Request, q: str = "", limit: int = 30) -> dict:
    owner = _read(request)
    if len(q) > 512:
        raise HTTPException(400, "query too long")
    limit = max(1, min(limit, 100))
    # Search is list-with-query unless the service offers a dedicated op.
    svc = get_room_service()
    if svc is not None and callable(getattr(svc, "search_rooms", None)):
        return _as_dict(await _call("search_rooms", owner, q, limit), "rooms")
    return _as_dict(await _call("list_rooms", owner, q, False, limit, 0), "rooms")


def _check_room_cwd(cwd: str) -> None:
    from ..services.room.safeguards import broad_folder_reason
    reason = broad_folder_reason(cwd or "")
    if reason:
        raise HTTPException(400, reason)


@router.post("/rooms")
async def create_room(body: CreateRoom, request: Request) -> dict:
    owner = _write(request, 30)
    _check_modes(body.permission_modes)
    _check_room_cwd(body.cwd)
    result = _as_dict(
        await _call("create_room", owner, body.title.strip(), body.cwd,
                    body.permission_modes, body.budgets),
        "room",
    )
    room = result.get("room") or {}
    _audit(request, "room_create", f"room={room.get('id', '')} cwd={body.cwd}")
    return result


@router.get("/rooms/{room_id}")
async def get_room(room_id: str, request: Request) -> dict:
    owner = _read(request)
    return _as_dict(await _call("get_room", owner, room_id), "room")


@router.patch("/rooms/{room_id}")
async def patch_room(room_id: str, body: PatchRoom, request: Request) -> dict:
    owner = _write(request)
    _check_modes(body.permission_modes)
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    if patch.get("cwd"):
        _check_room_cwd(str(patch["cwd"]))
    if not patch:
        raise HTTPException(400, "nothing to update")
    return _as_dict(await _call("update_room", owner, room_id, patch), "room")


@router.delete("/rooms/{room_id}")
async def delete_room(room_id: str, request: Request) -> dict:
    owner = _write(request, 30)
    result = _as_dict(await _call("delete_room", owner, room_id), "room")
    _audit(request, "room_delete", f"room={room_id}")
    return result


@router.post("/rooms/{room_id}/archive")
async def archive_room(room_id: str, request: Request) -> dict:
    owner = _write(request)
    return _as_dict(await _call("archive_room", owner, room_id), "room")


@router.post("/rooms/{room_id}/restore")
async def restore_room(room_id: str, request: Request) -> dict:
    owner = _write(request)
    return _as_dict(await _call("restore_room", owner, room_id), "room")


# ---------------------------------------------------------------------------
# Messages + timeline (§2.3/2.4)
# ---------------------------------------------------------------------------

@router.post("/rooms/{room_id}/messages")
async def post_message(room_id: str, body: PostMessage, request: Request) -> dict:
    owner = _write(request, 60)
    content = body.content.strip()
    if not content:
        raise HTTPException(400, "message is empty")
    mentions, unknown, routed = parse_mentions(content)
    reply_agent = _check_agent(body.reply_to_agent)
    if reply_agent and not mentions:
        # Replying to an agent addresses that agent (implicit mention).
        mentions = [reply_agent]
        routed = [reply_agent]
    result = _as_dict(
        await _call("post_human_message", owner, room_id, content,
                    mentions, unknown, routed, body.reply_to),
        "message",
    )
    # The router's parse is authoritative for the response even if the
    # service echoes its own.
    result.setdefault("mentions", mentions)
    result.setdefault("unknown_mentions", unknown)
    result.setdefault("routed_to", routed)
    return result


@router.get("/rooms/{room_id}/timeline")
async def timeline(room_id: str, request: Request, after_seq: int = 0,
                   limit: int = 200) -> dict:
    owner = _read(request)
    limit = max(1, min(limit, 500))
    return _as_dict(
        await _call("get_timeline", owner, room_id, max(0, after_seq), limit),
        "items",
    )


# ---------------------------------------------------------------------------
# Tasks / board / handover (§2.13/2.14)
# ---------------------------------------------------------------------------

BOARD_COLUMNS = ("pending", "in_progress", "awaiting_review",
                 "blocked", "completed", "failed")
_STATE_TO_COLUMN = {
    "proposed": "pending", "assigned": "pending", "accepted": "pending",
    "pending": "pending", "queued": "pending",
    "in_progress": "in_progress", "working": "in_progress",
    "done": "awaiting_review", "verifying": "awaiting_review",
    "awaiting_review": "awaiting_review",
    "blocked": "blocked",
    "approved": "completed", "completed": "completed",
    "failed": "failed", "timed_out": "failed", "cancelled": "failed",
    "canceled": "failed",
}


def board_from_tasks(tasks: list) -> dict:
    board: dict[str, list] = {c: [] for c in BOARD_COLUMNS}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        col = _STATE_TO_COLUMN.get(str(task.get("state") or task.get("status") or ""), "pending")
        board[col].append(task)
    return board


@router.get("/rooms/{room_id}/tasks")
async def list_tasks(room_id: str, request: Request) -> dict:
    owner = _read(request)
    result = _as_dict(await _call("list_tasks", owner, room_id), "tasks")
    tasks = result.get("tasks") or []
    if "board" not in result and isinstance(tasks, list):
        result["board"] = board_from_tasks(tasks)
    result["columns"] = list(BOARD_COLUMNS)
    return result


@router.get("/rooms/{room_id}/tasks/{task_id}")
async def get_task(room_id: str, task_id: str, request: Request) -> dict:
    owner = _read(request)
    return _as_dict(await _call("get_task", owner, room_id, task_id), "task")


# ---------------------------------------------------------------------------
# Approvals (§2.9) — only Dominic resolves; decision vocabulary is closed.
# ---------------------------------------------------------------------------

@router.get("/rooms/{room_id}/approvals")
async def list_approvals(room_id: str, request: Request,
                         status: str = "pending") -> dict:
    owner = _read(request)
    if status not in ("pending", "resolved", "all"):
        raise HTTPException(400, "unknown approval status filter")
    return _as_dict(await _call("list_approvals", owner, room_id, status), "approvals")


@router.post("/rooms/{room_id}/approvals/{approval_id}")
async def resolve_approval(room_id: str, approval_id: str,
                           body: ApprovalDecision, request: Request) -> dict:
    owner = _write(request, 60)
    if body.decision not in APPROVAL_DECISIONS:
        raise HTTPException(400, f"Unknown decision: {body.decision}")
    result = _as_dict(
        await _call("resolve_approval", owner, room_id, approval_id, body.decision),
        "approval",
    )
    _audit(request, "room_approval",
           f"room={room_id} approval={approval_id} decision={body.decision}")
    return result


# ---------------------------------------------------------------------------
# Stop / resume / redirect / member permissions (§2.5.2/2.7/2.9)
# ---------------------------------------------------------------------------

@router.post("/rooms/{room_id}/stop")
async def stop_agent(room_id: str, body: StopBody, request: Request) -> dict:
    owner = _write(request, 60)
    agent = _check_agent(body.agent, required=True)
    result = _as_dict(await _call("stop_agent", owner, room_id, agent), "room")
    _audit(request, "room_stop_agent", f"room={room_id} agent={agent}")
    return result


@router.post("/rooms/{room_id}/stop-all")
async def stop_all(room_id: str, request: Request) -> dict:
    owner = _write(request, 60)
    result = _as_dict(await _call("stop_all", owner, room_id), "room")
    _audit(request, "room_stop_all", f"room={room_id}")
    return result


@router.post("/rooms/{room_id}/resume")
async def resume_room(room_id: str, body: ResumeBody, request: Request) -> dict:
    owner = _write(request, 60)
    agent = _check_agent(body.agent)
    return _as_dict(
        await _call("resume_room", owner, room_id, agent, body.task_id,
                    body.budget_raise),
        "room",
    )


@router.post("/rooms/{room_id}/redirect")
async def redirect_room(room_id: str, body: RedirectBody, request: Request) -> dict:
    owner = _write(request, 60)
    content = body.content.strip()
    if not content:
        raise HTTPException(400, "message is empty")
    mentions, unknown, routed = parse_mentions(content)
    agent = _check_agent(body.agent)
    if agent and not mentions:
        mentions, routed = [agent], [agent]
    result = _as_dict(
        await _call("redirect_room", owner, room_id, content, agent,
                    mentions, routed),
        "message",
    )
    result.setdefault("mentions", mentions)
    result.setdefault("unknown_mentions", unknown)
    result.setdefault("routed_to", routed)
    _audit(request, "room_redirect", f"room={room_id} routed={','.join(routed)}")
    return result


@router.patch("/rooms/{room_id}/members/{agent}")
async def set_member_permission(room_id: str, agent: str,
                                body: MemberPermission, request: Request) -> dict:
    owner = _write(request, 60)
    agent = _check_agent(agent, required=True) or agent
    _check_modes({agent: body.permission_mode})
    result = _as_dict(
        await _call("set_member_permission", owner, room_id, agent,
                    body.permission_mode),
        "member",
    )
    _audit(request, "room_member_permission",
           f"room={room_id} agent={agent} mode={body.permission_mode}")
    return result


# ---------------------------------------------------------------------------
# Checkpoints / compare / rollback-request (§2.15), digest (§2.16), changes
# ---------------------------------------------------------------------------

@router.get("/rooms/{room_id}/checkpoints")
async def list_checkpoints(room_id: str, request: Request) -> dict:
    owner = _read(request)
    return _as_dict(await _call("list_checkpoints", owner, room_id), "checkpoints")


@router.get("/rooms/{room_id}/checkpoints/compare")
async def compare_checkpoints(room_id: str, request: Request,
                              a: str = "", b: str = "") -> dict:
    owner = _read(request)
    if not a or not b or len(a) > 256 or len(b) > 256:
        raise HTTPException(400, "a and b checkpoint ids are required")
    return _as_dict(await _call("compare_checkpoints", owner, room_id, a, b), "files")


@router.post("/rooms/{room_id}/checkpoints/{checkpoint_id}/rollback-request")
async def rollback_request(room_id: str, checkpoint_id: str,
                           request: Request) -> dict:
    """§2.15: rollback is Dominic-approved and transactional — this only
    raises the approval request; execution is the dispatcher's, after
    the approval resolves. No mode/remembered approval can shortcut it."""
    owner = _write(request, 30)
    result = _as_dict(
        await _call("request_rollback", owner, room_id, checkpoint_id), "approval")
    _audit(request, "room_rollback_request",
           f"room={room_id} checkpoint={checkpoint_id}")
    return result


@router.get("/rooms/{room_id}/digest")
async def get_digest(room_id: str, request: Request) -> dict:
    owner = _read(request)
    return _as_dict(await _call("get_digest", owner, room_id), "digest")


@router.get("/rooms/{room_id}/changes")
async def get_changes(room_id: str, request: Request) -> dict:
    owner = _read(request)
    svc = get_room_service()
    if svc is not None and not callable(getattr(svc, "get_changes", None)):
        # Honest empty: changes derive from checkpoints until the
        # service grows a live diff op.
        return {"files": [], "available": False}
    return _as_dict(await _call("get_changes", owner, room_id), "files")


# ---------------------------------------------------------------------------
# WebSocket stream — room events (§2.10/2.11). Reuses the chat WS auth
# pattern (session cookie + IP pin + same-origin). Delivery: if the
# service exposes subscribe(owner, room_id) returning an async iterator
# of event dicts, forward it; otherwise poll the timeline after the
# client's seq and push new items + a room snapshot when it changes.
# Frames out: {t:"snapshot", room, members, budget, counts}
#             {t:"timeline", items:[...]} {t:"event", event:{...}}
#             {t:"ping"} {t:"error", detail}
# Frames in:  {t:"subscribe", after_seq} {t:"pong"}
# ---------------------------------------------------------------------------

REVALIDATE_SECONDS = 30
MAX_FRAME_CHARS = 65536
POLL_SECONDS = 2.0


def _origin_ok(ws: WebSocket) -> bool:
    from .chat_pkg.ws import _origin_ok as chat_origin_ok
    return chat_origin_ok(ws)


@router.websocket("/rooms/{room_id}/ws")
async def room_ws(ws: WebSocket, room_id: str) -> None:
    sid_cookie = ws.cookies.get("atlas_session")
    sess = security.get_valid_session(sid_cookie)
    if not sess:
        await ws.close(code=1008)
        return

    class _Shim:
        client = ws.client
        headers = ws.headers
        cookies = ws.cookies
        scope = ws.scope

    if not security.session_ip_matches(sess, client_ip(_Shim())):  # type: ignore[arg-type]
        await ws.close(code=1008)
        return
    owner = _owner_of(_Shim())  # type: ignore[arg-type]
    if not owner or not _origin_ok(ws):
        await ws.close(code=1008)
        return

    await ws.accept()
    send_lock = asyncio.Lock()

    async def send(payload: dict) -> None:
        async with send_lock:
            await ws.send_text(json.dumps(payload))

    state = {"after_seq": 0, "subscribed": False, "alive": True}

    async def receiver() -> None:
        try:
            while True:
                msg = await ws.receive_text()
                if not isinstance(msg, str) or len(msg) > MAX_FRAME_CHARS:
                    continue
                try:
                    data = json.loads(msg)
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("t") == "subscribe":
                    after = data.get("after_seq") or 0
                    if isinstance(after, int) and not isinstance(after, bool):
                        state["after_seq"] = max(0, min(after, 2**53))
                    state["subscribed"] = True
                elif data.get("t") == "pong":
                    state["alive"] = True
        except WebSocketDisconnect:
            state["alive"] = False
            raise

    async def pusher() -> None:
        last_snapshot = ""
        last_revalidate = time.monotonic()
        while state["alive"]:
            # Session revalidation, same cadence as chat WS.
            if time.monotonic() - last_revalidate > REVALIDATE_SECONDS:
                last_revalidate = time.monotonic()
                if not security.get_valid_session(sid_cookie):
                    await ws.close(code=1008)
                    return
                await send({"t": "ping"})
            svc = get_room_service()
            if svc is None:
                await send({"t": "error",
                            "detail": "Room backend is not available yet"})
                await asyncio.sleep(5.0)
                continue
            try:
                snapshot = _as_dict(await _call("get_room", owner, room_id), "room")
            except HTTPException as exc:
                await send({"t": "error", "detail": exc.detail})
                if exc.status_code in (403, 404):
                    await ws.close(code=1008)
                    return
                await asyncio.sleep(POLL_SECONDS)
                continue
            encoded = json.dumps(snapshot, sort_keys=True, default=str)
            if encoded != last_snapshot:
                last_snapshot = encoded
                await send({"t": "snapshot", **snapshot})
            subscribe = getattr(svc, "subscribe", None)
            if callable(subscribe):
                # Service event bus: forward until it ends, then re-poll.
                try:
                    stream = subscribe(owner, room_id)
                    if inspect.isawaitable(stream):
                        stream = await stream
                    async for event in stream:  # type: ignore[union-attr]
                        if not state["alive"]:
                            return
                        await send({"t": "event", "event": event})
                except Exception:  # noqa: BLE001 — fall back to polling
                    pass
            else:
                try:
                    timeline_result = _as_dict(
                        await _call("get_timeline", owner, room_id,
                                    state["after_seq"], 200),
                        "items",
                    )
                    items = timeline_result.get("items") or timeline_result.get("messages") or []
                    if items:
                        seqs = [i.get("seq") for i in items if isinstance(i, dict)]
                        seqs = [s for s in seqs if isinstance(s, int)]
                        if seqs:
                            state["after_seq"] = max(state["after_seq"], max(seqs))
                        await send({"t": "timeline", "items": items})
                except HTTPException:
                    pass
            await asyncio.sleep(POLL_SECONDS)

    recv_task = asyncio.create_task(receiver())
    push_task = asyncio.create_task(pusher())
    try:
        done, pending = await asyncio.wait(
            {recv_task, push_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, WebSocketDisconnect):
                raise exc
    except WebSocketDisconnect:
        pass
    finally:
        state["alive"] = False
        for task in (recv_task, push_task):
            task.cancel()
