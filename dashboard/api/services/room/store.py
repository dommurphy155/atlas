"""Multi-agent room persistence (Phase 1, partition A) — spec §2.2/2.6/2.13/2.16.

Additive ``room*`` tables in the same SQLite DB as chat, created
``IF NOT EXISTS`` by :func:`init_room_tables` (call it at boot beside
``chat.store.init_chat_tables``; safe every boot). Patterns follow
``services/chat/store.py``: ``db.connect()`` for reads, ``db.write_lock()``
(BEGIN IMMEDIATE) for every read-check-write sequence, epoch-second ints,
owner stamped on the room row and never echoed back.

Owner scoping mirrors chat: ``owner=""`` is the unscoped internal read for
callers that already hold an id (dispatcher/adapters); a non-empty owner
makes foreign rooms invisible/unmutable. Child-row writers (messages,
tasks, ledger…) take a ``room_id`` only, exactly like ``chat.add_message``
takes a session id — routers must gate on :func:`owned_by` first.

API surface (all return plain dicts, JSON columns decoded):

Rooms      create_room / get_room / list_rooms / search_rooms /
           update_room / archive_room / unarchive_room / owned_by
Members    upsert_member / get_member / list_members / update_member /
           remove_member
Timeline   append_message (transactional monotonic ``seq``, content_hash,
           idempotency-key replay returns the existing row) /
           list_messages / get_message
Tasks      create_task (envelope JSON, idempotency-key replay) / get_task /
           list_tasks / transition_task (state machine + CAS on
           ``state_version``; InvalidTransition / StateVersionConflict) /
           board ( §2.13 columns, enriched cards)
Events     append_event / list_events   (per-agent tool activity, §2.2)
Ledger     record_ledger / list_ledger / ledger_aggregate (§2.5.1 counters:
           coordination steps, activations, harness turns, tokens — per
           room / chain / task, with by-agent breakdown)
Checkpoints record_checkpoint / get_checkpoint / list_checkpoints /
           update_checkpoint (§2.15 record only; rollback procedure is a
           later partition)
Digests    save_digest (version assigned transactionally) /
           get_latest_digest / list_digests; building lives in digest.py

Task state machine (§2.6), see ``TRANSITIONS``::

    proposed -> assigned -> accepted -> in_progress -> done -> verifying
    in_progress <-> blocked          verifying -> approved | rejected
    rejected -> assigned | in_progress   (rework; cycle incremented on reject)
    any non-terminal -> cancelled | failed | timed_out
    approved / cancelled / failed / timed_out are terminal.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from typing import Any

from ... import db
from ..chat.store import normalize_permission_mode

AGENTS = ("hermes", "claude", "codex")
AUTHORS = ("dominic", "hermes", "claude", "codex", "system")
MESSAGE_KINDS = ("text", "delegation", "plan", "tool_group", "approval",
                 "result", "status", "system_note")
TASK_TYPES = ("implement", "review", "investigate", "fix")
ROOM_STATUSES = ("active", "paused", "archived")
MEMBER_STATUSES = ("idle", "active", "blocked", "offline", "failed")
LEDGER_KINDS = ("coordination_step", "activation", "harness_turn", "turn")
CHECKPOINT_KINDS = ("git", "snapshot")
ROLLBACK_STATES = ("available", "pre_rollback", "rolled_back", "superseded")

TASK_STATES = ("proposed", "assigned", "accepted", "in_progress", "blocked",
               "done", "verifying", "approved", "rejected",
               "cancelled", "failed", "timed_out")
TERMINAL_STATES = frozenset({"approved", "cancelled", "failed", "timed_out"})
_ABORT = frozenset({"cancelled", "failed", "timed_out"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"assigned"}) | _ABORT,
    "assigned": frozenset({"accepted"}) | _ABORT,
    "accepted": frozenset({"in_progress", "blocked"}) | _ABORT,
    "in_progress": frozenset({"blocked", "done"}) | _ABORT,
    "blocked": frozenset({"in_progress"}) | _ABORT,
    "done": frozenset({"verifying"}) | _ABORT,
    "verifying": frozenset({"approved", "rejected"}) | _ABORT,
    # Rejected work re-enters the pipeline for the next review cycle.
    "rejected": frozenset({"assigned", "in_progress"}) | _ABORT,
    "approved": frozenset(),
    "cancelled": frozenset(),
    "failed": frozenset(),
    "timed_out": frozenset(),
}

# §2.13 board columns (locked) and state -> column mapping. ``rejected``
# is not in the spec's mapping; it is rework awaiting reassignment, so it
# sits in Pending until it moves back to assigned/in_progress.
BOARD_COLUMNS = ("Pending", "In progress", "Awaiting review", "Blocked",
                 "Completed", "Failed")
BOARD_MAP: dict[str, str] = {
    "proposed": "Pending", "assigned": "Pending", "accepted": "Pending",
    "rejected": "Pending",
    "in_progress": "In progress",
    "done": "Awaiting review", "verifying": "Awaiting review",
    "blocked": "Blocked",
    "approved": "Completed",
    "failed": "Failed", "timed_out": "Failed", "cancelled": "Failed",
}

# Room budget defaults (§2.5.1/§2.6): soft pause / hard stop coordination
# steps per chain, review cycles, warn-only token level (0 = unset).
DEFAULT_BUDGETS: dict[str, Any] = {
    "coordination_soft": 12,
    "coordination_hard": 20,
    "max_review_cycles": 3,
    "token_warn": 0,
}


class RoomError(Exception):
    """Base for room-store errors."""


class InvalidTransition(RoomError, ValueError):
    """Task state transition not allowed by the §2.6 state machine."""


class StateVersionConflict(RoomError):
    """CAS failure: task state_version moved since the caller read it."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS room (
    id               TEXT PRIMARY KEY,
    owner            TEXT NOT NULL DEFAULT '',
    title            TEXT NOT NULL DEFAULT '',
    cwd              TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'active',
    permission_modes TEXT NOT NULL DEFAULT '{}',
    budgets          TEXT NOT NULL DEFAULT '{}',
    plan             TEXT NOT NULL DEFAULT '[]',
    pinned_decisions TEXT NOT NULL DEFAULT '[]',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    archived_at      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_room_owner ON room(owner, updated_at DESC);
