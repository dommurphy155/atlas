"""Hermes discovery provider (split from discovery.py; re-exported by the package)."""
from __future__ import annotations

from .common import *  # noqa: F401,F403
from .common import (
    _CONVERSATION_ROLES,
    _HERMES_NON_SESSIONS,
    _WORKSPACE_PREFIX,
    _mtime,
    _newest_files,
    _open_readonly,
    _parse_ts,
    _roots,
    _resolve_opener,
    _session,
    _text_of,
    meta_cache_get,
    meta_cache_put,
    _truncate,
    hermes_base,
)

# --------------------------------------------------------------------------
# Hermes
# --------------------------------------------------------------------------


def _hermes_files() -> list[Path]:
    """``~/.hermes/sessions/*.json`` plus ``~/.hermes/profiles/<p>/sessions/*.json``.

    ``~/.hermes/sessions/sessions.json`` is a gateway routing index, not a
    transcript, and is skipped by name; unparseable JSON is skipped on read.
    """
    files: list[Path] = []
    for root in _roots("hermes"):
        try:
            if not root.is_dir():
                continue
            candidates = [p for p in root.glob("*.json") if p.is_file()]
            for profile in root.iterdir():
                sdir = profile / "sessions"
                if sdir.is_dir():
                    candidates.extend(p for p in sdir.glob("*.json") if p.is_file())
        except OSError:
            continue
        files.extend(p for p in candidates if p.name not in _HERMES_NON_SESSIONS)
    return files


def _hermes_strip_workspace(text: str) -> tuple[str, str]:
    """Split Hermes' leading ``[Workspace::v1: /cwd]`` marker off a message."""
    if not text.startswith(_WORKSPACE_PREFIX):
        return text, ""
    end = text.find("]")
    if end == -1:
        return text, ""
    inner = text[len(_WORKSPACE_PREFIX) : end].strip().strip(":").strip()
    return text[end + 1 :].strip(), inner


_HERMES_MAX_BYTES = 16 * 1024 * 1024


