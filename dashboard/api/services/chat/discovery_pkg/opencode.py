"""OpenCode discovery provider.

OpenCode stores sessions in ``~/.local/share/opencode/opencode.db``
(``$XDG_DATA_HOME/opencode/opencode.db``). Two schemas exist in the
wild and a migrated DB can carry both:

* v1: ``session`` / ``message`` / ``part`` rows, transcript JSON in
  ``data`` (message role + part text).
* v2 (2.5.x, what the native installer ships): ``session_v2`` /
  ``session_message`` / ``session_part``. Message ``type`` is the role,
  user text lives in ``data.text``, assistant text in text parts, and
  ``title`` is often NULL until title generation lands — fall back to
  the first user message.

Reading only v1 made every v2 session invisible (query error swallowed
as "no sessions"). Read-only SQLite (``mode=ro`` + query_only); a
locked/absent/corrupt DB simply yields no sessions.
"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from .common import _home, _session, _truncate


def _db_path() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else _home() / ".local" / "share"
    return base / "opencode" / "opencode.db"


def _connect() -> sqlite3.Connection | None:
    path = _db_path()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def _opencode_files() -> list[Path]:
    path = _db_path()
    return [path] if path.is_file() else []


def _tables(conn: sqlite3.Connection) -> set[str]:
    try:
        return {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.Error:
        return set()


def _first_user_titles(conn: sqlite3.Connection, table: str,
                       ids: list[str]) -> dict[str, str]:
    """First user-message text per session (v2 title fallback)."""
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    try:
        rows = conn.execute(
            f"SELECT session_id, data FROM {table} WHERE type='user' "
            f"AND session_id IN ({marks}) ORDER BY time_created, id",
            ids).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, str] = {}
    for sid, raw in rows:
        if str(sid) in out:
            continue
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            continue
        text = data.get("text") if isinstance(data, dict) else ""
        if isinstance(text, str) and text.strip():
            out[str(sid)] = _truncate(text.strip())
    return out


def _discover_opencode(budget: int = 0) -> list[dict[str, Any]]:
    conn = _connect()
    if conn is None:
        return []
    limit = max(1, budget or 200)
    found: dict[str, dict[str, Any]] = {}
    try:
        tables = _tables(conn)
        # v2 first: on a migrated DB it is the live store; v1 rows for
        # the same id are the stale copy and must not shadow it.
        if "session_v2" in tables:
            try:
                rows = conn.execute(
                    "SELECT id, directory, title, time_updated "
                    "FROM session_v2 WHERE parent_id IS NULL "
                    "AND time_archived IS NULL "
                    "ORDER BY time_updated DESC LIMIT ?",
                    (limit,)).fetchall()
            except sqlite3.Error:
                rows = []
            titles = _first_user_titles(
                conn, "session_message",
                [str(r[0]) for r in rows if r[0] and not r[2]])
            for sid, directory, title, updated in rows:
                if not sid:
                    continue
                found[str(sid)] = _session(
                    sid=str(sid), agent="opencode",
                    title=_truncate(str(title or ""))
                    or titles.get(str(sid), "") or str(sid),
                    project=str(directory or ""), cwd=str(directory or ""),
                    updated_at=int((updated or 0) / 1000), resumable=True)
        if "session" in tables:
            try:
                rows = conn.execute(
                    "SELECT id, directory, title, time_updated FROM session "
                    "WHERE parent_id IS NULL "
                    "ORDER BY time_updated DESC LIMIT ?",
                    (limit,)).fetchall()
            except sqlite3.Error:
                rows = []
            for sid, directory, title, updated in rows:
                if not sid or str(sid) in found:
                    continue
                found[str(sid)] = _session(
                    sid=str(sid), agent="opencode",
                    title=_truncate(str(title or "")) or str(sid),
                    project=str(directory or ""), cwd=str(directory or ""),
                    updated_at=int((updated or 0) / 1000), resumable=True)
    finally:
        conn.close()
    return sorted(found.values(),
                  key=lambda r: r.get("updated_at") or 0, reverse=True)[:limit]


def _read_opencode(session_id: str) -> list[dict[str, Any]]:
    conn = _connect()
    if conn is None:
        return []
    try:
        tables = _tables(conn)
        if "session_message" in tables:
            rows = _read_v2(conn, session_id)
            if rows:
                return rows
        if "message" in tables:
            return _read_v1(conn, session_id)
        return []
    finally:
        conn.close()


def _read_v2(conn: sqlite3.Connection,
             session_id: str) -> list[dict[str, Any]]:
    try:
        messages = conn.execute(
            "SELECT id, type, time_created, data FROM session_message "
            "WHERE session_id = ? AND type IN ('user','assistant') "
            "ORDER BY seq, time_created, id LIMIT 2000",
            (session_id,)).fetchall()
        parts = conn.execute(
            "SELECT message_id, data FROM session_part "
            "WHERE session_id = ? AND type = 'text' "
            "ORDER BY ordinal, time_created LIMIT 20000",
            (session_id,)).fetchall()
    except sqlite3.Error:
        return []
    text_by_message: dict[str, list[str]] = {}
    for message_id, raw in parts:
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            continue
        if isinstance(data, dict):
            piece = data.get("text")
            if isinstance(piece, str) and piece.strip():
                text_by_message.setdefault(str(message_id), []).append(piece)
    out: list[dict[str, Any]] = []
    for mid, role, created, raw in messages:
        content = ""
        if role == "user":
            try:
                data = json.loads(raw or "{}")
            except ValueError:
                data = {}
            text = data.get("text") if isinstance(data, dict) else ""
            content = text.strip() if isinstance(text, str) else ""
        if not content:
            content = "\n".join(text_by_message.get(str(mid), [])).strip()
        if not content:
            continue
        out.append({"role": role, "content": content,
                    "ts": int((created or 0) / 1000)})
    return out


def _read_v1(conn: sqlite3.Connection,
             session_id: str) -> list[dict[str, Any]]:
    try:
        messages = conn.execute(
            "SELECT id, time_created, data FROM message "
            "WHERE session_id = ? ORDER BY time_created, id LIMIT 2000",
            (session_id,)).fetchall()
        parts = conn.execute(
            "SELECT message_id, data FROM part WHERE session_id = ? "
            "ORDER BY time_created, id LIMIT 20000",
            (session_id,)).fetchall()
    except sqlite3.Error:
        return []
    text_by_message: dict[str, list[str]] = {}
    for message_id, raw in parts:
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("type") == "text":
            piece = data.get("text")
            if isinstance(piece, str) and piece.strip():
                text_by_message.setdefault(str(message_id), []).append(piece)
    out: list[dict[str, Any]] = []
    for mid, created, raw in messages:
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            continue
        role = data.get("role") if isinstance(data, dict) else ""
        if role not in ("user", "assistant"):
            continue
        content = "\n".join(text_by_message.get(str(mid), [])).strip()
        if not content:
            continue
        out.append({"role": role, "content": content,
                    "ts": int((created or 0) / 1000)})
    return out
