"""Read-only discovery facade (split into discovery_pkg providers)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .discovery_pkg import claude as _claude
from .discovery_pkg import codex as _codex
from .discovery_pkg import common as _common
from .discovery_pkg import hermes as _hermes
from .discovery_pkg import pi as _pi
from .discovery_pkg import opencode as _opencode
from .discovery_pkg.common import (  # noqa: F401 — TITLE_MAX is part of the public surface
    DEFAULT_LIMIT,
    TITLE_MAX,
    _ranked,
)


def _open_readonly(path):
    return _common._open_readonly(path)


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------

_DISCOVERERS = {
    "claude": _claude._discover_claude,
    "codex": _codex._discover_codex,
    "hermes": _hermes._discover_hermes,
    "opencode": _opencode._discover_opencode,
    "pi": _pi._discover_pi,
}

_READERS = {
    "claude": _claude._read_claude,
    "codex": _codex._read_codex,
    "hermes": _hermes._read_hermes,
    "opencode": _opencode._read_opencode,
    "pi": _pi._read_pi,
}


_AGENTS = ("claude", "codex", "hermes", "opencode", "pi")


def _valid_agent(agent: str) -> str:
    name = (agent or "").strip().lower()
    return name if name in _AGENTS else ""


def _clamp_limit(limit: int | None) -> int:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        return DEFAULT_LIMIT
    return min(limit, 1000)


def discover(agent: str, limit: int | None = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """Newest-first sessions for ``agent`` (``claude``/``codex``/``hermes``).

    Parse work is bounded: files are mtime-ranked first and only the newest
    `limit + slack` are parsed (slack covers unparseable/newer duplicates).
    """
    name = _valid_agent(agent)
    fn = _DISCOVERERS.get(name)
    if fn is None:
        return []
    limit = _clamp_limit(limit)
    budget = limit + 20
    try:
        sessions = fn(budget) if name in _AGENTS else fn()
    except OSError:
        return []
    return _ranked(sessions, limit)


def _all_files_for(agent: str) -> list[Path]:
    if agent == "claude":
        return [f for f, _ in _claude._claude_files()]
    if agent == "codex":
        return _codex._codex_files()
    if agent == "pi":
        return _pi._pi_files()
    if agent == "hermes":
        return _hermes._hermes_files()
    if agent == "opencode":
        return _opencode._opencode_files()
    return []


def discover_page(agent: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """``discover`` plus the pre-limit total, for "showing N of M" in the UI."""
    name = _valid_agent(agent)
    fn = _DISCOVERERS.get(name)
    if fn is None:
        return {"sessions": [], "total": 0, "returned": 0}
    limit = _clamp_limit(limit)
    try:
        # Bounded scan (was fn() over the whole store); total is the
        # scanned count within the budget.
        sessions = fn(limit + 20)
    except OSError:
        return {"sessions": [], "total": 0, "returned": 0}
    page = _ranked(sessions, limit)
    return {"sessions": page, "total": len(sessions), "returned": len(page)}


def read_history(agent: str, session_id: str) -> list[dict[str, Any]]:
    """Parsed ``[{role, content, ts}]`` transcript; ``[]`` if not found."""
    fn = _READERS.get(_valid_agent(agent))
    # Session ids are file stems / uuids: reject path-shaped input.
    if fn is None or not session_id or len(session_id) > 256 \
            or "/" in session_id or "\\" in session_id or ".." in session_id:
        return []
    try:
        return fn(session_id)
    except OSError:
        return []


def discover_all(limit: int = DEFAULT_LIMIT) -> list[dict[str, Any]]:
    """Every agent's sessions merged, newest first."""
    merged: list[dict[str, Any]] = []
    for agent in _DISCOVERERS:
        merged.extend(discover(agent, limit=_clamp_limit(limit)))
    return _ranked(merged, _clamp_limit(limit))


__all__ = ["discover", "discover_page", "discover_all", "read_history"]