def _hermes_load(path: Path) -> dict[str, Any] | None:
    # Size-capped: a giant dump must not be slurped whole per list scan.
    try:
        if path.stat().st_size > _HERMES_MAX_BYTES:
            return None
        with _open_readonly(path) as fh:
            text = fh.read(_HERMES_MAX_BYTES + 1)
        if len(text) > _HERMES_MAX_BYTES:
            return None
        data = json.loads(text)
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _hermes_messages(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull ``request.body.messages`` out of a Hermes request dump.

    Dump shape::

        {"timestamp": "2026-10-13T22:51:16.698156",
         "session_id": "04671210207b", "reason": "...", "error": {...},
         "request": {"method": "POST", "url": "...", "headers": {...},
                     "body": {"model": "...", "messages": [
                         {"role": "system"|"user"|"assistant",
                          "content": "..."}]}}}
    """
    request = data.get("request")
    if not isinstance(request, dict):
        return []
    body = request.get("body")
    if not isinstance(body, dict):
        return []
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    return [m for m in messages if isinstance(m, dict)]


def _hermes_meta(path: Path,
                 data: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if data is None:
        data = _hermes_load(path)
    if data is None:
        return None
    sid = data.get("session_id")
    sid = sid if isinstance(sid, str) and sid else path.stem
    title = ""
    cwd = ""
    ts = _parse_ts(data.get("timestamp"))
    for message in _hermes_messages(data):
        if message.get("role") != "user":
            continue
        text, workspace = _hermes_strip_workspace(
            _text_of(message.get("content")).strip()
        )
        if workspace and not cwd:
            cwd = workspace
        if text:
            title = _truncate(text)
            break
    return {"id": sid, "cwd": cwd, "title": title, "ts": ts}



# --------------------------------------------------------------------------
# Hermes state.db — the real session store
# --------------------------------------------------------------------------
# `~/.hermes/sessions/*.json` are request *dumps* (error/retry artefacts),
# not the session list. Every actual session — CLI, ACP, dashboard
# `chat -q` (source "oneshot"), gateway — is a row in state.db
# `sessions` with its transcript in `messages`. Scanning only the dumps
# made dashboard-created Hermes sessions invisible here (and their cwd
# always ""), so they could not be listed or resumed from Atlas.

def _hermes_state_db() -> Path:
    return hermes_base() / "state.db"


def _hermes_state_conn():
    import sqlite3

    path = _hermes_state_db()
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def _hermes_columns(conn, table: str) -> set[str]:
    import sqlite3

    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _discover_hermes_state(budget: int = 0) -> list[dict[str, Any]]:
    """Sessions from state.db, newest first; [] when absent/unreadable.

    Schema-tolerant: older Hermes builds lack title/cwd/activity columns,
    and hidden/archived rows stay hidden exactly as in `hermes sessions`.
    """
    import sqlite3

    conn = _hermes_state_conn()
    if conn is None:
        return []
    limit = max(1, budget or 200)
    try:
        cols = _hermes_columns(conn, "sessions")
        if "id" not in cols:
            return []
        title = "title" if "title" in cols else "''"
        cwd = "cwd" if "cwd" in cols else "''"
        started = "started_at" if "started_at" in cols else "0"
        activity = "last_activity_at" if "last_activity_at" in cols else "NULL"
        where = []
        if "hidden" in cols:
            where.append("COALESCE(hidden,0)=0")
        if "archived" in cols:
            where.append("COALESCE(archived,0)=0")
        order = ("COALESCE(last_activity_at, started_at) DESC"
                 if {"last_activity_at", "started_at"} <= cols
                 else "started_at DESC" if "started_at" in cols else "id")
        sql = (f"SELECT id, {title}, {cwd}, {started}, {activity} "
               f"FROM sessions"
               + (" WHERE " + " AND ".join(where) if where else "")
               + f" ORDER BY {order} LIMIT ?")
        rows = conn.execute(sql, (limit,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for sid, title, cwd, started_at, last in rows:
        if not sid:
            continue
        out.append(_session(
            sid=str(sid), agent="hermes",
            title=_truncate(str(title or "")) or str(sid),
            project=str(cwd or ""), cwd=str(cwd or ""),
            updated_at=int(last or started_at or 0),
            resumable=True))
    return out


def _read_hermes_state(session_id: str) -> list[dict[str, Any]]:
    """Transcript from state.db `messages`; [] when not there."""
    import sqlite3

    conn = _hermes_state_conn()
    if conn is None:
        return []
    try:
        cols = _hermes_columns(conn, "messages")
        if not {"session_id", "role", "content"} <= cols:
            return []
        ts = "timestamp" if "timestamp" in cols else "0"
        order = "id" if "id" in cols else ts
        rows = conn.execute(
            f"SELECT role, content, {ts} FROM messages "
            f"WHERE session_id = ? AND role IN ('user','assistant') "
            f"ORDER BY {order} LIMIT 2000", (session_id,)).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    out = []
    for role, content, stamp in rows:
        text, _workspace = _hermes_strip_workspace(
            _text_of(content).strip() if not isinstance(content, str)
            else content.strip())
        if not text:
            continue
        out.append({"role": role, "content": text[:262144],
                    "ts": int(stamp or 0) if isinstance(stamp, (int, float))
                    else _parse_ts(stamp)})
    return out


def _discover_hermes(budget: int = 0) -> list[dict[str, Any]]:
    newest: dict[str, dict[str, Any]] = {}
    for path in _newest_files(_hermes_files(), budget):
        # Hermes meta parses the whole dump (up to 16MB); unchanged
        # dumps are never re-parsed on a refresh.
        meta = meta_cache_get("hermes", path)
        if meta is None:
            try:
                meta = _hermes_meta(path)
            except Exception:  # noqa: BLE001
                continue
            meta_cache_put("hermes", path, meta)
        if meta is None:
            continue
        sid = meta["id"]
        # The same session is re-dumped on every retry; keep the latest file.
        previous = newest.get(sid)
        updated = meta.get("ts") or _mtime(path)
        if previous is not None and previous["updated_at"] >= updated:
            continue
        newest[sid] = _session(
            sid=sid,
            agent="hermes",
            title=meta["title"] or sid,
            project=meta["cwd"],
            cwd=meta["cwd"],
            updated_at=updated,
            resumable=bool(sid),
        )
    # state.db is authoritative (real cwd/title/activity); a dump for
    # the same id is a stale artefact and must not shadow it.
    for sess in _discover_hermes_state(budget):
        newest[sess["id"]] = sess
    return list(newest.values())


def _hermes_head_session_id(path: Path) -> str:
    """Top-level ``session_id`` from the dump head, without parsing
    the whole file. The key sits in the first bytes of every dump
    shape Hermes writes; "" when it is not in the head window."""
    import re as _re
    try:
        with _resolve_opener()(path) as fh:
            head = fh.read(8192)
    except (OSError, ValueError):
        return ""
    if isinstance(head, bytes):
        head = head.decode("utf-8", "replace")
    m = _re.search(r'"session_id"\s*:\s*"([^"]{1,256})"', head)
    return m.group(1) if m else ""


def _read_hermes(session_id: str) -> list[dict[str, Any]]:
    state = _read_hermes_state(session_id)
    if state:
        return state
    target: Path | None = None
    target_mtime = -1
    files = _hermes_files()
    # Fast paths before loading every dump: filename stem, cached
    # meta, then the head session_id (measured: full-meta matching
    # over ~100 dumps was ~535ms; head matching is a few ms). Only
    # when none of those find it do we pay the old full scan.
    named = [p for p in files if p.stem == session_id]
    candidates = named or [
        p for p in files
        if (meta_cache_get("hermes", p) or {}).get("id") == session_id
        or _hermes_head_session_id(p) == session_id]
    target_data: dict[str, Any] | None = None
    for path in candidates or files:
        meta = meta_cache_get("hermes", path)
        data = None
        if meta is None:
            # Parse the dump once and keep it: the old path parsed
            # the target again below (multi-MB JSON, twice).
            data = _hermes_load(path)
            try:
                meta = _hermes_meta(path, data)
            except Exception:  # noqa: BLE001
                continue
            meta_cache_put("hermes", path, meta)
        if meta is None or meta["id"] != session_id:
            continue
        stamp = _mtime(path)
        if stamp > target_mtime:
            target, target_mtime, target_data = path, stamp, data
    if target is None:
        return []
    data = target_data if target_data is not None else _hermes_load(target)
    if data is None:
        return []
    ts = _parse_ts(data.get("timestamp"))
    out: list[dict[str, Any]] = []
    for message in _hermes_messages(data):
        role = message.get("role")
        if role not in _CONVERSATION_ROLES:
            continue
        text, _workspace = _hermes_strip_workspace(
            _text_of(message.get("content")).strip()
        )
        if not text:
            continue
        out.append({"role": role, "content": text[:262144], "ts": ts})
        if len(out) >= 2000:
            break
    return out


