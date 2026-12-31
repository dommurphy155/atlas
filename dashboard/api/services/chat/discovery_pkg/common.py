"""Read-only discovery of EXISTING local agent sessions.

Scans the on-disk session stores written by the agent CLIs themselves so the
Chat workspace can list and replay conversations that were started outside
Atlas. Nothing here ever writes, deletes, renames or moves a file: every
session file is opened ``"r"`` and any failure on a single file is swallowed
so one unreadable transcript cannot break the listing.

Public API
----------
``discover(agent, limit=200) -> list[dict]``
    Normalised sessions, newest first:
    ``{id, agent, title, project, cwd, updated_at, status, resumable, source}``

``discover_page(agent, limit=200) -> dict``
    ``{"sessions": [...], "total": int, "returned": int}`` so the UI can say
    "showing N of M" and lazy-load the rest.

``read_history(agent, session_id) -> list[dict]``
    Transcript for display: ``[{role, content, ts}]``.

Storage layouts (all relative to ``Path.home()``, identical on Win/mac/Linux)
----------------------------------------------------------------------------
Claude Code  ``~/.claude/projects/<project-slug>/<session-id>.jsonl``
Codex        ``~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`` (+ optional
             ``~/.codex/session_index.jsonl`` titles)
Hermes       ``~/.hermes/sessions/*.json`` and
             ``~/.hermes/profiles/<profile>/sessions/*.json``
"""

from __future__ import annotations

import json
import os
import threading
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import Any

DEFAULT_LIMIT = 200
TITLE_MAX = 60
# Metadata (title/cwd) lives near the top of a transcript; stop scanning after
# this many lines so listing a large store stays cheap.
_META_LINE_BUDGET = 400
# How many trailing lines to read for the newest activity timestamp.
_TAIL_LINES = 40
# Byte budgets for metadata scans: head (title/cwd) + tail (last activity)
# are seek-read, never the whole transcript.
_HEAD_BYTES = 2 * 1024 * 1024
_TAIL_BYTES = 512 * 1024
_MAX_LINE_CHARS = 262144
_MAX_HISTORY_LINES = 100000
_MAX_HISTORY_CHARS = 64 * 1024 * 1024
# Hermes embeds the workspace in the first user turn as "[Workspace::v1: /cwd]".
_WORKSPACE_PREFIX = "[Workspace::v1:"
_CONVERSATION_ROLES = ("user", "assistant")
# Gateway routing mirrors that live beside the dumps but are not transcripts.
_HERMES_NON_SESSIONS = frozenset({"sessions.json", "index.json"})


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _home() -> Path:
    return Path.home()


def _env_base(name: str, default: Path) -> Path:
    """Store base honouring the harness's own env override.

    Dashboard children inherit the service env, so when an operator
    relocates a store (CLAUDE_CONFIG_DIR / CODEX_HOME / HERMES_HOME)
    sessions land there — discovery scanning only ~/.<agent> then
    reports "no sessions" for work that exists. Same rule the
    harnesses themselves use.
    """
    value = (os.environ.get(name) or "").strip()
    return Path(value).expanduser() if value else default


def claude_base() -> Path:
    return _env_base("CLAUDE_CONFIG_DIR", _home() / ".claude")


def codex_base() -> Path:
    return _env_base("CODEX_HOME", _home() / ".codex")


def hermes_base() -> Path:
    return _env_base("HERMES_HOME", _home() / ".hermes")


def _roots(agent: str) -> list[Path]:
    if agent == "claude":
        return [claude_base() / "projects"]
    if agent == "codex":
        return [codex_base() / "sessions"]
    if agent == "hermes":
        base = hermes_base()
        return [base / "sessions", base / "profiles"]
    return []


