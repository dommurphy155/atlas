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


def _roots(agent: str) -> list[Path]:
    home = _home()
    if agent == "claude":
        return [home / ".claude" / "projects"]
    if agent == "codex":
        return [home / ".codex" / "sessions"]
    if agent == "hermes":
        return [
            home / ".hermes" / "sessions",
            home / ".hermes" / "profiles",
        ]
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


def _read_lines(path: Path) -> Iterable[str]:
    """Yield decoded lines read-only, tolerant of undecodable bytes.

    Resolves the opener through the public facade module when present
    so tests/callers patching ``discovery._open_readonly`` (the historic
    single-module patch point) keep working after the provider split.
    """
    import sys as _sys
    facade = _sys.modules.get("dashboard.api.services.chat.discovery")
    opener = getattr(facade, "_open_readonly", _open_readonly) if facade else _open_readonly
    if facade is not None and getattr(facade, "__dict__", {}).get("_open_readonly") is not None:
        candidate = facade.__dict__["_open_readonly"]
        # The facade's own default forwards to common; only honour an
        # explicitly replaced attribute (identity differs from ours and
        # from the facade default function object).
        if candidate is not _open_readonly:
            opener = candidate
    with opener(path) as fh:
        yield from fh


def _open_readonly(path: Path):
    """Open ``path`` for reading only — never create, truncate or lock it."""
    return open(path, encoding="utf-8", errors="replace")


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


