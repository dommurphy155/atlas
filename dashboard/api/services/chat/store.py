"""Chat workspace persistence — additive tables, created IF NOT EXISTS.

Kept in its own module so ``db.py``'s existing schema is untouched. Imported
from ``db.init_db()`` via one guarded call.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional

from ... import db

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_session (
    id          TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    cwd         TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'idle',
    agent_ref   TEXT NOT NULL DEFAULT '',
    turn_id     TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_message (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_message_session ON chat_message(session_id, ts);
-- Normalised agent activity (tool calls, results, status, errors). Kept apart
-- from chat_message so a tool call is never rendered as conversation text.
CREATE TABLE IF NOT EXISTS chat_event (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    turn_id     TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    meta        TEXT NOT NULL DEFAULT '',
    seq         INTEGER NOT NULL,
    ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_event_session ON chat_event(session_id, seq);
CREATE TABLE IF NOT EXISTS chat_notification (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    agent       TEXT NOT NULL DEFAULT '',
    session_id  TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    ts          INTEGER NOT NULL,
    read        INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chat_setting (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""


def init_chat_tables() -> None:
    """Create chat tables if absent. Safe to call every boot."""
    with db.connect() as conn:
        conn.executescript(_SCHEMA)
        # Additive migrations for databases created before these columns existed.
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_session)")}
        if "turn_id" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN turn_id TEXT "
                         "NOT NULL DEFAULT ''")
        # Per-row ownership: sessions are stamped with the creating session
        # cookie so one admin session cannot read/rename another's transcript.
        if "owner" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN owner TEXT "
                         "NOT NULL DEFAULT ''")


def _uid() -> str:
    return uuid.uuid4().hex


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(agent: str, title: str = "", model: str = "",
                   cwd: str = "", owner: str = "") -> Dict[str, Any]:
    sid = _uid()
    ts = _now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO chat_session (id,agent,title,model,cwd,status,"
            "agent_ref,created_at,updated_at,owner) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, agent, title or f"{agent} session", model, cwd, "idle",
             "", ts, ts, owner),
        )
    return get_session(sid)  # type: ignore[return-value]


def get_session(sid: str, owner: str = "") -> Optional[Dict[str, Any]]:
    """Read one session. When ``owner`` is given, foreign rows are invisible.

    An empty owner keeps the unscoped read for internal callers (discovery,
    the agent runtime) that already hold a session id.
    """
    with db.connect() as conn:
        if owner:
            row = conn.execute("SELECT * FROM chat_session WHERE id=? AND owner=?",
                               (sid, owner)).fetchone()
        else:
            row = conn.execute("SELECT * FROM chat_session WHERE id=?", (sid,)).fetchone()
    return dict(row) if row else None


def owned_by(sid: str, owner: str) -> bool:
    """True when ``owner`` created that session. Fail closed on empty owner."""
    if not sid or not owner:
        return False
    with db.connect() as conn:
        row = conn.execute("SELECT 1 FROM chat_session WHERE id=? AND owner=?",
                           (sid, owner)).fetchone()
    return row is not None


def list_sessions(agent: Optional[str] = None,
                  owner: str = "") -> List[Dict[str, Any]]:
    with db.connect() as conn:
        if owner:
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE owner=? ORDER BY updated_at DESC",
                (owner,)).fetchall()
        elif agent:
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE agent=? ORDER BY updated_at DESC",
                (agent,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_session ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def touch(sid: str, ts: Optional[int] = None) -> None:
    """Record activity at an explicit time.

    ``updated_at`` otherwise moves for any change (a rename, a status flip), so
    it cannot be used to order by real conversation activity. This sets both,
    with the caller's timestamp when the activity happened elsewhere (a CLI
    turn), so the row sorts by when the conversation actually last moved.
    """
    stamp = int(ts) if ts else _now()
    with db.connect() as conn:
        conn.execute("UPDATE chat_session SET updated_at=? WHERE id=?",
                     (stamp, sid))


def last_activity(sid: str) -> int:
    """Timestamp of the newest stored message, 0 when there are none."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(ts), 0) AS n FROM chat_message "
            "WHERE session_id=?", (sid,)).fetchone()
    return int(row["n"])


def update_session(sid: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.connect() as conn:
        conn.execute(f"UPDATE chat_session SET {cols} WHERE id=?",
                     (*fields.values(), sid))


def delete_session(sid: str) -> None:
    with db.write_lock() as conn:
        conn.execute("DELETE FROM chat_message WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM chat_event WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM chat_session WHERE id=?", (sid,))


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def add_message(session_id: str, role: str, content: str) -> Dict[str, Any]:
    mid = _uid()
    ts = _now()
    with db.write_lock() as conn:
        conn.execute(
            "INSERT INTO chat_message (id,session_id,role,content,ts) "
            "VALUES (?,?,?,?,?)", (mid, session_id, role, content, ts))
        # Keep the session's activity clock on the newest message, so ordering
        # reflects real conversation activity rather than the last rename.
        conn.execute("UPDATE chat_session SET updated_at=? WHERE id=?",
                     (ts, session_id))
    return {"id": mid, "session_id": session_id, "role": role,
            "content": content, "ts": ts}


def list_messages(session_id: str) -> List[Dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_message WHERE session_id=? ORDER BY ts ASC",
            (session_id,)).fetchall()
    return [dict(r) for r in rows]


def delete_messages(session_id: str, role: str) -> None:
    """Drop stored rows for one role — used to undo an optimistic user row."""
    with db.connect() as conn:
        conn.execute("DELETE FROM chat_message WHERE session_id=? AND role=?",
                     (session_id, role))


def dedupe_messages(session_id: str) -> int:
    """Collapse identical consecutive rows, keeping the earliest.

    A turn that is retried (or a history row adopted twice) can persist the same
    user prompt more than once; the transcript must show it once.
    """
    removed = 0
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id, role, content FROM chat_message WHERE session_id=? "
            "ORDER BY ts ASC, id ASC", (session_id,)).fetchall()
        seen: set = set()
        for r in rows:
            key = (r["role"], r["content"])
            if key in seen:
                conn.execute("DELETE FROM chat_message WHERE id=?", (r["id"],))
                removed += 1
            else:
                seen.add(key)
    return removed


