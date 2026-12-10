"""Codex discovery provider (split from discovery.py; re-exported by the package)."""
from __future__ import annotations

from .common import *  # noqa: F401,F403
from .common import (
    _CONVERSATION_ROLES,
    _META_LINE_BUDGET,
    _TAIL_LINES,
    _home,
    _is_real_prompt,
    _loads,
    _mtime,
    _newest_files,
    _parse_ts,
    _read_lines,
    _roots,
    _session,
    _tail_lines,
    _text_of,
    _truncate,
)

# --------------------------------------------------------------------------
# Codex
# --------------------------------------------------------------------------


def _codex_files() -> list[Path]:
    files: list[Path] = []
    for root in _roots("codex"):
        try:
            for path in root.rglob("rollout-*.jsonl"):
                files.append(path)
        except OSError:
            continue
    return files


def _codex_index() -> dict[str, str]:
    """``{session_id: thread_name}`` from ``~/.codex/session_index.jsonl``.

    Line shape: ``{"id": "...", "thread_name": "hi", "updated_at": "..."}``.
    """
    index: dict[str, str] = {}
    path = _home() / ".codex" / "session_index.jsonl"
    if not path.is_file():
        return index
    try:
        for line in _read_lines(path):
            record = _loads(line)
            if not record:
                continue
            sid = record.get("id") or record.get("session_id")
            name = record.get("thread_name") or record.get("title")
            if isinstance(sid, str) and isinstance(name, str) and name.strip():
                index[sid] = _truncate(name)
    except OSError:
        return index
    return index


def _codex_meta(path: Path) -> dict[str, Any] | None:
    """Scan a Codex rollout for session id, cwd and first user message.

    Line shape::

        {"timestamp": "...", "type": "session_meta",
         "payload": {"session_id": "...", "cwd": "/root", ...}}
        {"timestamp": "...", "type": "response_item",
         "payload": {"type": "message", "role": "user"|"assistant"|"developer",
                     "content": [{"type": "input_text"|"output_text",
                                  "text": "..."}]}}
        {"timestamp": "...", "type": "event_msg",
         "payload": {"type": "user_message", "message": "hi"}}

    ``developer``/``system`` roles and non-``message`` response items
    (function_call, reasoning, ...) are skipped. Returns ``None`` when the
    file is unreadable.
    """
    sid = ""
    cwd = ""
    title = ""
    last_ts = 0
    lines = _read_lines(path)
    try:
        for index, line in enumerate(lines):
            if index > _META_LINE_BUDGET:
                break
            record = _loads(line)
            if not record:
                continue
            stamp = _parse_ts(record.get("timestamp"))
            if stamp > last_ts:
                last_ts = stamp
            payload = record.get("payload")
            if not isinstance(payload, dict):
                continue
            if not sid:
                value = payload.get("session_id") or payload.get("id")
                if isinstance(value, str) and value:
                    sid = value
            if not cwd:
                value = payload.get("cwd")
                if isinstance(value, str) and value:
                    cwd = value
            if title:
                continue
            if payload.get("type") == "message" and payload.get("role") == "user":
                text = _text_of(payload.get("content")).strip()
                if _is_real_prompt(text):
                    title = _truncate(text)
            elif payload.get("type") == "user_message":
                raw_text = payload.get("message")
                if isinstance(raw_text, str) and _is_real_prompt(raw_text.strip()):
                    text = raw_text
                    title = _truncate(text)
        for line in _tail_lines(lines, _TAIL_LINES):
            record = _loads(line)
            if not record:
                continue
            stamp = _parse_ts(record.get("timestamp"))
            if stamp > last_ts:
                last_ts = stamp
    except OSError:
        return None
    return {"id": sid or path.stem, "cwd": cwd, "title": title, "ts": last_ts}


def _discover_codex(budget: int = 0) -> list[dict[str, Any]]:
    index = _codex_index()
    sessions: list[dict[str, Any]] = []
    for path in _newest_files(_codex_files(), budget):
        try:
            meta = _codex_meta(path)
        except Exception:  # noqa: BLE001
            continue
        if meta is None:
            continue
        sid = meta["id"]
        title = index.get(sid) or meta["title"] or Path(meta["cwd"]).name or sid
        sessions.append(
            _session(
                sid=sid,
                agent="codex",
                title=title,
                project=meta["cwd"],
                cwd=meta["cwd"],
                updated_at=meta.get("ts") or _mtime(path),
                resumable=bool(sid),
            )
        )
    return sessions


def _read_codex(session_id: str) -> list[dict[str, Any]]:
    target = None
    for path in _codex_files():
        try:
            meta = _codex_meta(path)
        except Exception:  # noqa: BLE001
            continue
        if meta is not None and meta["id"] == session_id:
            target = path
            break
    if target is None:
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in _read_lines(target):
            record = _loads(line)
            if not record:
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in _CONVERSATION_ROLES:
                continue
            text = _text_of(payload.get("content")).strip()
            if not text:
                continue
            out.append(
                {"role": role, "content": text, "ts": _parse_ts(record.get("timestamp"))}
            )
    except OSError:
        return []
    return out


