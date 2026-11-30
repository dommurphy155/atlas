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


def _uid() -> str:
    return uuid.uuid4().hex


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(agent: str, title: str = "", model: str = "",
                   cwd: str = "") -> Dict[str, Any]:
    sid = _uid()
    ts = _now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO chat_session (id,agent,title,model,cwd,status,"
            "agent_ref,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, agent, title or f"{agent} session", model, cwd, "idle",
             "", ts, ts),
        )
    return get_session(sid)  # type: ignore[return-value]


def get_session(sid: str) -> Optional[Dict[str, Any]]:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM chat_session WHERE id=?", (sid,)).fetchone()
    return dict(row) if row else None


def list_sessions(agent: Optional[str] = None) -> List[Dict[str, Any]]:
    with db.connect() as conn:
        if agent:
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE agent=? ORDER BY updated_at DESC",
                (agent,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_session ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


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
        conn.execute("DELETE FROM chat_session WHERE id=?", (sid,))


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def add_message(session_id: str, role: str, content: str) -> Dict[str, Any]:
    mid = _uid()
    ts = _now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO chat_message (id,session_id,role,content,ts) "
            "VALUES (?,?,?,?,?)", (mid, session_id, role, content, ts))
    return {"id": mid, "session_id": session_id, "role": role,
            "content": content, "ts": ts}


def list_messages(session_id: str) -> List[Dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_message WHERE session_id=? ORDER BY ts ASC",
            (session_id,)).fetchall()
    return [dict(r) for r in rows]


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
    "notifications_enabled": "true",
}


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
