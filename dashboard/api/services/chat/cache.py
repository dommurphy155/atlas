"""Short-lived cache for harness session discovery.

Scanning ~/.claude, ~/.codex and ~/.hermes takes 0.4-1s per agent on a
real store because it reads and parses transcript heads/tails. That is
far too slow to pay on every agent switch, so results are cached and
refreshed in the background: the caller gets the last known list
instantly and the next call sees the fresh one.

Lane B (session-switch speed): the cache is keyed by AGENT ONLY, with
the scanned limit recorded on the entry. It used to be keyed by
(agent, limit) while the sessions endpoint derived limit from the
requested page (offset + limit + 60), so every load-more step, every
different page size (sidebar 20, operator board 12, atlas probe 1)
was a cache MISS and paid a synchronous transcript rescan on the
request path — the measured 700ms agent switch. Now a scan at any
limit satisfies every shallower request, an exhausted scan (fewer
rows than its limit: the whole store was seen) satisfies any depth,
and a deeper request than the cached scan is the only miss.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

# How long a scan result is served without re-scanning. The refresh is
# background + sessions_changed push, so this only bounds how stale a
# CLI-created session can be before a read triggers its refresh.
TTL_SECONDS = 20.0

_lock = threading.Lock()
# agent -> (stored_at, rows, error, scanned_limit)
_cache: dict[str, tuple[float, list[dict[str, Any]], str, int]] = {}
_inflight: dict[str, int] = {}   # agent -> limit currently scanning
_pending: dict[str, int] = {}    # agent -> deeper limit asked mid-scan
_key_locks: dict[str, threading.Lock] = {}
MAX_ENTRIES = 32
_AGENTS = ("claude", "codex", "hermes", "opencode", "pi")


def _agent(agent: str) -> str | None:
    name = (agent or "").strip().lower()
    return name if name in _AGENTS else None


def _limit(limit: int) -> int:
    try:
        return max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        return 1


def _satisfies(entry: tuple[float, list, str, int], limit: int) -> bool:
    _ts, rows, err, scanned = entry
    if err and not rows:
        return True  # surface the error; stale ts forces a bg retry
    return scanned >= limit or len(rows) < scanned


def _store_locked(agent: str, rows: list, err: str, limit: int) -> None:
    existing = _cache.get(agent)
    if err:
        # Never let a failed scan displace the last good list. Keep the
        # old entry (still stale, so the next read retries); with no old
        # entry store an immediately-stale error entry so callers can
        # surface it instead of rescanning synchronously every read.
        if existing and existing[1]:
            _cache[agent] = (existing[0], existing[1], err, existing[3])
        else:
            _cache[agent] = (0.0, [], err, limit)
        return
    rows = list(rows)[:limit]
    if existing and existing[1] and len(rows) >= limit \
            and existing[3] > limit:
        # A shallow refresh must not shrink a deeper cached scan: fresh
        # rows win, deeper rows the refresh did not reach are kept.
        fresh_ids = {r.get("id") for r in rows}
        merged = rows + [r for r in existing[1]
                         if r.get("id") not in fresh_ids]
        _cache[agent] = (time.time(), merged, "", existing[3])
    else:
        # Exhausted (len < limit) or deeper/equal scan: authoritative.
        _cache[agent] = (time.time(), rows, "", limit)
    while len(_cache) > MAX_ENTRIES:
        _cache.pop(next(iter(_cache)), None)


def get(agent: str, limit: int) -> tuple[list[dict[str, Any]], str, bool] | None:
    """Return ``(sessions, error, stale)`` or None on a miss.

    A hit requires the cached scan to cover ``limit`` (scanned at
    least that deep, or exhausted the store); a shallower cached scan
    is a miss so the caller can refresh deeper in the background.
    """
    name = _agent(agent)
    if name is None:
        return None
    lim = _limit(limit)
    with _lock:
        entry = _cache.get(name)
    if entry is None or not _satisfies(entry, lim):
        return None
    ts, rows, err, _scanned = entry
    return rows[:lim], err, (time.time() - ts) > TTL_SECONDS


def peek(agent: str) -> tuple[list[dict[str, Any]], str, bool, int] | None:
    """Any cached entry for ``agent`` regardless of depth, or None.

    Lets the sessions endpoint tell "scanned before, serve the index
    and refresh behind" from "never scanned, first paint may scan".
    """
    name = _agent(agent)
    if name is None:
        return None
    with _lock:
        entry = _cache.get(name)
    if entry is None:
        return None
    ts, rows, err, scanned = entry
    return rows, err, (time.time() - ts) > TTL_SECONDS, scanned


def refresh(agent: str, limit: int, scan: Callable[[str, int], tuple[list, str]]) -> None:
    """Scan in the caller's thread and store the result.

    Single-flight per agent: a deeper request arriving mid-scan is
    remembered and scanned immediately after, never dropped (that was
    how load-more could wait a whole TTL for its deeper page).
    """
    name = _agent(agent)
    if name is None:
        return
    lim = _limit(limit)
    with _lock:
        if name in _inflight:
            if lim > _inflight[name]:
                _pending[name] = max(lim, _pending.get(name, 0))
            return
        _inflight[name] = lim
    try:
        while True:
            try:
                rows, err = scan(name, lim)
            except Exception as e:  # noqa: BLE001
                rows, err = [], str(e)
            with _lock:
                _store_locked(name, rows, err, lim)
                pending = _pending.pop(name, 0)
                if pending > lim and not err:
                    lim = pending
                    _inflight[name] = lim
                    continue
                break
    finally:
        with _lock:
            _inflight.pop(name, None)
            _pending.pop(name, None)


def scan_once(agent: str, limit: int,
              scan: Callable[[str, int], tuple[list, str]]) -> tuple[list, str]:
    """Single-flight synchronous scan: concurrent callers for the same
    agent coalesce onto one scan instead of each walking the
    transcript store. Only for first paint with no index to serve."""
    name = _agent(agent)
    if name is None:
        return [], f"unknown agent {agent!r}"
    lim = _limit(limit)
    hit = get(name, lim)
    if hit is not None and not hit[2]:
        return hit[0], hit[1]
    with _lock:
        lock = _key_locks.setdefault(name, threading.Lock())
    with lock:
        hit = get(name, lim)
        if hit is not None and not hit[2]:
            return hit[0], hit[1]
        try:
            rows, err = scan(name, lim)
        except Exception as e:  # noqa: BLE001
            rows, err = [], str(e)
        put(name, lim, rows, err)
        return list(rows)[:lim], err


def put(agent: str, limit: int, rows: list[dict[str, Any]], err: str) -> None:
    """Store a scan result under the cache lock (the only write path)."""
    name = _agent(agent)
    if name is None:
        return
    with _lock:
        _store_locked(name, rows, err, _limit(limit))


def invalidate(agent: str = "") -> None:
    with _lock:
        if agent:
            _cache.pop((agent or "").strip().lower(), None)
        else:
            _cache.clear()


__all__ = ["get", "peek", "refresh", "invalidate", "put", "scan_once",
           "TTL_SECONDS"]
