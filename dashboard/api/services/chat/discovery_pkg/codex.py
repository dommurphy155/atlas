"""Codex discovery provider (split from discovery.py; re-exported by the package)."""
from __future__ import annotations

from . import rust_cli
from .common import *  # noqa: F401,F403
from .common import (
    _CONVERSATION_ROLES,
    _META_LINE_BUDGET,
    _TAIL_LINES,
    _home,
    _is_real_prompt,
    _loads,
    _mtime,
    meta_cache_get,
    meta_cache_put,
    _newest_files,
    _parse_ts,
    _head_tail_lines,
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


_codex_index_cache: tuple[tuple, dict[str, str]] | None = None


def _codex_index() -> dict[str, str]:
    """``{session_id: thread_name}`` from ``~/.codex/session_index.jsonl``.

    Line shape: ``{"id": "...", "thread_name": "hi", "updated_at": "..."}``.
    Cached by (mtime, size): this ran a Rust subprocess spawn on
    every discovery refresh even when every transcript meta was
    already cached (lane B: warm codex discover 16-66ms, mostly this).
    """
    global _codex_index_cache
    index: dict[str, str] = {}
    path = _home() / ".codex" / "session_index.jsonl"
    if not path.is_file():
        return index
    try:
        st = path.stat()
        cache_key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        cache_key = None
    if cache_key and _codex_index_cache \
            and _codex_index_cache[0] == cache_key:
        return dict(_codex_index_cache[1])
    rust_index = rust_cli.codex_index(path)
    if rust_index is not None:
        if cache_key:
            _codex_index_cache = (cache_key, dict(rust_index))
        return rust_index
    try:
        for _i, line in enumerate(_read_lines(path)):
            if _i >= 100000:
                break
            record = _loads(line)
            if not record:
                continue
            sid = record.get("id") or record.get("session_id")
            name = record.get("thread_name") or record.get("title")
            if isinstance(sid, str) and isinstance(name, str) and name.strip():
                index[sid] = _truncate(name)
    except OSError:
        return index
    if cache_key:
        _codex_index_cache = (cache_key, dict(index))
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
    try:
        head_lines, tail_lines = _head_tail_lines(path)
        for index, line in enumerate(head_lines):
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
        for line in tail_lines:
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
    files = _newest_files(_codex_files(), budget)
    metas: list[dict[str, Any] | None] = [
        meta_cache_get("codex", p) for p in files]
    misses = [i for i, m in enumerate(metas) if m is None]
    if misses:
        batch = rust_cli.meta_batch(
            "codex", [(files[i], "") for i in misses])
        for j, i in enumerate(misses):
            if batch is not None:
                metas[i] = batch[j]
            else:
                try:
                    metas[i] = _codex_meta(files[i])
                except Exception:  # noqa: BLE001
                    metas[i] = None
            meta_cache_put("codex", files[i], metas[i])
    for index_, path in enumerate(files):
        meta = metas[index_]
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
    files = _codex_files()
    # Fast path: rollout filenames embed the session id; only fall back
    # to meta-scanning every file when the name does not carry it.
    for path in files:
        if session_id in path.stem:
            target = path
            break
    for path in ([] if target is not None else files):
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
            if len(out) >= 2000:
                break
            out.append(
                {"role": role, "content": text[:262144], "ts": _parse_ts(record.get("timestamp"))}
            )
    except OSError:
        return []
    return out


