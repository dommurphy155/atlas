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


def get(agent: str, limit: int) -> tuple[list[dict[str, Any]], str, bool] | None:
    """Return ``(sessions, error, stale)`` or None when nothing is cached.

    Keyed by (agent, limit): rows scanned at limit=50 must not satisfy a
    limit=1000 request by silent truncation.
    """
    with _lock:
        hit = _cache.get((agent, limit))
    if hit is None:
        return None
    ts, rows, err = hit
    return rows[:limit], err, (time.time() - ts) > TTL_SECONDS


def refresh(agent: str, limit: int, scan: Callable[[str, int], tuple[list, str]]) -> None:
    """Scan in the caller's thread and store the result."""
    key = (agent, limit)
    with _lock:
        if key in _inflight:
            return
        _inflight.add(key)
    try:
        rows, err = scan(agent, limit)
    except Exception as e:  # noqa: BLE001
        rows, err = [], str(e)
    finally:
        with _lock:
            _inflight.discard(key)
    with _lock:
        _cache[key] = (time.time(), rows, err)


def put(agent: str, limit: int, rows: list[dict[str, Any]], err: str) -> None:
    """Store a scan result under the cache lock (the only write path)."""
    with _lock:
        _cache[(agent, limit)] = (time.time(), rows, err)


def invalidate(agent: str = "") -> None:
    with _lock:
        if agent:
            for key in [k for k in _cache if k[0] == agent]:
                _cache.pop(key, None)
        else:
            _cache.clear()


__all__ = ["get", "refresh", "invalidate", "put", "TTL_SECONDS"]