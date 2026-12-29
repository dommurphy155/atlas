"""OpenCode discovery provider.

OpenCode 1.x stores sessions in ``~/.local/share/opencode/opencode.db``
(``$XDG_DATA_HOME/opencode/opencode.db``): ``session`` rows carry
id/directory/title/time_updated, ``message`` + ``part`` rows carry the
transcript as JSON ``data``. Read-only SQLite (``mode=ro`` + query_only);
a locked/absent/corrupt DB simply yields no sessions.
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


def _discover_opencode(budget: int = 0) -> list[dict[str, Any]]:
    conn = _connect()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT id, directory, title, time_updated FROM session "
            "WHERE parent_id IS NULL ORDER BY time_updated DESC LIMIT ?",
            (max(1, budget or 200),),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for sid, directory, title, updated in rows:
        if not sid:
            continue
        out.append(_session(
            sid=str(sid), agent="opencode",
            title=_truncate(str(title or "")) or str(sid),
            project=str(directory or ""), cwd=str(directory or ""),
            updated_at=int((updated or 0) / 1000), resumable=True,
        ))
    return out


def _read_opencode(session_id: str) -> list[dict[str, Any]]:
    conn = _connect()
    if conn is None:
        return []
    try:
        messages = conn.execute(
            "SELECT id, time_created, data FROM message "
            "WHERE session_id = ? ORDER BY time_created, id LIMIT 2000",
            (session_id,),
        ).fetchall()
        parts = conn.execute(
            "SELECT message_id, data FROM part WHERE session_id = ? "
            "ORDER BY time_created, id LIMIT 20000",
            (session_id,),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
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
