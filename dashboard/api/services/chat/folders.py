"""Working-folder picker backend: whoami, recents, bounded dir search.

The chat used to spawn agents at ``/`` (empty/root cwd inherited from
wherever the API process sat). Every chat now has a real working
folder: the last folder the user picked/worked in, else their home.
Recents are per dashboard owner and persisted in their own table
(chat_setting values are capped at 256 chars, too small for paths).
"""
from __future__ import annotations

import getpass
import os
import time
from pathlib import Path

from ... import db

RECENT_LIMIT = 5
_RECENT_KEEP = 20
_SEARCH_LIMIT = 20
_SEARCH_VISIT_CAP = 6000
_SEARCH_DEPTH = 4
_SEARCH_TIME_CAP = 1.5
_SKIP_DIRS = {
    "node_modules", "__pycache__", ".git", ".venv", "venv", ".cache",
    ".npm", ".local", "site-packages", ".tox", ".mypy_cache",
    ".pytest_cache", "dist", "build", ".next", "target",
}


def home_dir() -> str:
    """The profile home the dashboard serves. ``$HOME`` wins over the
    uid's pwd entry: this VM runs the dashboard as root with
    HOME=/home/hatch, and the folder picker must show hatch's home,
    not /root. On Dominic's machine HOME=/root, so root it is."""
    env = os.environ.get("HOME", "").strip()
    if env and os.path.isdir(env):
        return env
    try:
        import pwd

        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # noqa: BLE001
        return os.path.expanduser("~")


def username() -> str:
    """The machine account/profile (hatch here, root on Dominic's
    box) — detected from the home directory's owner, never hardcoded."""
    home = home_dir()
    # Profile-style homes name the account: /home/hatch -> hatch,
    # /Users/dom -> dom, /root -> root. (This VM has no hatch pwd
    # entry and runs as root, so uid alone would wrongly say root.)
    parts = [p for p in home.split("/") if p]
    if len(parts) == 2 and parts[0] in ("home", "Users"):
        return parts[1]
    if home == "/root":
        return "root"
    try:
        import pwd

        return pwd.getpwuid(os.stat(home).st_uid).pw_name
    except Exception:  # noqa: BLE001 - Windows / no pwd entry
        return getpass.getuser() or os.environ.get("USER", "") or "user"


def display_path(path: str) -> str:
    """~-shortened path for the UI."""
    home = home_dir()
    if path == home:
        return "~"
    if path.startswith(home.rstrip("/") + "/"):
        return "~" + path[len(home.rstrip("/")):]
    return path


def folder_info(path: str) -> dict:
    return {"path": path, "name": os.path.basename(path) or path,
            "display": display_path(path)}


def validate_folder(raw: str) -> str:
    """Canonicalise a client-supplied folder or raise ValueError.

    Expands ~, resolves symlinks/``..`` (so traversal tricks land on
    the real target), and requires an existing directory.
    """
    raw = (raw or "").strip()
    if not raw or len(raw) > 4096 or "\x00" in raw:
        raise ValueError("invalid folder")
    p = Path(os.path.expanduser(raw))
    if not p.is_absolute():
        p = Path(home_dir()) / p
    try:
        resolved = p.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError("folder does not exist") from None
    if not resolved.is_dir():
        raise ValueError("not a folder")
    return str(resolved)


def _ensure_table(conn) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS chat_recent_folder ("
        " owner TEXT NOT NULL, path TEXT NOT NULL, used_at INTEGER NOT NULL,"
        " PRIMARY KEY (owner, path))")


def record_recent(owner: str, path: str) -> None:
    """Remember a picked/used folder (already validated)."""
    if not path or path == "/":
        return
    with db.connect() as conn:
        _ensure_table(conn)
        conn.execute(
            "INSERT INTO chat_recent_folder (owner, path, used_at)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT(owner, path) DO UPDATE SET used_at=excluded.used_at",
            (owner or "", path, time.time_ns()))
        conn.execute(
            "DELETE FROM chat_recent_folder WHERE owner=? AND path NOT IN"
            " (SELECT path FROM chat_recent_folder WHERE owner=?"
            "  ORDER BY used_at DESC LIMIT ?)",
            (owner or "", owner or "", _RECENT_KEEP))


