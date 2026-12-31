"""Proxy client — live state from the running proxy over HTTP.

Dashboard is independent: if the proxy is down this returns a clean
'unreachable' state rather than raising.
"""
from __future__ import annotations

import copy
import threading
import time

import httpx

from ..config import PROXY_BASE

_client: httpx.Client | None = None


def _shared_client() -> httpx.Client:
    """One pooled client for all proxy calls (was: a fresh Client per call,
    so every 5s poll paid full connection setup three times over)."""
    global _client
    if _client is None:
        # trust_env=False: the proxy is a local service; honouring
        # HTTP(S)_PROXY/NO_PROXY from the environment can route loopback
        # calls through an egress proxy (or break on bracketed IPv6
        # NO_PROXY entries) and report a healthy proxy as unreachable.
        _client = httpx.Client(timeout=3.0, trust_env=False)
    return _client


def _get(path: str, timeout: float = 3.0):
    """Return (data, error_category). error is None on success, else one of
    unreachable|timeout|http|bad_json - callers can finally distinguish
    'proxy down' from 'proxy returned nonsense' (both used to be None)."""
    try:
        r = _shared_client().get(f"{PROXY_BASE}{path}", timeout=timeout)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            # Every proxy endpoint here returns an object; a JSON
            # list/scalar (wrong service on the port, proxy bug) must be
            # bad_json, not a 500 in every caller's .get().
            return None, "bad_json"
        return data, None
    except httpx.TimeoutException:
        return None, "timeout"
    except httpx.HTTPStatusError:
        return None, "http"
    except httpx.ConnectError:
        return None, "unreachable"
    except Exception:
        return None, "unreachable"


def _get_data(path: str, timeout: float = 3.0):
    """Back-compat wrapper: data or None (error detail lives in _get)."""
    return _get(path, timeout)[0]


def health() -> dict | None:
    return _get_data("/health")


def reachable(timeout: float = 1.0) -> bool:
    """Cheap proxy liveness for chat: one short /health probe.

    Connection-refused (proxy stopped) returns immediately; the short
    timeout bounds the running-but-wedged case so send fail-fast and
    the chat banner never hang on the full 3s client timeout.
    """
    data, _err = _get("/health", timeout=timeout)
    return data is not None


# Short-TTL dedup cache for the two hot polls. /health/keys is ~215KB of
# per-key detail and live_summary() + key_health() are called back-to-back
# by overview/analytics/monitor (and polled every few seconds by several
# pages), so each poll used to fetch+parse that payload two or more times
# (~14ms a fetch). A 2s TTL collapses a poll burst into one fetch; the
# data is display/sample state, and reachable() stays uncached for
# fail-fast chat. Fetches run under the lock so concurrent callers dedup
# onto one in-flight fetch instead of stampeding; the lock is therefore
# held for at most the client timeout, and waiters get the cached result
# (including a cached failure) rather than each hanging in turn.
_CACHE_TTL_SECONDS = 2.0
_cache_lock = threading.RLock()
_cache: dict[str, tuple[float, object]] = {}


def _reset_caches() -> None:
    """Drop cached live state (tests; also a manual freshness lever)."""
    with _cache_lock:
        _cache.clear()


def _cached(key: str, fetch):
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and time.monotonic() < hit[0]:
            return hit[1]
        value = fetch()
        _cache[key] = (time.monotonic() + _CACHE_TTL_SECONDS, value)
        return value


def _key_health_cached() -> dict | None:
    return _cached("key_health", lambda: _get_data("/health/keys"))


def key_health() -> dict | None:
    """Per-key detail, deduped within the TTL window above.

    Returns a shallow copy (top level + keys list); nested per-key dicts
    are shared with the cache and must be treated as read-only.
    """
    value = _key_health_cached()
    if not isinstance(value, dict):
        return value
    out = dict(value)
    if isinstance(out.get("keys"), list):
        out["keys"] = list(out["keys"])
    return out


def stats() -> dict | None:
    return _get_data("/stats")


def root_info() -> dict | None:
    return _get_data("/")


def live_summary() -> dict:
    """Aggregated status for the overview — never fabricates numbers.

    Deliberately omits per-key detail: the overview polls every few seconds and
    1000+ key records per poll is wasted bandwidth. /health/keys serves detail.
    Cached for the same short TTL as key_health() (see above), sharing its
    /health/keys fetch; checked_at is when the cached sample was taken.
    """
    return copy.deepcopy(_cached("live_summary", _live_summary_uncached))


def _live_summary_uncached() -> dict:
    h, err = _get("/health")
    kh = _key_health_cached()
    root = root_info()
    reachable = h is not None
    h = h if isinstance(h, dict) else {}
    kh = kh if isinstance(kh, dict) else {}
    root = root if isinstance(root, dict) else {}
    keys_summary = kh.get("summary") or h.get("keys") or {}
    if not isinstance(keys_summary, dict):
        keys_summary = {}
    return {
        "reachable": reachable,
        "proxy_error": err,
        "checked_at": int(time.time()),
        "proxy": {
            "status": h.get("status", "unreachable"),
            "listen": h.get("listen", ""),
        },
        "keys": {
            "total": keys_summary.get("total", 0),
            "healthy": keys_summary.get("healthy", 0),
            "cooling": keys_summary.get("cooling", 0),
            "suspended": keys_summary.get("suspended", 0),
            "in_flight": keys_summary.get("in_flight", 0),
        },
        "service": root.get("service", "Atlas Proxy"),
        "version": root.get("version", ""),
        "provider": root.get("provider", ""),
        "default_model": root.get("default_model", ""),
    }
