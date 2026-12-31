"""Pi discovery provider.

Pi stores sessions as JSONL under ``~/.pi/agent/sessions/<cwd-slug>/``
(``$PI_CODING_AGENT_DIR/sessions`` when set), one file per session:
a ``{"type":"session","id":...,"cwd":...}`` header, then entries;
conversation entries are ``{"type":"message","message":{role,content}}``.
Read-only, like every discovery provider.
"""
from __future__ import annotations

import os

from . import rust_cli
from .common import *  # noqa: F401,F403
from .common import (
    _CONVERSATION_ROLES,
    _head_tail_lines,
    _home,
    _is_real_prompt,
    _loads,
    _mtime,
    meta_cache_get,
    meta_cache_put,
    _newest_files,
    _parse_ts,
    _read_lines,
    _session,
    _text_of,
    _truncate,
)


def _pi_sessions_root() -> Path:
    override = os.environ.get("PI_CODING_AGENT_DIR")
    base = Path(override).expanduser() if override else _home() / ".pi" / "agent"
    return base / "sessions"


def _pi_files() -> list[Path]:
    root = _pi_sessions_root()
    try:
        if not root.is_dir():
            return []
        return [p for p in root.glob("*/*.jsonl") if p.is_file()]
    except OSError:
        return []


def _pi_meta(path: Path) -> dict[str, Any] | None:
    head, tail = _head_tail_lines(path)
    sid = ""
    cwd = ""
    title = ""
    ts = 0
    for line in head:
        obj = _loads(line)
        if obj is None:
            continue
        if obj.get("type") == "session":
            sid = str(obj.get("id") or "")
            cwd = str(obj.get("cwd") or "")
            ts = _parse_ts(obj.get("timestamp"))
        elif obj.get("type") == "message" and not title:
            msg = obj.get("message") or {}
            if msg.get("role") == "user":
                text = _text_of(msg.get("content")).strip()
                if _is_real_prompt(text):
                    title = _truncate(text)
        if sid and title:
            break
    if not sid:
        return None
    for line in reversed(tail):
        obj = _loads(line)
        if obj is not None:
            stamp = _parse_ts(obj.get("timestamp"))
            if stamp:
                ts = max(ts, stamp)
                break
    return {"id": sid, "cwd": cwd, "title": title,
            "ts": ts or _mtime(path)}


def _discover_pi(budget: int = 0) -> list[dict[str, Any]]:
    newest: dict[str, dict[str, Any]] = {}
    files = _newest_files(_pi_files(), budget)
    metas: list[dict[str, Any] | None] = [
        meta_cache_get("pi", p) for p in files]
    misses = [i for i, m in enumerate(metas) if m is None]
    if misses:
        batch = rust_cli.meta_batch(
            "pi", [(files[i], "") for i in misses])
        for j, i in enumerate(misses):
            if batch is not None:
                metas[i] = batch[j]
            else:
                try:
                    metas[i] = _pi_meta(files[i])
                except Exception:  # noqa: BLE001
                    metas[i] = None
            meta_cache_put("pi", files[i], metas[i])
    for index, path in enumerate(files):
        meta = metas[index]
        if meta is None:
            continue
        sid = meta["id"]
        previous = newest.get(sid)
        if previous is not None and previous["updated_at"] >= meta["ts"]:
            continue
        newest[sid] = _session(
            sid=sid, agent="pi", title=meta["title"] or sid,
            project=meta["cwd"], cwd=meta["cwd"],
            updated_at=meta["ts"], resumable=bool(sid))
    return list(newest.values())


def _read_pi(session_id: str) -> list[dict[str, Any]]:
    target: Path | None = None
    for path in _pi_files():
        if session_id in path.name:
            target = path
            break
    if target is None:
        for path in _pi_files():
            try:
                meta = _pi_meta(path)
            except Exception:  # noqa: BLE001
                continue
            if meta is not None and meta["id"] == session_id:
                target = path
                break
    if target is None:
        return []
    out: list[dict[str, Any]] = []
    for line in _read_lines(target):
        obj = _loads(line)
        if obj is None or obj.get("type") != "message":
            continue
        msg = obj.get("message") or {}
        role = msg.get("role")
        if role not in _CONVERSATION_ROLES:
            continue
        text = _text_of(msg.get("content")).strip()
        if not text:
            continue
        out.append({"role": role, "content": text[:262144],
                    "ts": _parse_ts(obj.get("timestamp"))})
        if len(out) >= 2000:
            break
    return out