def recent_folders(owner: str, limit: int = RECENT_LIMIT) -> list[str]:
    """Most recent existing folders, newest first. Seeds from owned
    sessions' cwds so folders worked in before this feature count."""
    out: list[str] = []
    try:
        with db.connect() as conn:
            _ensure_table(conn)
            rows = conn.execute(
                "SELECT path FROM chat_recent_folder WHERE owner=?"
                " ORDER BY used_at DESC LIMIT ?",
                (owner or "", _RECENT_KEEP)).fetchall()
            out = [r["path"] for r in rows]
            if len(out) < limit:
                try:
                    sess = conn.execute(
                        "SELECT cwd, MAX(updated_at) AS u FROM chat_session"
                        " WHERE cwd != '' AND cwd != '/'"
                        " AND (owner=? OR owner='')"
                        " GROUP BY cwd ORDER BY u DESC LIMIT ?",
                        (owner or "", _RECENT_KEEP)).fetchall()
                    for r in sess:
                        if r["cwd"] not in out:
                            out.append(r["cwd"])
                except Exception:  # noqa: BLE001 - table may not exist yet
                    pass
    except Exception:  # noqa: BLE001 - recents must never break chat
        out = []
    existing = []
    for p in out:
        try:
            v = validate_folder(p)
        except ValueError:
            continue
        if v not in existing:
            existing.append(v)
        if len(existing) >= limit:
            break
    return existing


def default_folder(owner: str) -> str:
    """New-chat folder: last used, else home — never ``/``."""
    recents = recent_folders(owner, limit=1)
    if recents:
        return recents[0]
    try:
        return validate_folder(home_dir())
    except ValueError:
        return home_dir()


def resolve_cwd(owner: str, raw: str) -> str:
    """Effective cwd for a turn/session: a valid picked folder wins;
    empty, ``/`` or a since-deleted folder falls back to the default
    instead of spawning at root or crashing the turn."""
    return resolve_cwd_notice(owner, raw)[0]


def resolve_cwd_notice(owner: str, raw: str) -> tuple[str, str]:
    """resolve_cwd plus a user-visible note when a picked folder has
    vanished. Substituting another folder silently left the user
    believing the agent was still working in the folder they picked;
    the harness reports the new cwd to the model, but the human must
    see the change too. Empty/root picks are not a disappearance."""
    raw = (raw or "").strip()
    if raw and raw != "/":
        try:
            return validate_folder(raw), ""
        except ValueError:
            cwd = default_folder(owner)
            return cwd, (f"Folder {raw} no longer exists — "
                         f"this chat is now working in {cwd}.")
    return default_folder(owner), ""


def _children(path: str):
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        yield e.name, e.path
                except OSError:
                    continue
    except OSError:
        return


def search_folders(owner: str, query: str,
                   limit: int = _SEARCH_LIMIT) -> list[str]:
    """Bounded directory search. Path-like queries browse that path's
    children; plain text BFS-matches folder names under home and the
    recent folders (depth/visit/time capped, hidden + huge trees
    skipped unless the query itself starts with a dot)."""
    q = (query or "").strip()
    if not q:
        return recent_folders(owner, limit=limit)
    limit = max(1, min(limit, 50))

    if "/" in q or q.startswith("~"):
        expanded = os.path.expanduser(q)
        base, _, leaf = expanded.rpartition("/")
        base = base or "/"
        leaf = leaf.lower()
        try:
            base = validate_folder(base)
        except ValueError:
            return []
        hits = [p for name, p in _children(base)
                if leaf in name.lower()
                and (leaf.startswith(".") or not name.startswith("."))]
        # The typed path itself, when it is a folder, comes first.
        try:
            exact = validate_folder(expanded)
            hits = [exact] + [h for h in hits if h != exact]
        except ValueError:
            pass
        hits.sort(key=lambda p: (os.path.basename(p).lower(), p))
        return hits[:limit]

    needle = q.lower()
    show_hidden = needle.startswith(".")
    roots: list[str] = []
    for r in [home_dir(), *recent_folders(owner)]:
        try:
            v = validate_folder(r)
        except ValueError:
            continue
        if v not in roots:
            roots.append(v)

    hits: list[tuple[int, int, str]] = []  # (prefix-rank, depth, path)
    seen: set[str] = set()
    visited = 0
    deadline = time.monotonic() + _SEARCH_TIME_CAP
    queue: list[tuple[str, int]] = [(r, 0) for r in roots]
    for r in roots:
        if needle in os.path.basename(r).lower():
            hits.append((0, 0, r))
    while queue and visited < _SEARCH_VISIT_CAP:
        if visited % 256 == 0 and time.monotonic() > deadline:
            break
        path, depth = queue.pop(0)
        if path in seen or depth >= _SEARCH_DEPTH:
            continue
        seen.add(path)
        visited += 1
        for name, child in _children(path):
            if name in _SKIP_DIRS:
                continue
            if name.startswith(".") and not show_hidden:
                continue
            lname = name.lower()
            if needle in lname:
                rank = 0 if lname.startswith(needle) else 1
                hits.append((rank, depth + 1, child))
            queue.append((child, depth + 1))
    hits.sort(key=lambda h: (h[0], h[1], h[2].lower()))
    out: list[str] = []
    for _, _, p in hits:
        if p not in out:
            out.append(p)
        if len(out) >= limit:
            break
    return out