def _truncate(text: str, limit: int = TITLE_MAX) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def _text_of(content: Any) -> str:
    """Extract plain text from a message content payload.

    Handles a bare string, a dict with ``text``, and a list of blocks where
    only ``{"type": "text"|"input_text"|"output_text", "text": ...}`` entries
    carry display text. Tool calls / results / images are skipped.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, (list, tuple)):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") in ("text", "input_text", "output_text"):
                    piece = block.get("text")
                    if isinstance(piece, str):
                        parts.append(piece)
        return "\n".join(p for p in parts if p)
    return ""


def _open_readonly(path: Path):
    """Open ``path`` for reading only — never create, truncate or lock it."""
    return open(path, encoding="utf-8", errors="replace")


def _resolve_opener():
    import sys as _sys
    facade = _sys.modules.get("dashboard.api.services.chat.discovery")
    opener = getattr(facade, "_open_readonly", _open_readonly) if facade else _open_readonly
    if facade is not None and getattr(facade, "__dict__", {}).get("_open_readonly") is not None:
        candidate = facade.__dict__["_open_readonly"]
        if candidate is not _open_readonly:
            opener = candidate
    return opener


def _read_lines(path: Path) -> Iterable[str]:
    """Yield decoded lines read-only, tolerant of undecodable bytes.

    Bounded: at most _MAX_HISTORY_LINES lines / _MAX_HISTORY_CHARS chars,
    each line clipped, so read_history on a multi-GB transcript cannot
    pin memory. Resolves the opener through the facade patch point.
    """
    opener = _resolve_opener()
    total = 0
    with opener(path) as fh:
        for index, line in enumerate(fh):
            if index >= _MAX_HISTORY_LINES or total > _MAX_HISTORY_CHARS:
                break
            total += len(line)
            yield line[:_MAX_LINE_CHARS]


def _head_tail_lines(path: Path, head_lines: int = _META_LINE_BUDGET,
                     tail_lines: int = _TAIL_LINES) -> tuple[list[str], list[str]]:
    """(head, tail) lines via seek: O(head+tail bytes), not O(file).

    Previously the meta scanners iterated the head, then kept iterating
    the SAME generator to collect the tail — reading every byte of every
    transcript on every list. Raises OSError like _read_lines did.
    """
    opener = _resolve_opener()
    with opener(path) as fh:
        raw = getattr(fh, "buffer", None)
        if raw is not None:
            try:
                raw.seek(0, 2)
                size = raw.tell()
                raw.seek(0)
                head_data = raw.read(min(size, _HEAD_BYTES))
                head = head_data.decode("utf-8", "replace").splitlines()
                if size <= _HEAD_BYTES:
                    return head[:head_lines + 1], head[-tail_lines:]
                raw.seek(max(0, size - _TAIL_BYTES))
                tail_data = raw.read(_TAIL_BYTES)
                tail = tail_data.decode("utf-8", "replace").splitlines()
                if tail:
                    tail = tail[1:]  # first line is a partial seek landing
                return head[:head_lines + 1], tail[-tail_lines:]
            except (OSError, ValueError):
                raise OSError(f"unreadable transcript: {path}") from None
        # Non-seekable patched opener: bounded sequential fallback.
        head = []
        tail_buf: deque[str] = deque(maxlen=tail_lines)
        for index, line in enumerate(fh):
            if index <= head_lines:
                head.append(line[:_MAX_LINE_CHARS])
            tail_buf.append(line[:_MAX_LINE_CHARS])
            if index >= _MAX_HISTORY_LINES:
                break
        return head, list(tail_buf)


def _loads(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def _mtime(path: Path) -> int:
    try:
        return int(os.stat(path).st_mtime)
    except OSError:
        return 0


def _tail_lines(lines: Iterable[str], count: int) -> list[str]:
    """Last ``count`` lines without loading the whole transcript."""
    buf: deque[str] = deque(maxlen=count)
    for line in lines:
        buf.append(line)
    return list(buf)


def _parse_ts(value: Any) -> int:
    """Best-effort ISO-8601 or epoch parse to whole seconds.

    Transcripts record their own timestamps; the file mtime only moves when the
    file is written, which is the same event but not the same clock (and is
    wrong for a session replayed from a copy). Prefer the record's timestamp.
    """
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    if not isinstance(value, str) or not value:
        return 0
    text = value.strip()
    try:
        return int(float(text))
    except ValueError:
        pass
    try:
        import datetime as _dt
        iso = text.replace("Z", "+00:00")
        dt = _dt.datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _is_real_prompt(text: str) -> bool:
    """False for the harness-authored user records the CLIs prepend.

    Codex seeds each turn with ``<environment_context>`` / ``<user_instructions>``
    XML blobs and Claude with ``<command-...>`` wrappers; neither is a title.
    """
    if not text:
        return False
    stripped = text.lstrip()
    if not stripped.startswith("<"):
        return True
    return not stripped.startswith(
        (
            "<environment_context",
            "<user_instructions",
            "<permissions",
            "<command-",
            "<local-command",
            "<system-reminder",
            "<workspace",
        )
    )


def _slug_to_path(slug: str) -> str:
    """Invert Claude's project-dir slug: ``-root-atlas`` -> ``/root/atlas``."""
    if not slug:
        return ""
    return "/" + slug.lstrip("-").replace("-", "/")