# ---------------------------------------------------------------------------
# Events — normalised agent activity, ordered per session
# ---------------------------------------------------------------------------
def add_event(session_id: str, kind: str, text: str = "", name: str = "",
              status: str = "", meta: str = "", turn_id: str = "",
              seq: Optional[int] = None) -> Dict[str, Any]:
    """Append one event.

    ``seq`` is allocated inside the write transaction (``MAX(seq)+1`` under the
    same lock that inserts), so two concurrent writers cannot read the same
    maximum and produce a duplicate sequence number.
    """
    eid = _uid()
    ts = _now()
    with db.write_lock() as conn:
        if seq is None:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS n FROM chat_event "
                "WHERE session_id=?", (session_id,)).fetchone()
            seq = int(row["n"]) + 1
        conn.execute(
            "INSERT INTO chat_event (id,session_id,turn_id,kind,name,status,"
            "text,meta,seq,ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (eid, session_id, turn_id, kind, name, status, text, meta, seq, ts))
    return {"id": eid, "session_id": session_id, "turn_id": turn_id,
            "kind": kind, "name": name, "status": status, "text": text,
            "meta": meta, "seq": seq, "ts": ts}


def list_events(session_id: str, after_seq: int = 0) -> List[Dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_event WHERE session_id=? AND seq>? "
            "ORDER BY seq ASC",
            (session_id, after_seq)).fetchall()
    return [dict(r) for r in rows]


def clear_events(session_id: str) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM chat_event WHERE session_id=?", (session_id,))


def active_sessions() -> List[str]:
    """Session ids whose last turn never reported a terminal status."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id FROM chat_session WHERE status='active'").fetchall()
    return [r["id"] for r in rows]


def reconcile_active(exclude: Optional[set] = None) -> int:
    """Flip orphaned ``active`` rows to ``failed``. Returns how many changed.

    ``exclude`` holds sessions a live turn is driving in this process: their
    row is legitimately ``active`` and must not be reaped at boot.
    """
    skip = exclude or set()
    changed = 0
    for sid in active_sessions():
        if sid in skip:
            continue
        update_session(sid, status="failed", turn_id="")
        changed += 1
    return changed


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def add_notification(kind: str, title: str, body: str = "", agent: str = "",
                     session_id: str = "") -> Dict[str, Any]:
    nid = _uid()
    ts = _now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO chat_notification (id,kind,agent,session_id,title,body,"
            "ts,read) VALUES (?,?,?,?,?,?,?,0)",
            (nid, kind, agent, session_id, title, body, ts))
    return {"id": nid, "kind": kind, "agent": agent, "session_id": session_id,
            "title": title, "body": body, "ts": ts, "read": 0}


def list_notifications(limit: int = 50) -> List[Dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_notification ORDER BY ts DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def mark_notifications_read(ids: Optional[List[str]] = None) -> None:
    with db.connect() as conn:
        if ids:
            q = ",".join("?" for _ in ids)
            conn.execute(f"UPDATE chat_notification SET read=1 WHERE id IN ({q})",
                         tuple(ids))
        else:
            conn.execute("UPDATE chat_notification SET read=1")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
_SETTING_DEFAULTS = {
    "chat_default_agent": "claude",
    "chat_max_active": "8",
    "terminal_max": "6",
    "chat_session_retention_days": "30",
    "terminal_shell": "",
    "terminal_require_reauth": "true",
    # How much rope agents get: full | workspace | readonly. Product default is
    # full — an agent that cannot act is worse than no agent — but an operator
    # can tighten it without a code change.
    "chat_permission_mode": "full",
    "notifications_enabled": "true",
}


def prune(keep_days: Optional[int] = None) -> int:
    """Delete sessions older than the retention window. Returns rows removed.

    The retention setting existed with no consumer, so old conversations
    accumulated forever.
    """
    days = keep_days
    if days is None:
        try:
            days = int(get_settings().get("chat_session_retention_days", "30"))
        except (TypeError, ValueError):
            days = 30
    if days <= 0:
        return 0
    cutoff = _now() - days * 86400
    removed = 0
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id FROM chat_session WHERE updated_at < ?", (cutoff,)).fetchall()
        for r in rows:
            conn.execute("DELETE FROM chat_message WHERE session_id=?", (r["id"],))
            conn.execute("DELETE FROM chat_event WHERE session_id=?", (r["id"],))
            conn.execute("DELETE FROM chat_session WHERE id=?", (r["id"],))
            removed += 1
    return removed


def get_settings() -> Dict[str, str]:
    out = dict(_SETTING_DEFAULTS)
    with db.connect() as conn:
        for row in conn.execute("SELECT key,value FROM chat_setting").fetchall():
            out[row["key"]] = row["value"]
    return out


def set_settings(updates: Dict[str, str]) -> Dict[str, str]:
    with db.connect() as conn:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO chat_setting (key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    return get_settings()
