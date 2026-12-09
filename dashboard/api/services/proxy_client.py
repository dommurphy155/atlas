"""Proxy client — live state from the running proxy over HTTP.

Dashboard is independent: if the proxy is down this returns a clean
'unreachable' state rather than raising.
"""
from __future__ import annotations

import time

import httpx

from ..config import PROXY_BASE

_client: httpx.Client | None = None


def _shared_client() -> httpx.Client:
    """One pooled client for all proxy calls (was: a fresh Client per call,
    so every 5s poll paid full connection setup three times over)."""
    global _client
    if _client is None:
        _client = httpx.Client(timeout=3.0)
    return _client


def _get(path: str, timeout: float = 3.0):
    """Return (data, error_category). error is None on success, else one of
    unreachable|timeout|http|bad_json - callers can finally distinguish
    'proxy down' from 'proxy returned nonsense' (both used to be None)."""
    try:
        r = _shared_client().get(f"{PROXY_BASE}{path}", timeout=timeout)
        r.raise_for_status()
        return r.json(), None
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


def key_health() -> dict | None:
    return _get_data("/health/keys")


def stats() -> dict | None:
    return _get_data("/stats")


def root_info() -> dict | None:
    return _get_data("/")


def live_summary() -> dict:
    """Aggregated status for the overview — never fabricates numbers.

    Deliberately omits per-key detail: the overview polls every few seconds and
    1000+ key records per poll is wasted bandwidth. /health/keys serves detail.
    """
    h, err = _get("/health")
    kh = (kh_data := _get_data("/health/keys"))
    root = root_info()
    reachable = h is not None
    keys_summary = (kh or {}).get("summary") or (h or {}).get("keys") or {}
    return {
        "reachable": reachable,
        "proxy_error": err,
        "checked_at": int(time.time()),
        "proxy": {
            "status": (h or {}).get("status", "unreachable"),
            "listen": (h or {}).get("listen", ""),
        },
        "keys": {
            "total": keys_summary.get("total", 0),
            "healthy": keys_summary.get("healthy", 0),
            "cooling": keys_summary.get("cooling", 0),
            "suspended": keys_summary.get("suspended", 0),
            "in_flight": keys_summary.get("in_flight", 0),
        },
        "service": (root or {}).get("service", "Atlas Proxy"),
        "version": (root or {}).get("version", ""),
        "provider": (root or {}).get("provider", ""),
        "default_model": (root or {}).get("default_model", ""),
    }