CREATE TABLE IF NOT EXISTS room_member (
    id              TEXT PRIMARY KEY,
    room_id         TEXT NOT NULL,
    agent           TEXT NOT NULL,
    chat_session_id TEXT NOT NULL DEFAULT '',
    role            TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'idle',
    model           TEXT NOT NULL DEFAULT '',
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    UNIQUE(room_id, agent)
);
CREATE TABLE IF NOT EXISTS room_message (
    id              TEXT PRIMARY KEY,
    room_id         TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    author          TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'text',
    body            TEXT NOT NULL DEFAULT '',
    mentions        TEXT NOT NULL DEFAULT '[]',
    task_id         TEXT NOT NULL DEFAULT '',
    reply_to        TEXT NOT NULL DEFAULT '',
    session_id      TEXT NOT NULL DEFAULT '',
    turn_id         TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL DEFAULT '',
    content_hash    TEXT NOT NULL DEFAULT '',
    ts              INTEGER NOT NULL,
    UNIQUE(room_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_room_message_room ON room_message(room_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_message_idem
    ON room_message(room_id, idempotency_key) WHERE idempotency_key != '';
CREATE TABLE IF NOT EXISTS room_task (
    id              TEXT PRIMARY KEY,
    room_id         TEXT NOT NULL,
    chain_id        TEXT NOT NULL DEFAULT '',
    parent_task_id  TEXT NOT NULL DEFAULT '',
    type            TEXT NOT NULL DEFAULT 'implement',
    from_agent      TEXT NOT NULL DEFAULT '',
    to_agent        TEXT NOT NULL DEFAULT '',
    intent          TEXT NOT NULL DEFAULT '',
    objective       TEXT NOT NULL DEFAULT '',
    envelope        TEXT NOT NULL DEFAULT '{}',
    state           TEXT NOT NULL DEFAULT 'proposed',
    state_version   INTEGER NOT NULL DEFAULT 0,
    cycle           INTEGER NOT NULL DEFAULT 0,
    idempotency_key TEXT NOT NULL DEFAULT '',
    blocker         TEXT NOT NULL DEFAULT '{}',
    result          TEXT NOT NULL DEFAULT '{}',
    verdict         TEXT NOT NULL DEFAULT '{}',
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    state_changed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_room_task_room ON room_task(room_id, state);
CREATE INDEX IF NOT EXISTS idx_room_task_chain ON room_task(room_id, chain_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_task_idem
    ON room_task(room_id, idempotency_key) WHERE idempotency_key != '';
CREATE TABLE IF NOT EXISTS room_event (
    id         TEXT PRIMARY KEY,
    room_id    TEXT NOT NULL,
    agent      TEXT NOT NULL DEFAULT '',
    task_id    TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    turn_id    TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    status     TEXT NOT NULL DEFAULT '',
    text       TEXT NOT NULL DEFAULT '',
    meta       TEXT NOT NULL DEFAULT '{}',
    seq        INTEGER NOT NULL,
    ts         INTEGER NOT NULL,
    UNIQUE(room_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_room_event_room ON room_event(room_id, seq);
CREATE TABLE IF NOT EXISTS room_ledger (
    id            TEXT PRIMARY KEY,
    room_id       TEXT NOT NULL,
    chain_id      TEXT NOT NULL DEFAULT '',
    task_id       TEXT NOT NULL DEFAULT '',
    agent         TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL,
    tokens_in     INTEGER NOT NULL DEFAULT 0,
    tokens_out    INTEGER NOT NULL DEFAULT 0,
    tool_calls    INTEGER NOT NULL DEFAULT 0,
    harness_turns INTEGER NOT NULL DEFAULT 0,
    wall_clock_ms INTEGER NOT NULL DEFAULT 0,
    model         TEXT NOT NULL DEFAULT '',
    provider      TEXT NOT NULL DEFAULT '',
    outcome       TEXT NOT NULL DEFAULT '',
    meta          TEXT NOT NULL DEFAULT '{}',
    ts            INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_room_ledger_room ON room_ledger(room_id, ts);
CREATE INDEX IF NOT EXISTS idx_room_ledger_chain ON room_ledger(room_id, chain_id);
CREATE TABLE IF NOT EXISTS room_checkpoint (
    id             TEXT PRIMARY KEY,
    room_id        TEXT NOT NULL,
    task_id        TEXT NOT NULL DEFAULT '',
    ref            TEXT NOT NULL DEFAULT '',
    kind           TEXT NOT NULL DEFAULT 'git',
    diff_stats     TEXT NOT NULL DEFAULT '{}',
    summary        TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT '',
    rollback_state TEXT NOT NULL DEFAULT 'available',
    created_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_room_checkpoint_room
    ON room_checkpoint(room_id, created_at);
CREATE TABLE IF NOT EXISTS room_digest (
    id         TEXT PRIMARY KEY,
    room_id    TEXT NOT NULL,
    version    INTEGER NOT NULL,
    source_seq INTEGER NOT NULL DEFAULT 0,
    content    TEXT NOT NULL DEFAULT '',
    data       TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL,
    UNIQUE(room_id, version)
);
"""


def init_room_tables() -> None:
    """Create room tables if absent. Safe to call every boot."""
    with db.connect() as conn:
        conn.executescript(_SCHEMA)
        # Cascade semantics without FK rebuilds (same trick as chat store):
        # deleting a room row removes every child row.
        conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS trg_room_cascade
        AFTER DELETE ON room BEGIN
            DELETE FROM room_member WHERE room_id = OLD.id;
            DELETE FROM room_message WHERE room_id = OLD.id;
            DELETE FROM room_task WHERE room_id = OLD.id;
            DELETE FROM room_event WHERE room_id = OLD.id;
            DELETE FROM room_ledger WHERE room_id = OLD.id;
            DELETE FROM room_checkpoint WHERE room_id = OLD.id;
            DELETE FROM room_digest WHERE room_id = OLD.id;
        END;
        """)


def _uid(prefix: str = "") -> str:
    return prefix + uuid.uuid4().hex


def _now() -> int:
    return int(time.time())


def _json(value: Any, fallback: Any) -> Any:
    try:
        out = json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        return fallback
    return out if isinstance(out, type(fallback)) else fallback


def _dump(value: Any) -> str:
    return json.dumps(value if value is not None else {}, separators=(",", ":"))


def _touch(conn: sqlite3.Connection, room_id: str, ts: int) -> None:
    conn.execute("UPDATE room SET updated_at=? WHERE id=?", (ts, room_id))


def _require_room(conn: sqlite3.Connection, room_id: str) -> None:
    if conn.execute("SELECT 1 FROM room WHERE id=?",
                    (room_id,)).fetchone() is None:
        raise RoomError(f"unknown room: {room_id}")


# ---------------------------------------------------------------------------
# Rooms
# ---------------------------------------------------------------------------
def _room_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d.pop("owner", None)  # never echo the owner digest to clients
    d["permission_modes"] = _json(d.get("permission_modes"), {})
    budgets = dict(DEFAULT_BUDGETS)
    budgets.update(_json(d.get("budgets"), {}))
    d["budgets"] = budgets
    d["plan"] = _json(d.get("plan"), [])
    d["pinned_decisions"] = _json(d.get("pinned_decisions"), [])
    return d


def _clean_permission_modes(modes: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for agent, mode in (modes or {}).items():
        if agent in AGENTS and mode:
            out[agent] = normalize_permission_mode(str(mode))
    return out


def create_room(title: str = "", cwd: str = "", owner: str = "",
                budgets: dict[str, Any] | None = None,
                permission_modes: dict[str, Any] | None = None,
                status: str = "active") -> dict[str, Any]:
    """Create a folder-bound room. ``cwd`` is the shared working folder."""
    if status not in ROOM_STATUSES or status == "archived":
        raise ValueError(f"invalid room status: {status!r}")
    rid, ts = _uid(), _now()
    merged = dict(DEFAULT_BUDGETS)
    merged.update(budgets or {})
    with db.write_lock() as conn:
        conn.execute(
            "INSERT INTO room (id,owner,title,cwd,status,permission_modes,"
            "budgets,plan,pinned_decisions,created_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (rid, owner or "", (title or "")[:300], (cwd or "")[:4096], status,
             _dump(_clean_permission_modes(permission_modes)), _dump(merged),
             "[]", "[]", ts, ts))
    return get_room(rid)  # type: ignore[return-value]


def _is_owner(stored: str, owner: str) -> bool:
    # Same fail-closed predicate as chat, minus the legacy-ownerless
    # adoption: rooms are new, every row is stamped at creation.
    return bool(owner) and bool(stored) and stored == owner


def get_room(room_id: str, owner: str = "") -> dict[str, Any] | None:
    """One room. With ``owner``, foreign rooms are invisible (None)."""
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM room WHERE id=?",
                           (room_id,)).fetchone()
    if row is None:
        return None
    if owner and not _is_owner(dict(row).get("owner") or "", owner):
        return None
    return _room_dict(row)


def owned_by(room_id: str, owner: str) -> bool:
    """True when ``owner`` owns the room. Fail closed on empty owner."""
    if not room_id or not owner:
        return False
    with db.connect() as conn:
        row = conn.execute("SELECT owner FROM room WHERE id=?",
                           (room_id,)).fetchone()
    return row is not None and _is_owner(dict(row)["owner"] or "", owner)


may_mutate = owned_by


def list_rooms(owner: str = "", include_archived: bool = False,
               status: str | None = None) -> list[dict[str, Any]]:
    """Rooms newest-activity first; archived hidden unless requested."""
    sql, params = "SELECT * FROM room WHERE 1=1", []
    if owner:
        sql += " AND owner=?"
        params.append(owner)
    if status:
        sql += " AND status=?"
        params.append(status)
    elif not include_archived:
        sql += " AND status != 'archived'"
    sql += " ORDER BY updated_at DESC"
    with db.connect() as conn:
        return [_room_dict(r) for r in conn.execute(sql, params)]


def search_rooms(owner: str, query: str, limit: int = 30,
                 include_archived: bool = False) -> list[dict[str, Any]]:
    """Title + timeline + task search over the caller's rooms (§2.2).

    One snippet per room (first matching message, else task intent).
    LIKE wildcards in the query are escaped, as in chat search.
    """
    q = (query or "").strip()[:200]
    if len(q) < 2 or not owner:
        return []
    limit = max(1, min(int(limit or 30), 50))
    pat = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
        .replace("_", "\\_") + "%"
    sql = (
        "SELECT r.* FROM room r WHERE r.owner=? "
        + ("" if include_archived else "AND r.status != 'archived' ")
        + "AND (LOWER(r.title) LIKE LOWER(?) ESCAPE '\\' "
        "OR EXISTS (SELECT 1 FROM room_message m WHERE m.room_id=r.id "
        "AND LOWER(m.body) LIKE LOWER(?) ESCAPE '\\') "
        "OR EXISTS (SELECT 1 FROM room_task t WHERE t.room_id=r.id "
        "AND (LOWER(t.intent) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(t.objective) LIKE LOWER(?) ESCAPE '\\'))) "
        "ORDER BY r.updated_at DESC LIMIT ?")
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(sql, (owner, pat, pat, pat, pat, limit))]
        out = []
        for row in rows:
            room = _room_dict(row)
            title_hit = q.lower() in (room["title"] or "").lower()
            room["match"] = "title" if title_hit else "content"
            room["snippet"] = ""
            hit = conn.execute(
                "SELECT body FROM room_message WHERE room_id=? "
                "AND LOWER(body) LIKE LOWER(?) ESCAPE '\\' "
                "ORDER BY seq ASC LIMIT 1", (room["id"], pat)).fetchone()
            text = str(hit["body"]) if hit else ""
            if not text:
                thit = conn.execute(
                    "SELECT intent FROM room_task WHERE room_id=? "
                    "AND LOWER(intent) LIKE LOWER(?) ESCAPE '\\' LIMIT 1",
                    (room["id"], pat)).fetchone()
                text = str(thit["intent"]) if thit else ""
            at = text.lower().find(q.lower())
            if at >= 0:
                lo, hi = max(0, at - 60), min(len(text), at + len(q) + 80)
                room["snippet"] = (("…" if lo else "")
                                   + " ".join(text[lo:hi].split())
                                   + ("…" if hi < len(text) else ""))
                if title_hit:
                    room["match"] = "title+content"
            out.append(room)
    return out


_UPDATABLE_ROOM = frozenset({"title", "cwd", "status", "budgets",
                             "permission_modes", "plan", "pinned_decisions"})


def update_room(room_id: str, owner: str = "", **fields: Any) -> bool:
    """Allowlisted room update. False when missing/foreign (owner given)."""
    bad = set(fields) - _UPDATABLE_ROOM
    if bad:
        raise ValueError(f"update_room: refusing column(s): "
                         f"{', '.join(sorted(bad))}")
    if not fields:
        return get_room(room_id, owner) is not None
    if "status" in fields and fields["status"] not in ROOM_STATUSES:
        raise ValueError(f"invalid room status: {fields['status']!r}")
    if "title" in fields:
        fields["title"] = str(fields["title"] or "")[:300]
    if "cwd" in fields:
        fields["cwd"] = str(fields["cwd"] or "")[:4096]
    if "budgets" in fields:
        merged = dict(DEFAULT_BUDGETS)
        merged.update(fields["budgets"] or {})
        fields["budgets"] = _dump(merged)
    if "permission_modes" in fields:
        fields["permission_modes"] = _dump(
            _clean_permission_modes(fields["permission_modes"]))
    for key in ("plan", "pinned_decisions"):
        if key in fields:
            fields[key] = _dump(list(fields[key] or []))
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.write_lock() as conn:
        if owner:
            cur = conn.execute(f"UPDATE room SET {cols} WHERE id=? AND owner=?",
                               (*fields.values(), room_id, owner))
        else:
            cur = conn.execute(f"UPDATE room SET {cols} WHERE id=?",
                               (*fields.values(), room_id))
        return bool(cur.rowcount)


def archive_room(room_id: str, owner: str = "") -> bool:
    """Archive: leaves the active list, all state retained (§2.2)."""
    ts = _now()
    with db.write_lock() as conn:
        sql = ("UPDATE room SET status='archived', archived_at=?, updated_at=? "
               "WHERE id=? AND status != 'archived'")
        params: tuple[Any, ...] = (ts, ts, room_id)
        if owner:
            sql += " AND owner=?"
            params += (owner,)
        return bool(conn.execute(sql, params).rowcount)


def unarchive_room(room_id: str, owner: str = "") -> bool:
    """Restore an archived room to active."""
    with db.write_lock() as conn:
        sql = ("UPDATE room SET status='active', archived_at=NULL, updated_at=? "
               "WHERE id=? AND status='archived'")
        params: tuple[Any, ...] = (_now(), room_id)
        if owner:
            sql += " AND owner=?"
            params += (owner,)
        return bool(conn.execute(sql, params).rowcount)


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------
def _member_dict(row: Any) -> dict[str, Any]:
    return dict(row)


def upsert_member(room_id: str, agent: str, chat_session_id: str = "",
                  role: str = "", status: str = "idle",
                  model: str = "") -> dict[str, Any]:
    """Add or refresh a room member (one row per agent per room)."""
    if agent not in AGENTS:
        raise ValueError(f"invalid agent: {agent!r}")
    if status not in MEMBER_STATUSES:
        raise ValueError(f"invalid member status: {status!r}")
    ts = _now()
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        conn.execute(
            "INSERT INTO room_member (id,room_id,agent,chat_session_id,role,"
            "status,model,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(room_id,agent) DO UPDATE SET "
            "chat_session_id=excluded.chat_session_id, role=excluded.role, "
            "status=excluded.status, model=excluded.model, "
            "updated_at=excluded.updated_at",
            (_uid(), room_id, agent, chat_session_id or "", (role or "")[:64],
             status, (model or "")[:200], ts, ts))
        _touch(conn, room_id, ts)
    return get_member(room_id, agent)  # type: ignore[return-value]


def get_member(room_id: str, agent: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM room_member WHERE room_id=? AND agent=?",
            (room_id, agent)).fetchone()
    return _member_dict(row) if row else None


def list_members(room_id: str) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM room_member WHERE room_id=? ORDER BY created_at, agent",
            (room_id,)).fetchall()
    return [_member_dict(r) for r in rows]


_UPDATABLE_MEMBER = frozenset({"chat_session_id", "role", "status", "model"})


def update_member(room_id: str, agent: str, **fields: Any) -> bool:
    bad = set(fields) - _UPDATABLE_MEMBER
    if bad:
        raise ValueError(f"update_member: refusing column(s): "
                         f"{', '.join(sorted(bad))}")
    if "status" in fields and fields["status"] not in MEMBER_STATUSES:
        raise ValueError(f"invalid member status: {fields['status']!r}")
    if not fields:
        return get_member(room_id, agent) is not None
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.write_lock() as conn:
        cur = conn.execute(
            f"UPDATE room_member SET {cols} WHERE room_id=? AND agent=?",
            (*fields.values(), room_id, agent))
        return bool(cur.rowcount)


def remove_member(room_id: str, agent: str) -> bool:
    with db.write_lock() as conn:
        return bool(conn.execute(
            "DELETE FROM room_member WHERE room_id=? AND agent=?",
            (room_id, agent)).rowcount)


# ---------------------------------------------------------------------------
# Timeline messages
# ---------------------------------------------------------------------------
def _message_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["mentions"] = _json(d.get("mentions"), [])
    return d


def content_hash(author: str, kind: str, body: str, task_id: str = "") -> str:
    """Stable hash of a timeline entry (repeat detection, §2.7)."""
    return hashlib.sha256(
        f"{author}\x00{kind}\x00{task_id}\x00{body}".encode()).hexdigest()


def append_message(room_id: str, author: str, kind: str = "text",
                   body: str = "", mentions: list[str] | None = None,
                   task_id: str = "", reply_to: str = "",
                   session_id: str = "", turn_id: str = "",
                   idempotency_key: str = "") -> dict[str, Any]:
    """Append one timeline entry; ``seq`` is assigned in the write txn.

    Replaying an ``idempotency_key`` returns the original row unchanged
    (no duplicate bubble, no new seq). Raises RoomError for unknown room.
    """
    if author not in AUTHORS:
        raise ValueError(f"invalid author: {author!r}")
    if kind not in MESSAGE_KINDS:
        raise ValueError(f"invalid message kind: {kind!r}")
    body = (body or "")[:1_000_000]
    mentions = [m for m in (mentions or []) if m in AUTHORS][:8]
    ts = _now()
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        if idempotency_key:
            row = conn.execute(
                "SELECT * FROM room_message WHERE room_id=? "
                "AND idempotency_key=?", (room_id, idempotency_key)).fetchone()
            if row is not None:
                return _message_dict(row)
        seq = int(conn.execute(
            "SELECT COALESCE(MAX(seq),0) AS n FROM room_message WHERE room_id=?",
            (room_id,)).fetchone()["n"]) + 1
        mid = _uid()
        conn.execute(
            "INSERT INTO room_message (id,room_id,seq,author,kind,body,"
            "mentions,task_id,reply_to,session_id,turn_id,idempotency_key,"
            "content_hash,ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (mid, room_id, seq, author, kind, body, _dump(mentions),
             task_id or "", reply_to or "", session_id or "", turn_id or "",
             idempotency_key or "",
             content_hash(author, kind, body, task_id or ""), ts))
        _touch(conn, room_id, ts)
        row = conn.execute("SELECT * FROM room_message WHERE id=?",
                           (mid,)).fetchone()
    return _message_dict(row)


def get_message(room_id: str, message_id: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM room_message WHERE room_id=? AND id=?",
            (room_id, message_id)).fetchone()
    return _message_dict(row) if row else None


def list_messages(room_id: str, after_seq: int = 0,
                  limit: int = 0) -> list[dict[str, Any]]:
    """Timeline oldest-first. With a cursor, the next ``limit`` after it;
    without one, the latest ``limit`` (still oldest-first)."""
    limit = max(0, min(int(limit or 0), 5000))
    with db.connect() as conn:
        if limit and after_seq:
            rows = conn.execute(
                "SELECT * FROM room_message WHERE room_id=? AND seq>? "
                "ORDER BY seq ASC LIMIT ?", (room_id, after_seq, limit))
        elif limit:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM room_message WHERE room_id=? "
                "ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC", (room_id, limit))
        else:
            rows = conn.execute(
                "SELECT * FROM room_message WHERE room_id=? AND seq>? "
                "ORDER BY seq ASC", (room_id, after_seq))
        return [_message_dict(r) for r in rows]


def max_message_seq(room_id: str) -> int:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq),0) AS n FROM room_message WHERE room_id=?",
            (room_id,)).fetchone()
    return int(row["n"])


