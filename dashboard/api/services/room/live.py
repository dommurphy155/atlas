"""Live room activity: what each agent is doing right now.

The dispatcher owns activations; UIs (TUI, web) poll room detail.
Member rows in SQLite only carry a coarse status, so the rich live
state — thinking tail, streaming text tail, current tool, elapsed —
lives here in-process, updated by the dispatcher on every agent
event. Whoever runs the turn (TUI local service or dashboard
process) owns the registry its UI reads; coarse status is also
persisted to room_member so the other process sees busy/idle.

Thinking text is shown live and then gone: it is never persisted
to the timeline (Claude/Codex behaviour — reasoning is ephemeral,
the answer is the record).
"""
from __future__ import annotations

import threading
import time
from typing import Any

_lock = threading.Lock()
_rooms: dict[str, dict[str, dict[str, Any]]] = {}

TAIL = 600


def _entry(room_id: str, agent: str) -> dict[str, Any]:
    return _rooms.setdefault(room_id, {}).setdefault(agent, {
        "agent": agent, "status": "idle", "started_at": 0.0,
        "thinking": "", "text": "", "tool": "", "tool_detail": "",
        "tokens": 0, "updated_at": 0.0})


def begin(room_id: str, agent: str) -> None:
    with _lock:
        e = _entry(room_id, agent)
        e.update(status="thinking", started_at=time.time(),
                 thinking="", text="", tool="", tool_detail="",
                 tokens=0, updated_at=time.time())


def thinking(room_id: str, agent: str, piece: str) -> None:
    if not piece:
        return
    with _lock:
        e = _entry(room_id, agent)
        e["status"] = "thinking"
        e["thinking"] = (e["thinking"] + piece)[-TAIL:]
        e["updated_at"] = time.time()


def text(room_id: str, agent: str, piece: str) -> None:
    if not piece:
        return
    with _lock:
        e = _entry(room_id, agent)
        e["status"] = "working"
        e["text"] = (e["text"] + piece)[-TAIL:]
        e["updated_at"] = time.time()


def tool(room_id: str, agent: str, name: str, detail: str = "") -> None:
    with _lock:
        e = _entry(room_id, agent)
        e.update(status="working", tool=name,
                 tool_detail=detail[:160], updated_at=time.time())


def usage(room_id: str, agent: str, tokens: int) -> None:
    with _lock:
        e = _entry(room_id, agent)
        e["tokens"] = int(e.get("tokens") or 0) + int(tokens or 0)
        e["updated_at"] = time.time()


def awaiting_approval(room_id: str, agent: str, tool_name: str) -> None:
    with _lock:
        e = _entry(room_id, agent)
        e.update(status="awaiting_approval", tool=tool_name,
                 updated_at=time.time())


def finish(room_id: str, agent: str) -> None:
    with _lock:
        e = _entry(room_id, agent)
        e.update(status="idle", thinking="", text="", tool="",
                 tool_detail="", updated_at=time.time())


def snapshot(room_id: str) -> dict[str, dict[str, Any]]:
    with _lock:
        return {a: dict(e) for a, e in
                (_rooms.get(room_id) or {}).items()}


def merge_members(members: list[dict], room_id: str) -> list[dict]:
    """Overlay live activity onto persisted member rows."""
    live = snapshot(room_id)
    out = []
    for m in members or []:
        m = dict(m)
        e = live.get(str(m.get("agent") or ""))
        if e and e.get("status") != "idle":
            m.update(e)
        elif e:
            m["status"] = "idle"
        out.append(m)
    return out
