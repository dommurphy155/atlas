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
    _session,
    _text_of,
    _truncate,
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
    files = _hermes_files()
    # Fast path by filename stem before loading every dump's meta.
    named = [p for p in files if p.stem == session_id] or files
    for path in named:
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
        out.append({"role": role, "content": text[:262144], "ts": ts})
        if len(out) >= 2000:
            break
    return out


