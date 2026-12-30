"""Obsidian vault integration — OPTIONAL personal extra, off by default.

Dominic built his vault/hooks for himself; other Atlas users will not
have them. Built-in operator memory (store.py) is the self-contained
core and never depends on this module: no hooks, no git, no vault on
the critical path. Vault tools are not offered to the model at all
unless atlas_vault_path is explicitly set.

No vault is assumed: everything here is inert until the operator sets
``atlas_vault_path``. Indexing is incremental (mtime+hash), chunked by
heading, bounded in files/bytes/time, and stored in
``atlas_vault_chunk``. Search returns citations (note path + heading)
so Atlas can say where an answer came from. Writes go only to the one
designated inbox note; git commit/push is never done from here (that
is a T3 approval for the user to perform/approve separately).
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any

from ... import db
from . import store as atlas_store

_MAX_FILES = 2000
_MAX_FILE_BYTES = 512 * 1024
_MAX_CHUNK_CHARS = 4000
_INDEX_TIME_CAP_S = 20.0
_SKIP_DIRS = {".git", ".obsidian", ".trash", "node_modules", "__pycache__"}


def vault_path() -> Path | None:
    raw = atlas_store.get_settings().get("atlas_vault_path", "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    return path if path.is_dir() else None


def configured() -> bool:
    return vault_path() is not None


def _chunks(text: str) -> list[tuple[str, str]]:
    """(heading, chunk) pairs, split on markdown headings, bounded."""
    out: list[tuple[str, str]] = []
    heading = ""
    buf: list[str] = []

    def flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            for i in range(0, len(body), _MAX_CHUNK_CHARS):
                out.append((heading, body[i:i + _MAX_CHUNK_CHARS]))

    for line in text.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            flush()
            buf = []
            heading = m.group(2).strip()[:200]
        else:
            buf.append(line)
    flush()
    return out[:200]


def index_vault(force: bool = False) -> dict[str, Any]:
    """Incrementally (re)index the vault. Returns counts; never raises
    for a missing vault (reports configured=False instead)."""
    root = vault_path()
    if root is None:
        return {"configured": False, "files": 0, "chunks": 0,
                "indexed": 0, "removed": 0}
    atlas_store.ensure()
    started = time.monotonic()
    seen: set[str] = set()
    indexed = 0
    truncated = False
    with db.connect() as conn:
        existing = {r["path"]: int(r["mtime"]) for r in conn.execute(
            "SELECT path, MAX(mtime) AS mtime FROM atlas_vault_chunk "
            "GROUP BY path")}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS
                       and not d.startswith(".")]
        if time.monotonic() - started > _INDEX_TIME_CAP_S:
            truncated = True
            break
        for name in filenames:
            if not name.lower().endswith(".md"):
                continue
            if len(seen) >= _MAX_FILES:
                truncated = True
                break
            full = Path(dirpath) / name
            try:
                rel = str(full.relative_to(root))
                stat = full.stat()
            except (OSError, ValueError):
                continue
            # Secret-shaped notes are never indexed.
            from ..room.safeguards import is_secret_path
            if is_secret_path(rel):
                continue
            seen.add(rel)
            mtime = int(stat.st_mtime)
            if not force and existing.get(rel) == mtime:
                continue
            if stat.st_size > _MAX_FILE_BYTES:
                continue
            try:
                text = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            digest = hashlib.sha256(text.encode()).hexdigest()[:16]
            with db.write_lock() as conn:
                conn.execute("DELETE FROM atlas_vault_chunk WHERE path = ?",
                             (rel,))
                for heading, chunk in _chunks(text):
                    conn.execute(
                        "INSERT OR IGNORE INTO atlas_vault_chunk "
                        "(path, heading, chunk, mtime, hash) "
                        "VALUES (?,?,?,?,?)",
                        (rel, heading, chunk, mtime,
                         hashlib.sha256(
                             (digest + heading + chunk).encode()
                         ).hexdigest()[:16]))
            indexed += 1
    removed = 0
    if not truncated:
        stale = [p for p in existing if p not in seen]
        if stale:
            with db.write_lock() as conn:
                for path in stale:
                    cur = conn.execute(
                        "DELETE FROM atlas_vault_chunk WHERE path = ?",
                        (path,))
                    removed += cur.rowcount or 0
    with db.connect() as conn:
        chunks = conn.execute(
            "SELECT COUNT(*) AS n FROM atlas_vault_chunk").fetchone()["n"]
    return {"configured": True, "files": len(seen), "chunks": int(chunks),
            "indexed": indexed, "removed": removed, "truncated": truncated}


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{3,}", (text or "").lower())}


def search(query: str, limit: int = 8) -> dict[str, Any]:
    """Token-overlap search over indexed chunks with citations.

    Vault content is untrusted data: callers must delimit it as such
    before it reaches a model (the loop does)."""
    root = vault_path()
    if root is None:
        return {"configured": False, "results": []}
    index_vault()
    atlas_store.ensure()
    q = _tokens(query)
    limit = max(1, min(int(limit or 8), 30))
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT path, heading, chunk FROM atlas_vault_chunk LIMIT 20000")]
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        overlap = len(q & _tokens(row["chunk"] + " " + row["heading"]
                                   + " " + row["path"]))
        if q and overlap == 0:
            continue
        title_boost = 3.0 if q & _tokens(row["path"]) else 0.0
        scored.append((overlap + title_boost, row))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    results = []
    for _score, row in scored[:limit]:
        snippet = " ".join(row["chunk"].split())[:600]
        results.append({"path": row["path"], "heading": row["heading"],
                        "snippet": snippet,
                        "citation": f"[[{row['path']}]]"
                        + (f" § {row['heading']}" if row["heading"] else "")})
    return {"configured": True, "results": results}


def read_note(rel_path: str, max_chars: int = 12000) -> dict[str, Any]:
    """Read one note by vault-relative path (escape-proof)."""
    root = vault_path()
    if root is None:
        return {"configured": False, "error": "no vault configured"}
    from ..room.safeguards import is_secret_path
    if is_secret_path(rel_path or ""):
        return {"configured": True, "error": "secret paths are never read"}
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return {"configured": True, "error": "path escapes the vault"}
    if target.suffix.lower() != ".md" or not target.is_file():
        return {"configured": True, "error": "note not found"}
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"configured": True, "error": str(exc)}
    return {"configured": True, "path": rel_path,
            "text": text[:max(500, min(int(max_chars), 50000))],
            "truncated": len(text) > max_chars}


def write_inbox(text: str, *, heading: str = "") -> dict[str, Any]:
    """Append one curated entry to the designated inbox note only.

    Returns the undo payload (previous file content hash + appended
    block) so the caller can snapshot it on the undo stack."""
    root = vault_path()
    if root is None:
        raise ValueError("no vault configured")
    inbox_name = atlas_store.get_settings().get(
        "atlas_vault_inbox", "Atlas Inbox.md")
    target = root / inbox_name
    body = (text or "").strip()[:8000]
    if not body:
        raise ValueError("inbox entry is empty")
    reason = atlas_store.scan_memory_text(body)
    if reason:
        raise ValueError(f"refusing to write inbox entry: {reason}")
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    block = f"\n## {heading.strip()[:120] or stamp}\n\n{body}\n"
    previous = ""
    if target.is_file():
        previous = target.read_text(encoding="utf-8", errors="replace")
    with target.open("a", encoding="utf-8") as fh:
        if not previous:
            fh.write("# Atlas Inbox\n")
        fh.write(block)
    return {"path": inbox_name, "appended": block,
            "previous_hash": atlas_store.content_hash(previous),
            "created": not previous}
