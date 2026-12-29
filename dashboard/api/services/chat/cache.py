"""Short-lived cache for harness session discovery.

Scanning ~/.claude, ~/.codex and ~/.hermes takes 0.2-2s per agent because it
reads and parses transcripts. That is far too slow to pay on every agent switch
or every pane open, so results are cached briefly and refreshed in the
background: the caller gets the last known list instantly and the next call sees
the fresh one.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

# How long a scan result is served without re-scanning. Short enough that a
# session used from the CLI surfaces in the dashboard promptly, long enough that
# switching agents does not re-scan three transcript stores.
TTL_SECONDS = 8.0

_lock = threading.Lock()
_cache: dict[tuple[str, int], tuple[float, list[dict[str, Any]], str]] = {}
_inflight: set = set()
_key_locks: dict[tuple[str, int], threading.Lock] = {}
MAX_ENTRIES = 32
_AGENTS = ("claude", "codex", "hermes", "opencode", "pi")


def _key(agent: str, limit: int) -> tuple[str, int] | None:
    name = (agent or "").strip().lower()
    if name not in _AGENTS:
        return None
    try:
        lim = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        return None
    return (name, lim)


def _store_locked(key, rows, err) -> None:
    if err:
        # Never let a failed scan displace the last good list, and never
        # cache the failure as fresh — that made past sessions vanish
        # for a whole TTL after one transient scan error. Keep the old
        # entry (still stale, so the next read retries the scan); with
        # no old entry, store nothing so the next read scans again.
        return
    _cache[key] = (time.time(), list(rows)[:key[1]], err)
    # Bound the cache: evict oldest entries (insertion order).
    while len(_cache) > MAX_ENTRIES:
        _cache.pop(next(iter(_cache)), None)


def get(agent: str, limit: int) -> tuple[list[dict[str, Any]], str, bool] | None:
    """Return ``(sessions, error, stale)`` or None when nothing is cached.

    Keyed by (agent, limit): rows scanned at limit=50 must not satisfy a
    limit=1000 request by silent truncation.
    """
    key = _key(agent, limit)
    if key is None:
        return None
    with _lock:
        hit = _cache.get(key)
    if hit is None:
        return None
    ts, rows, err = hit
    return rows[:key[1]], err, (time.time() - ts) > TTL_SECONDS


def refresh(agent: str, limit: int, scan: Callable[[str, int], tuple[list, str]]) -> None:
    """Scan in the caller's thread and store the result."""
    key = _key(agent, limit)
    if key is None:
        return
    with _lock:
        if key in _inflight:
            return
        _inflight.add(key)
    try:
        rows, err = scan(key[0], key[1])
    except Exception as e:  # noqa: BLE001
        rows, err = [], str(e)
    finally:
        with _lock:
            _inflight.discard(key)
    with _lock:
        _store_locked(key, rows, err)


def scan_once(agent: str, limit: int,
              scan: Callable[[str, int], tuple[list, str]]) -> tuple[list, str]:
    """Single-flight synchronous scan: concurrent callers for the same
    (agent, limit) coalesce onto one scan instead of each walking the
    transcript store (the offset-0 list path used to scan per request)."""
    key = _key(agent, limit)
    if key is None:
        return [], f"unknown agent {agent!r}"
    hit = get(key[0], key[1])
    if hit is not None and not hit[2]:
        return hit[0], hit[1]
    with _lock:
        lock = _key_locks.get(key)
        if lock is None:
            if len(_key_locks) >= MAX_ENTRIES:
                _key_locks.clear()
            lock = threading.Lock()
            _key_locks[key] = lock
    with lock:
        hit = get(key[0], key[1])
        if hit is not None and not hit[2]:
            return hit[0], hit[1]
        try:
            rows, err = scan(key[0], key[1])
        except Exception as e:  # noqa: BLE001
            rows, err = [], str(e)
        put(key[0], key[1], rows, err)
        return list(rows)[:key[1]], err


def put(agent: str, limit: int, rows: list[dict[str, Any]], err: str) -> None:
    """Store a scan result under the cache lock (the only write path)."""
    key = _key(agent, limit)
    if key is None:
        return
    with _lock:
        _store_locked(key, rows, err)


def invalidate(agent: str = "") -> None:
    with _lock:
        if agent:
            for key in [k for k in _cache if k[0] == agent]:
                _cache.pop(key, None)
        else:
            _cache.clear()


__all__ = ["get", "refresh", "invalidate", "put", "scan_once", "TTL_SECONDS"]