# ---------------------------------------------------------------------------
# Tasks (§2.6 envelope + state machine, §2.13 board)
# ---------------------------------------------------------------------------
def _task_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    for key in ("envelope", "blocker", "result", "verdict"):
        d[key] = _json(d.get(key), {})
    d["board_column"] = BOARD_MAP.get(d["state"], "Pending")
    return d


def create_task(room_id: str, envelope: dict[str, Any], chain_id: str = "",
                parent_task_id: str = "") -> dict[str, Any]:
    """Persist a delegation envelope as a ``proposed`` task.

    Envelope keys per §2.6: type, from, to, intent, objective,
    scope_files, forbidden_paths, acceptance_criteria, context_refs,
    output_format, budget, review, idempotency_key. Stored verbatim as
    JSON (handover record, §2.14); hot fields are also columnised.
    Replaying an idempotency_key returns the existing task. Envelope
    *validation* (scope/budget/role) is the delegation partition's job —
    the store only rejects structurally unusable envelopes.
    """
    env = dict(envelope or {})
    ttype = str(env.get("type") or "implement")
    if ttype not in TASK_TYPES:
        raise ValueError(f"invalid task type: {ttype!r}")
    to_agent = str(env.get("to") or "")
    if to_agent not in AGENTS:
        raise ValueError(f"invalid task assignee: {to_agent!r}")
    from_agent = str(env.get("from") or "")
    if from_agent and from_agent not in AUTHORS:
        raise ValueError(f"invalid task delegator: {from_agent!r}")
    idem = str(env.get("idempotency_key") or "")[:200]
    ts = _now()
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        if idem:
            row = conn.execute(
                "SELECT * FROM room_task WHERE room_id=? AND idempotency_key=?",
                (room_id, idem)).fetchone()
            if row is not None:
                return _task_dict(row)
        tid = _uid("t_")
        env["task_id"] = tid
        env.setdefault("state_version", 0)
        try:
            conn.execute(
                "INSERT INTO room_task (id,room_id,chain_id,parent_task_id,"
                "type,from_agent,to_agent,intent,objective,envelope,state,"
                "state_version,cycle,idempotency_key,created_at,updated_at,"
                "state_changed_at) VALUES (?,?,?,?,?,?,?,?,?,?,"
                "'proposed',0,0,?,?,?,?)",
                (tid, room_id, chain_id or "", parent_task_id or "", ttype,
                 from_agent, to_agent, str(env.get("intent") or "")[:1000],
                 str(env.get("objective") or "")[:4000], _dump(env), idem,
                 ts, ts, ts))
        except sqlite3.IntegrityError:
            # Lost an idempotency race outside the lock: return the winner.
            row = conn.execute(
                "SELECT * FROM room_task WHERE room_id=? AND idempotency_key=?",
                (room_id, idem)).fetchone()
            if row is None:
                raise
            return _task_dict(row)
        _touch(conn, room_id, ts)
        row = conn.execute("SELECT * FROM room_task WHERE id=?",
                           (tid,)).fetchone()
    return _task_dict(row)


