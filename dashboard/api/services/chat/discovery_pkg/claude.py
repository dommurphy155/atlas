"""Claude discovery provider (split from discovery.py; re-exported by the package)."""
from __future__ import annotations

from . import rust_cli
from .common import *  # noqa: F401,F403
from .common import (
    _CONVERSATION_ROLES,
    _META_LINE_BUDGET,
    _TAIL_LINES,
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
    _slug_to_path,
    _tail_lines,
    _text_of,
    _truncate,
)

# --------------------------------------------------------------------------
# Claude Code
# --------------------------------------------------------------------------


def _claude_files() -> list[tuple[Path, str]]:
    """``[(path, project_slug)]`` for every Claude transcript.

    Only ``<project-slug>/<session-id>.jsonl`` counts. Claude also writes
    ``<slug>/<session-id>/subagents/agent-*.jsonl`` (child agent transcripts);
    those are not sessions and are deliberately excluded.
    """
    out: list[tuple[Path, str]] = []
    for root in _roots("claude"):
        try:
            project_dirs = [d for d in root.iterdir() if d.is_dir()]
        except OSError:
            continue
        for pdir in project_dirs:
            try:
                files = [f for f in pdir.iterdir() if f.suffix == ".jsonl"]
            except OSError:
                continue
            for f in files:
                out.append((f, pdir.name))
    return out


def _claude_meta(path: Path, slug: str) -> dict[str, Any] | None:
    """Scan the head of a Claude transcript for title / cwd.

    Record shape::

        {"type": "user"|"assistant", "sessionId": "...", "timestamp": "...",
         "cwd": "/root/atlas", "gitBranch": "main",
         "message": {"role": "user", "content": "..." | [{"type":"text",...}]}}

    Every other ``type`` (attachment, api-request, system, queue-operation,
    last-prompt, ...) is skipped. A bad line is ignored, never raised.

    Returns ``None`` when the file cannot be read at all (permission, lock,
    disappeared mid-scan) so the caller can drop just that one session.
    """
    title = ""
    cwd = ""
    last_ts = 0
    # The head carries title/cwd; the tail carries the newest activity. A long
    # transcript cannot be fully scanned on every listing, so the head stops
    # early and the tail is read separately for the real last-record time.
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
            if not cwd:
                value = record.get("cwd")
                if isinstance(value, str) and value:
                    cwd = value
            if title or record.get("type") not in _CONVERSATION_ROLES:
                continue
            if record.get("isSidechain"):
                continue
            message = record.get("message")
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            text = _text_of(message.get("content")).strip()
            if _is_real_prompt(text):
                title = _truncate(text)
            if title and cwd:
                break
        # Newest activity lives at the end of the file.
        for line in tail_lines:
            record = _loads(line)
            if not record:
                continue
            stamp = _parse_ts(record.get("timestamp"))
            if stamp > last_ts:
                last_ts = stamp
    except OSError:
        return None
    if not title:
        title = cwd or _slug_to_path(slug) or slug
    return {"title": title, "cwd": cwd or _slug_to_path(slug), "ts": last_ts}


def _bounded_claude(budget: int) -> list[tuple[Path, str]]:
    files = _claude_files()
    if not budget or len(files) <= budget:
        return files
    keep = {id(p) for p in _newest_files([f for f, _ in files], budget)}
    return [(f, slug) for f, slug in files if id(f) in keep]


def _discover_claude(budget: int = 0) -> list[dict[str, Any]]:
    sessions: list[dict[str, Any]] = []
    files = _bounded_claude(budget)
    # Incremental: unchanged transcripts keep their parsed meta; only
    # changed/new files are read (Rust batch, Python fallback).
    metas: list[dict[str, Any] | None] = [
        meta_cache_get("claude", path, slug) for path, slug in files]
    misses = [i for i, m in enumerate(metas) if m is None]
    if misses:
        batch = rust_cli.meta_batch(
            "claude", [files[i] for i in misses])
        for j, i in enumerate(misses):
            path, slug = files[i]
            if batch is not None:
                metas[i] = batch[j]
            else:
                try:
                    metas[i] = _claude_meta(path, slug)
                except Exception:  # noqa: BLE001 - one bad file must not kill the list
                    metas[i] = None
            meta_cache_put("claude", path, metas[i], slug)
    for index, (path, slug) in enumerate(files):
        meta = metas[index]
        if meta is None:
            continue
        # A Claude transcript is resumable by id as long as it has a stem.
        sessions.append(
            _session(
                sid=path.stem,
                agent="claude",
                title=meta["title"],
                project=meta["cwd"],
                cwd=meta["cwd"],
                updated_at=meta.get("ts") or _mtime(path),
                resumable=bool(path.stem),
            )
        )
    return sessions


def _read_claude(session_id: str) -> list[dict[str, Any]]:
    target = None
    for path, _slug in _claude_files():
        if path.stem == session_id:
            target = path
            break
    if target is None:
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in _read_lines(target):
            record = _loads(line)
            if not record or record.get("type") not in _CONVERSATION_ROLES:
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role not in _CONVERSATION_ROLES:
                continue
            text = _text_of(message.get("content")).strip()
            if not text:
                continue
            if len(out) >= 2000:
                break
            out.append(
                {
                    "role": role,
                    "content": text[:262144],
                    "ts": _parse_ts(record.get("timestamp")),
                }
            )
    except OSError:
        return []
    return out


