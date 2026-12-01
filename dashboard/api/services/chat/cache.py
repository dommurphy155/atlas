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
from typing import Any, Callable, Dict, List, Optional, Tuple

# How long a scan result is served without re-scanning. Short enough that a
# session used from the CLI surfaces in the dashboard promptly, long enough that
# switching agents does not re-scan three transcript stores.
TTL_SECONDS = 8.0

_lock = threading.Lock()
_cache: Dict[str, Tuple[float, List[Dict[str, Any]], str]] = {}
_inflight: set = set()


def get(agent: str, limit: int) -> Optional[Tuple[List[Dict[str, Any]], str, bool]]:
    """Return ``(sessions, error, stale)`` or None when nothing is cached."""
    with _lock:
        hit = _cache.get(agent)
    if hit is None:
        return None
    ts, rows, err = hit
    return rows[:limit], err, (time.time() - ts) > TTL_SECONDS


def refresh(agent: str, limit: int, scan: Callable[[str, int], Tuple[List, str]]) -> None:
    """Scan in the caller's thread and store the result."""
    with _lock:
        if agent in _inflight:
            return
        _inflight.add(agent)
    try:
        rows, err = scan(agent, limit)
    except Exception as e:  # noqa: BLE001
        rows, err = [], str(e)
    finally:
        with _lock:
            _inflight.discard(agent)
    with _lock:
        _cache[agent] = (time.time(), rows, err)


def invalidate(agent: str = "") -> None:
    with _lock:
        if agent:
            _cache.pop(agent, None)
        else:
            _cache.clear()


__all__ = ["get", "refresh", "invalidate", "TTL_SECONDS"]