def get_task(task_id: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM room_task WHERE id=?",
                           (task_id,)).fetchone()
    return _task_dict(row) if row else None


def list_tasks(room_id: str, state: str | None = None,
               chain_id: str | None = None) -> list[dict[str, Any]]:
    sql, params = "SELECT * FROM room_task WHERE room_id=?", [room_id]
    if state:
        sql += " AND state=?"
        params.append(state)
    if chain_id is not None:
        sql += " AND chain_id=?"
        params.append(chain_id)
    sql += " ORDER BY created_at ASC, rowid ASC"
    with db.connect() as conn:
        return [_task_dict(r) for r in conn.execute(sql, params)]


def transition_task(task_id: str, to_state: str,
                    expected_version: int | None = None, *,
                    reason: str = "",
                    blocker: dict[str, Any] | None = None,
                    result: dict[str, Any] | None = None,
                    verdict: dict[str, Any] | None = None,
                    actor: str = "system") -> dict[str, Any]:
    """Move a task through the §2.6 state machine, CAS-guarded.

    ``expected_version`` is the ``state_version`` the caller read; a
    mismatch raises :class:`StateVersionConflict` and changes nothing.
    An illegal move raises :class:`InvalidTransition`. ``rejected``
    increments ``cycle``. ``blocker`` ({"reason","needs","from"}) is
    stored on entering ``blocked`` and cleared on leaving it; ``result``
    / ``verdict`` payloads are stored when supplied. Every transition is
    appended to room_event (handover lifecycle, §2.14) in the same txn.
    """
    if to_state not in TASK_STATES:
        raise InvalidTransition(f"unknown task state: {to_state!r}")
    ts = _now()
    with db.write_lock() as conn:
        row = conn.execute("SELECT * FROM room_task WHERE id=?",
                           (task_id,)).fetchone()
        if row is None:
            raise RoomError(f"unknown task: {task_id}")
        cur = dict(row)
        if (expected_version is not None
                and int(cur["state_version"]) != int(expected_version)):
            raise StateVersionConflict(
                f"task {task_id} at state_version {cur['state_version']}, "
                f"caller expected {expected_version}")
        if to_state not in TRANSITIONS[cur["state"]]:
            raise InvalidTransition(
                f"task {task_id}: {cur['state']} -> {to_state} not allowed")
        cycle = int(cur["cycle"]) + (1 if to_state == "rejected" else 0)
        new_blocker = _json(cur["blocker"], {})
        if to_state == "blocked":
            new_blocker = dict(blocker or {})
            if reason and "reason" not in new_blocker:
                new_blocker["reason"] = reason
        elif cur["state"] == "blocked":
            new_blocker = {}
        sets = ("state=?, state_version=state_version+1, cycle=?, blocker=?, "
                "updated_at=?, state_changed_at=?")
        params: list[Any] = [to_state, cycle, _dump(new_blocker), ts, ts]
        if result is not None:
            sets += ", result=?"
            params.append(_dump(result))
        if verdict is not None:
            sets += ", verdict=?"
            params.append(_dump(verdict))
        cur2 = conn.execute(
            f"UPDATE room_task SET {sets} WHERE id=? AND state_version=?",
            (*params, task_id, cur["state_version"]))
        if not cur2.rowcount:  # pragma: no cover - write_lock serialises
            raise StateVersionConflict(f"task {task_id} changed concurrently")
        _append_event(conn, cur["room_id"], actor, "task_transition",
                      task_id=task_id, status=to_state,
                      text=f"{cur['state']} -> {to_state}"
                           + (f": {reason}" if reason else ""),
                      meta={"from": cur["state"], "to": to_state,
                            "cycle": cycle, "reason": reason}, ts=ts)
        _touch(conn, cur["room_id"], ts)
        row = conn.execute("SELECT * FROM room_task WHERE id=?",
                           (task_id,)).fetchone()
    return _task_dict(row)


