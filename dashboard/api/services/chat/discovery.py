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
    """Yield decoded lines read-only, tolerant of undecodable bytes."""
    with _open_readonly(path) as fh:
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
        for line in _tail_lines(lines, _TAIL_LINES):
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
    for path, slug in _bounded_claude(budget):
        try:
            meta = _claude_meta(path, slug)
        except Exception:  # noqa: BLE001 - one bad file must not kill the list
            continue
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
            out.append(
                {
                    "role": role,
                    "content": text,
                    "ts": _parse_ts(record.get("timestamp")),
                }
            )
    except OSError:
        return []
    return out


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


def _hermes_load(path: Path) -> dict[str, Any] | None:
    try:
        with _open_readonly(path) as fh:
            data = json.load(fh)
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


def _hermes_meta(path: Path) -> dict[str, Any] | None:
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


def _discover_hermes(budget: int = 0) -> list[dict[str, Any]]:
    newest: dict[str, dict[str, Any]] = {}
    for path in _newest_files(_hermes_files(), budget):
        try:
            meta = _hermes_meta(path)
        except Exception:  # noqa: BLE001
            continue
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
    return list(newest.values())


def _read_hermes(session_id: str) -> list[dict[str, Any]]:
    target: Path | None = None
    target_mtime = -1
    for path in _hermes_files():
        try:
            meta = _hermes_meta(path)
        except Exception:  # noqa: BLE001
            continue
        if meta is None or meta["id"] != session_id:
            continue
        stamp = _mtime(path)
        if stamp > target_mtime:
            target, target_mtime = path, stamp
    if target is None:
        return []
    data = _hermes_load(target)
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
        out.append({"role": role, "content": text, "ts": ts})
    return out


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------

_DISCOVERERS = {
    "claude": _discover_claude,
    "codex": _discover_codex,
    "hermes": _discover_hermes,
}

_READERS = {
    "claude": _read_claude,
    "codex": _read_codex,
    "hermes": _read_hermes,
}


def _newest_files(files: list[Path], budget: int) -> list[Path]:
    """The `budget` most-recently-modified files (cheap stat-only ranking).

    Parsing every transcript head+tail (632 files / 722MB on the reference
    machine) made agent switching take seconds. mtime order matches
    activity order closely enough for a first page; deeper pages re-rank.
    """
    if budget <= 0 or len(files) <= budget:
        return files
    scored = sorted(files, key=lambda f: _mtime(f), reverse=True)
    return scored[:budget]


def discover(agent: str, limit: int | None = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """Newest-first sessions for ``agent`` (``claude``/``codex``/``hermes``).

    Parse work is bounded: files are mtime-ranked first and only the newest
    `limit + slack` are parsed (slack covers unparseable/newer duplicates).
    """
    fn = _DISCOVERERS.get((agent or "").lower())
    if fn is None:
        return []
    name = (agent or "").lower()
    budget = (limit + 20) if isinstance(limit, int) and limit > 0 else len(_all_files_for(name))
    try:
        sessions = fn(budget) if name in ("claude", "codex", "hermes") else fn()
    except OSError:
        return []
    return _ranked(sessions, limit)


def _all_files_for(agent: str) -> list[Path]:
    if agent == "claude":
        return [f for f, _ in _claude_files()]
    if agent == "codex":
        return _codex_files()
    if agent == "hermes":
        return _hermes_files()
    return []


def discover_page(agent: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """``discover`` plus the pre-limit total, for "showing N of M" in the UI."""
    fn = _DISCOVERERS.get((agent or "").lower())
    if fn is None:
        return {"sessions": [], "total": 0, "returned": 0}
    try:
        sessions = fn()
    except OSError:
        return {"sessions": [], "total": 0, "returned": 0}
    page = _ranked(sessions, limit)
    return {"sessions": page, "total": len(sessions), "returned": len(page)}


def read_history(agent: str, session_id: str) -> list[dict[str, Any]]:
    """Parsed ``[{role, content, ts}]`` transcript; ``[]`` if not found."""
    fn = _READERS.get((agent or "").lower())
    if fn is None or not session_id:
        return []
    try:
        return fn(session_id)
    except OSError:
        return []


def discover_all(limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """Every agent's sessions merged, newest first."""
    merged: list[dict[str, Any]] = []
    for agent in _DISCOVERERS:
        merged.extend(discover(agent, limit=None))
    return _ranked(merged, limit)


__all__ = ["discover", "discover_page", "discover_all", "read_history"]