def _session(
    *,
    sid: str,
    agent: str,
    title: str,
    project: str,
    cwd: str,
    updated_at: int,
    resumable: bool,
) -> dict[str, Any]:
    return {
        "id": sid,
        "agent": agent,
        "title": title,
        "project": project,
        "cwd": cwd,
        "updated_at": int(updated_at),
        "status": "done",
        "resumable": bool(resumable),
        "source": "history",
    }


def _newest_files(files: list[Path], budget: int) -> list[Path]:
    """The `budget` most-recently-modified files (cheap stat-only ranking)."""
    if budget <= 0 or len(files) <= budget:
        return files
    scored = sorted(files, key=lambda f: _mtime(f), reverse=True)
    return scored[:budget]


# --------------------------------------------------------------------------
# Incremental meta cache (lane B): a discovery refresh used to re-read
# the head+tail (up to 2.5MB) of every one of the newest ~100
# transcripts per agent — 400-960ms measured on the real store, Rust
# helper included, because the bytes dominate. Transcript files are
# append-only in practice, so (path, mtime_ns, size) identifies the
# meta exactly: unchanged files are never re-read, a refresh only
# parses files that actually changed. Bounded, oldest evicted first.
# --------------------------------------------------------------------------
_META_CACHE_MAX = 4096
_meta_cache: dict[tuple, dict[str, Any]] = {}
_meta_lock = threading.Lock()


def _meta_key(agent: str, path: Path, extra: str = "") -> tuple | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (agent, str(path), extra, st.st_mtime_ns, st.st_size)


def meta_cache_get(agent: str, path: Path,
                   extra: str = "") -> dict[str, Any] | None:
    """Cached meta for an unchanged file, else None (a miss)."""
    key = _meta_key(agent, path, extra)
    if key is None:
        return None
    with _meta_lock:
        hit = _meta_cache.get(key)
    return dict(hit) if hit is not None else None


def meta_cache_put(agent: str, path: Path, meta: dict[str, Any] | None,
                   extra: str = "") -> None:
    """Remember a parsed meta. Failures (None) are never cached: a
    transiently unreadable file must be retried next refresh."""
    if not meta:
        return
    key = _meta_key(agent, path, extra)
    if key is None:
        return
    with _meta_lock:
        _meta_cache[key] = dict(meta)
        while len(_meta_cache) > _META_CACHE_MAX:
            _meta_cache.pop(next(iter(_meta_cache)), None)


def meta_cache_clear() -> None:
    with _meta_lock:
        _meta_cache.clear()


def _ranked(
    sessions: list[dict[str, Any]], limit: int | None
) -> list[dict[str, Any]]:
    ordered = sorted(
        sessions,
        key=lambda s: (s.get("updated_at") or 0, s.get("id") or ""),
        reverse=True,
    )
    if limit is not None and limit >= 0:
        return ordered[:limit]
    return ordered