def board(room_id: str) -> dict[str, list[dict[str, Any]]]:
    """§2.13 task board: every column present, cards enriched with
    elapsed seconds, ledger token burn and latest checkpoint ref."""
    columns: dict[str, list[dict[str, Any]]] = {c: [] for c in BOARD_COLUMNS}
    tasks = list_tasks(room_id)
    if not tasks:
        return columns
    with db.connect() as conn:
        burn = {r["task_id"]: dict(r) for r in conn.execute(
            "SELECT task_id, SUM(tokens_in) AS tokens_in, "
            "SUM(tokens_out) AS tokens_out, SUM(tool_calls) AS tool_calls, "
            "SUM(harness_turns) AS harness_turns FROM room_ledger "
            "WHERE room_id=? AND task_id != '' GROUP BY task_id", (room_id,))}
        checkpoints: dict[str, dict[str, Any]] = {}
        for r in conn.execute(
                "SELECT * FROM room_checkpoint WHERE room_id=? "
                "ORDER BY created_at ASC, rowid ASC", (room_id,)):
            if r["task_id"]:
                checkpoints[r["task_id"]] = _checkpoint_dict(r)
    now = _now()
    for task in tasks:
        b = burn.get(task["id"], {})
        task["elapsed_s"] = max(0, (task["state_changed_at"]
                                    if task["state"] in TERMINAL_STATES
                                    else now) - task["created_at"])
        task["tokens_in"] = int(b.get("tokens_in") or 0)
        task["tokens_out"] = int(b.get("tokens_out") or 0)
        task["tool_calls"] = int(b.get("tool_calls") or 0)
        task["harness_turns"] = int(b.get("harness_turns") or 0)
        cp = checkpoints.get(task["id"])
        task["checkpoint_id"] = cp["id"] if cp else ""
        task["checkpoint_ref"] = cp["ref"] if cp else ""
        task["muted"] = task["state"] == "cancelled"  # §2.13
        columns[task["board_column"]].append(task)
    return columns


# ---------------------------------------------------------------------------
# Events (per-agent tool activity)
# ---------------------------------------------------------------------------
def _event_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["meta"] = _json(d.get("meta"), {})
    return d


def _append_event(conn: sqlite3.Connection, room_id: str, agent: str,
                  kind: str, task_id: str = "", session_id: str = "",
                  turn_id: str = "", name: str = "", status: str = "",
                  text: str = "", meta: dict[str, Any] | None = None,
                  ts: int | None = None) -> dict[str, Any]:
    """Insert inside the caller's write transaction (seq allocated here)."""
    seq = int(conn.execute(
        "SELECT COALESCE(MAX(seq),0) AS n FROM room_event WHERE room_id=?",
        (room_id,)).fetchone()["n"]) + 1
    eid, stamp = _uid(), ts or _now()
    conn.execute(
        "INSERT INTO room_event (id,room_id,agent,task_id,session_id,turn_id,"
        "kind,name,status,text,meta,seq,ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid, room_id, agent or "", task_id or "", session_id or "",
         turn_id or "", kind, (name or "")[:200], (status or "")[:64],
         (text or "")[:65536], _dump(meta or {}), seq, stamp))
    return {"id": eid, "room_id": room_id, "agent": agent, "task_id": task_id,
            "session_id": session_id, "turn_id": turn_id, "kind": kind,
            "name": name, "status": status, "text": text,
            "meta": meta or {}, "seq": seq, "ts": stamp}


def append_event(room_id: str, agent: str, kind: str, task_id: str = "",
                 session_id: str = "", turn_id: str = "", name: str = "",
                 status: str = "", text: str = "",
                 meta: dict[str, Any] | None = None) -> dict[str, Any]:
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        return _append_event(conn, room_id, agent, kind, task_id, session_id,
                             turn_id, name, status, text, meta)


def list_events(room_id: str, after_seq: int = 0, limit: int = 0,
                task_id: str = "", agent: str = "") -> list[dict[str, Any]]:
    limit = max(0, min(int(limit or 0), 5000))
    sql = "SELECT * FROM room_event WHERE room_id=? AND seq>?"
    params: list[Any] = [room_id, after_seq]
    if task_id:
        sql += " AND task_id=?"
        params.append(task_id)
    if agent:
        sql += " AND agent=?"
        params.append(agent)
    sql += " ORDER BY seq ASC"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    with db.connect() as conn:
        return [_event_dict(r) for r in conn.execute(sql, params)]


# ---------------------------------------------------------------------------
# Ledger (§2.5.1 counters)
# ---------------------------------------------------------------------------
def _ledger_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["meta"] = _json(d.get("meta"), {})
    return d


def record_ledger(room_id: str, kind: str, agent: str = "",
                  task_id: str = "", chain_id: str = "",
                  tokens_in: int = 0, tokens_out: int = 0,
                  tool_calls: int = 0, harness_turns: int = 0,
                  wall_clock_ms: int = 0, model: str = "",
                  provider: str = "", outcome: str = "",
                  meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """One accounting row. ``kind`` is the §2.5.1 counter it feeds:
    coordination_step / activation / harness_turn (``turn`` = a completed
    agent turn carrying tokens/tool calls without a counter claim)."""
    if kind not in LEDGER_KINDS:
        raise ValueError(f"invalid ledger kind: {kind!r}")
    lid, ts = _uid(), _now()
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        conn.execute(
            "INSERT INTO room_ledger (id,room_id,chain_id,task_id,agent,kind,"
            "tokens_in,tokens_out,tool_calls,harness_turns,wall_clock_ms,"
            "model,provider,outcome,meta,ts) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (lid, room_id, chain_id or "", task_id or "", agent or "", kind,
             max(0, int(tokens_in or 0)), max(0, int(tokens_out or 0)),
             max(0, int(tool_calls or 0)), max(0, int(harness_turns or 0)),
             max(0, int(wall_clock_ms or 0)), (model or "")[:200],
             (provider or "")[:100], (outcome or "")[:64],
             _dump(meta or {}), ts))
        row = conn.execute("SELECT * FROM room_ledger WHERE id=?",
                           (lid,)).fetchone()
    return _ledger_dict(row)


def list_ledger(room_id: str, chain_id: str | None = None,
                task_id: str | None = None,
                limit: int = 500) -> list[dict[str, Any]]:
    sql, params = "SELECT * FROM room_ledger WHERE room_id=?", [room_id]
    if chain_id is not None:
        sql += " AND chain_id=?"
        params.append(chain_id)
    if task_id is not None:
        sql += " AND task_id=?"
        params.append(task_id)
    sql += " ORDER BY ts ASC, rowid ASC LIMIT ?"
    params.append(max(1, min(int(limit or 500), 5000)))
    with db.connect() as conn:
        return [_ledger_dict(r) for r in conn.execute(sql, params)]


def ledger_aggregate(room_id: str, chain_id: str | None = None,
                     task_id: str | None = None) -> dict[str, Any]:
    """Counter totals for a room, one chain, or one task (§2.5.1).

    coordination_steps / activations count rows of that kind;
    harness_turns, tokens, tool_calls, wall_clock_ms sum across rows.
    Includes a by_agent breakdown of the same fields.
    """
    where, params = "room_id=?", [room_id]
    if chain_id is not None:
        where += " AND chain_id=?"
        params.append(chain_id)
    if task_id is not None:
        where += " AND task_id=?"
        params.append(task_id)
    sums = ("COUNT(*) AS rows, "
            "SUM(kind='coordination_step') AS coordination_steps, "
            "SUM(kind='activation') AS activations, "
            "SUM(harness_turns) AS harness_turns, "
            "SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, "
            "SUM(tool_calls) AS tool_calls, "
            "SUM(wall_clock_ms) AS wall_clock_ms")
    with db.connect() as conn:
        total = dict(conn.execute(
            f"SELECT {sums} FROM room_ledger WHERE {where}", params).fetchone())
        by_agent = {r["agent"]: {k: int(r[k] or 0) for k in r.keys()
                                 if k != "agent"}
                    for r in conn.execute(
                        f"SELECT agent, {sums} FROM room_ledger "
                        f"WHERE {where} GROUP BY agent", params)}
    out = {k: int(v or 0) for k, v in total.items()}
    out["tokens_total"] = out["tokens_in"] + out["tokens_out"]
    for agent in by_agent.values():
        agent["tokens_total"] = agent["tokens_in"] + agent["tokens_out"]
    out["by_agent"] = by_agent
    return out


# ---------------------------------------------------------------------------
# Checkpoints (§2.15 records)
# ---------------------------------------------------------------------------
def _checkpoint_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["diff_stats"] = _json(d.get("diff_stats"), {})
    return d


def record_checkpoint(room_id: str, task_id: str = "", ref: str = "",
                      kind: str = "git",
                      diff_stats: dict[str, Any] | None = None,
                      summary: str = "", created_by: str = "",
                      rollback_state: str = "available") -> dict[str, Any]:
    if kind not in CHECKPOINT_KINDS:
        raise ValueError(f"invalid checkpoint kind: {kind!r}")
    if rollback_state not in ROLLBACK_STATES:
        raise ValueError(f"invalid rollback state: {rollback_state!r}")
    cid, ts = _uid(), _now()
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        conn.execute(
            "INSERT INTO room_checkpoint (id,room_id,task_id,ref,kind,"
            "diff_stats,summary,created_by,rollback_state,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (cid, room_id, task_id or "", (ref or "")[:500], kind,
             _dump(diff_stats or {}), (summary or "")[:2000],
             (created_by or "")[:64], rollback_state, ts))
        _touch(conn, room_id, ts)
        row = conn.execute("SELECT * FROM room_checkpoint WHERE id=?",
                           (cid,)).fetchone()
    return _checkpoint_dict(row)


def get_checkpoint(checkpoint_id: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM room_checkpoint WHERE id=?",
                           (checkpoint_id,)).fetchone()
    return _checkpoint_dict(row) if row else None


def list_checkpoints(room_id: str,
                     task_id: str | None = None) -> list[dict[str, Any]]:
    sql, params = "SELECT * FROM room_checkpoint WHERE room_id=?", [room_id]
    if task_id is not None:
        sql += " AND task_id=?"
        params.append(task_id)
    sql += " ORDER BY created_at ASC, rowid ASC"
    with db.connect() as conn:
        return [_checkpoint_dict(r) for r in conn.execute(sql, params)]


def update_checkpoint(checkpoint_id: str, rollback_state: str = "",
                      summary: str | None = None) -> bool:
    fields: dict[str, Any] = {}
    if rollback_state:
        if rollback_state not in ROLLBACK_STATES:
            raise ValueError(f"invalid rollback state: {rollback_state!r}")
        fields["rollback_state"] = rollback_state
    if summary is not None:
        fields["summary"] = summary[:2000]
    if not fields:
        return get_checkpoint(checkpoint_id) is not None
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.write_lock() as conn:
        return bool(conn.execute(
            f"UPDATE room_checkpoint SET {cols} WHERE id=?",
            (*fields.values(), checkpoint_id)).rowcount)


# ---------------------------------------------------------------------------
# Digests (§2.16; building in digest.py)
# ---------------------------------------------------------------------------
def _digest_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["data"] = _json(d.get("data"), {})
    return d


def save_digest(room_id: str, content: str,
                data: dict[str, Any] | None = None,
                source_seq: int | None = None) -> dict[str, Any]:
    """Persist a new digest version (monotonic per room, assigned in txn).

    ``source_seq`` is the timeline seq the digest was derived from;
    defaults to the room's current max message seq.
    """
    ts = _now()
    with db.write_lock() as conn:
        _require_room(conn, room_id)
        if source_seq is None:
            source_seq = int(conn.execute(
                "SELECT COALESCE(MAX(seq),0) AS n FROM room_message "
                "WHERE room_id=?", (room_id,)).fetchone()["n"])
        version = int(conn.execute(
            "SELECT COALESCE(MAX(version),0) AS n FROM room_digest "
            "WHERE room_id=?", (room_id,)).fetchone()["n"]) + 1
        did = _uid()
        conn.execute(
            "INSERT INTO room_digest (id,room_id,version,source_seq,content,"
            "data,created_at) VALUES (?,?,?,?,?,?,?)",
            (did, room_id, version, int(source_seq), (content or "")[:65536],
             _dump(data or {}), ts))
        row = conn.execute("SELECT * FROM room_digest WHERE id=?",
                           (did,)).fetchone()
    return _digest_dict(row)


def get_latest_digest(room_id: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM room_digest WHERE room_id=? "
            "ORDER BY version DESC LIMIT 1", (room_id,)).fetchone()
    return _digest_dict(row) if row else None


def list_digests(room_id: str, limit: int = 20) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM room_digest WHERE room_id=? "
            "ORDER BY version DESC LIMIT ?",
            (room_id, max(1, min(int(limit or 20), 200)))).fetchall()
    return [_digest_dict(r) for r in rows]
