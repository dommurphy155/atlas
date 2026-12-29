"""Analytics service — real samples only, persisted in metric_samples.

Nothing here invents a number. Every figure is either read from the running
proxy, parsed from the proxy's log, or sampled from those two over time.
"""
from __future__ import annotations

import threading
from typing import Any

from .. import db
from . import key_service, log_service, proxy_client

_SAMPLE_INTERVAL = 30          # seconds between samples
_MAX_AGE = 60 * 24 * 3600      # keep 60 days


def sample_now() -> dict[str, Any]:
    """Take one sample from live sources and persist it."""
    live = proxy_client.live_summary()
    if not isinstance(live, dict):
        live = {}
    keys = live.get("keys") if isinstance(live.get("keys"), dict) else {}
    detail = (proxy_client.key_health() or {}).get("keys", []) or []
    if not isinstance(detail, list):
        detail = []
    detail = [d for d in detail if isinstance(d, dict)]
    lat = [d.get("last_latency_ms") for d in detail if d.get("last_latency_ms")]
    total_req = sum(d.get("total_requests", 0) for d in detail)
    total_err = sum(d.get("total_errors", 0) for d in detail)
    tail = log_service.TAIL.summary()

    row = {
        "active_reqs": keys.get("in_flight", 0),
        "total_keys": keys.get("total", 0),
        "healthy_keys": keys.get("healthy", 0),
        "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else None,
        "error_rate": round((total_err / total_req) * 100, 2) if total_req else 0.0,
        # Requests parsed per minute in the current tail window. (This column
        # previously stored avg_latency_ms — a copy-paste error.)
        "throughput": round(tail.get("total", 0) / 5.0, 2),
    }
    ts = db.now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO metric_samples (ts, active_reqs, total_keys, healthy_keys,"
            " avg_latency_ms, error_rate, throughput) VALUES (?,?,?,?,?,?,?)",
            (ts, row["active_reqs"], row["total_keys"], row["healthy_keys"],
             row["avg_latency_ms"], row["error_rate"], row["throughput"]),
        )
        conn.execute("DELETE FROM metric_samples WHERE ts < ?", (ts - _MAX_AGE,))
    return row


def series(hours: int = 6, bucket: int = 300) -> list[dict[str, Any]]:
    """Time-bucketed series for charts. Real rows only."""
    since = db.now() - hours * 3600
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT ts, active_reqs, total_keys, healthy_keys, avg_latency_ms,"
            " error_rate FROM metric_samples WHERE ts >= ? ORDER BY ts", (since,)
        ).fetchall()
    out: list[dict[str, Any]] = []
    cur_bucket = None
    acc: dict[str, Any] = {}
    n = 0
    for r in rows:
        b = r["ts"] // bucket
        if b != cur_bucket:
            if cur_bucket is not None and n:
                out.append({k: (round(v / n, 2) if isinstance(v, float) else v)
                            for k, v in acc.items()})
            cur_bucket = b
            # avg_* and error_rate are rates: summing them across a bucket
            # reports a total that grows with sample count. active_reqs is an
            # instantaneous gauge, so it is the one that averages.
            # healthy_keys is a gauge like active_reqs: float accumulator
            # so the flush below averages it (an int accumulator was
            # emitted as a SUM that grew with the sample count).
            acc = {"ts": b * bucket, "active_reqs": 0.0, "healthy_keys": 0.0,
                   "avg_latency_ms": 0.0, "error_rate": 0.0, "samples": 0}
            n = 0
        acc["active_reqs"] += r["active_reqs"] or 0.0
        acc["healthy_keys"] += r["healthy_keys"] or 0
        acc["avg_latency_ms"] += r["avg_latency_ms"] or 0.0
        acc["error_rate"] += r["error_rate"] or 0.0
        acc["samples"] += 1
        n += 1
    if cur_bucket is not None and n:
        last = {k: (round(v / n, 2) if isinstance(v, float) else v)
                for k, v in acc.items()}
        last["ts"] = cur_bucket * bucket
        out.append(last)
    return out


def model_usage(limit: int = 20) -> list[dict[str, Any]]:
    """Model/provider/error breakdown from the assembled request records."""
    counts: dict[str, dict[str, Any]] = {}
    for r in log_service.TAIL.requests(limit=2000):
        model = r.get("model") or "unknown"
        e = counts.setdefault(model, {"model": model, "requests": 0, "errors": 0,
                                      "provider": r.get("provider") or ""})
        e["requests"] += 1
        if r.get("state") == "failed":
            e["errors"] += 1
    out = sorted(counts.values(), key=lambda x: -x["requests"])[:limit]
    for e in out:
        e["error_rate"] = round(e["errors"] / e["requests"] * 100, 1) if e["requests"] else 0.0
    return out


def key_utilisation(limit: int = 15) -> list[dict[str, Any]]:
    """Per-key request counts joined to live health, masked."""
    live_keys = (proxy_client.key_health() or {}).get("keys", [])
    if not isinstance(live_keys, list):
        live_keys = []
    live = {d["index"]: d for d in live_keys
            if isinstance(d, dict) and "index" in d}
    counts: dict[int, int] = {}
    for r in log_service.TAIL.requests(limit=2000):
        ki = r.get("key_index")
        if ki is not None:
            counts[ki] = counts.get(ki, 0) + 1
    # Log key_index and live health are POOL indices (enabled/deduped
    # order), so masked names must join on pool_index, not the raw file
    # line number — they diverge after any comment/disabled/duplicate line.
    masked = {k["pool_index"]: k["masked"] for k in key_service.list_keys()
              if k.get("pool_index") is not None}
    out = []
    for idx, n in sorted(counts.items(), key=lambda x: -x[1])[:limit]:
        d = live.get(idx, {})
        out.append({
            "index": idx,
            "masked": masked.get(idx, f"#{idx}"),
            "requests": n,
            "errors": d.get("total_errors", 0),
            "state": d.get("state", "UNKNOWN"),
            "last_latency_ms": d.get("last_latency_ms"),
        })
    return out


class Sampler(threading.Thread):
    """Background sampler — the only writer of metric_samples."""

    daemon = True

    def __init__(self) -> None:
        super().__init__(name="atlas-analytics", daemon=True)
        self._stop_event = threading.Event()  # NOT _stop: Thread._stop() is a method

    def run(self) -> None:
        import logging
        log = logging.getLogger(__name__ + ".sampler")
        failures = 0

        def _tick() -> None:
            nonlocal failures
            try:
                log_service.poll()
                sample_now()
                if failures:
                    log.info("analytics sampler recovered after %d failure(s)", failures)
                    failures = 0
            except Exception:  # noqa: BLE001 — a sampler must never die…
                failures += 1
                # …but a permanently broken DB/proxy must not fail silently
                # forever: log the first failure and hourly repeats.
                if failures == 1 or failures % 120 == 0:
                    log.warning("analytics sampler failing (%d consecutive)",
                                failures, exc_info=True)

        # Sample immediately so the first chart has a point, then on interval.
        _tick()
        while not self._stop_event.wait(_SAMPLE_INTERVAL):
            _tick()

    def stop(self) -> None:
        self._stop_event.set()


_SAMPLER: Sampler | None = None


def start_sampler() -> None:
    global _SAMPLER
    if _SAMPLER is None:
        _SAMPLER = Sampler()
        _SAMPLER.start()


def stop_sampler() -> None:
    global _SAMPLER
    if _SAMPLER is not None:
        _SAMPLER.stop()
        _SAMPLER = None


def overview() -> dict[str, Any]:
    return {
        "series": series(hours=6),
        "models": model_usage(),
        "keys": key_utilisation(),
        "samples": len(series(hours=24)),
        "interval_seconds": _SAMPLE_INTERVAL,
    }


_HARNESS_DISPLAY = {"claude": "Claude Code", "codex": "Codex",
                    "hermes": "Hermes", "opencode": "OpenCode", "pi": "Pi"}


def harness_usage(owner: str) -> dict[str, Any]:
    """Per-harness usage from stored chat data only (Overview card).

    Sessions = owned chat sessions plus discovered CLI sessions not yet
    adopted (agent_ref de-duplicated, so an adopted conversation counts
    once). Requests = stored user messages in owned sessions. Tokens /
    cost = provider-reported usage summed from stored ``done`` events —
    the same source as the per-session usage endpoint. A harness whose
    provider never reported usage gets ``has_usage: False`` and null
    token/cost figures, so the UI shows an honest dash, not a zero
    dressed as data. Everything is owner-scoped like the chat list.
    """
    import json as _json

    out: dict[str, dict[str, Any]] = {
        agent: {
            "agent": agent, "display": display, "sessions": 0,
            "owned_sessions": 0, "discovered_sessions": 0,
            "requests": 0, "input_tokens": 0, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "total_tokens": None, "cost_usd": None, "has_usage": False,
            "last_activity": None,
        }
        for agent, display in _HARNESS_DISPLAY.items()
    }
    try:
        with db.connect() as conn:
            owned_refs: dict[str, set[str]] = {a: set() for a in out}
            rows = conn.execute(
                "SELECT agent, agent_ref, updated_at FROM chat_session "
                "WHERE (owner = ? OR owner = '')", (owner or "",)).fetchall()
            for r in rows:
                entry = out.get(r["agent"])
                if entry is None:
                    continue
                entry["owned_sessions"] += 1
                if r["agent_ref"]:
                    owned_refs[r["agent"]].add(r["agent_ref"])
                ts = r["updated_at"] or 0
                if ts and (entry["last_activity"] is None
                           or ts > entry["last_activity"]):
                    entry["last_activity"] = ts
            try:
                disc = conn.execute(
                    "SELECT agent, agent_ref, updated_at "
                    "FROM chat_discovered").fetchall()
            except Exception:  # noqa: BLE001 - table may predate discovery
                disc = []
            for r in disc:
                entry = out.get(r["agent"])
                if entry is None or r["agent_ref"] in owned_refs[r["agent"]]:
                    continue
                entry["discovered_sessions"] += 1
                ts = r["updated_at"] or 0
                if ts and (entry["last_activity"] is None
                           or ts > entry["last_activity"]):
                    entry["last_activity"] = ts
            req_rows = conn.execute(
                "SELECT s.agent AS agent, COUNT(*) AS n FROM chat_message m "
                "JOIN chat_session s ON s.id = m.session_id "
                "WHERE m.role = 'user' AND (s.owner = ? OR s.owner = '') "
                "GROUP BY s.agent", (owner or "",)).fetchall()
            for r in req_rows:
                if r["agent"] in out:
                    out[r["agent"]]["requests"] = int(r["n"])
            # Provider-reported usage, same payload shape the per-session
            # usage endpoint aggregates (store.session_usage).
            usage_rows = conn.execute(
                "SELECT s.agent AS agent, e.meta AS meta FROM chat_event e "
                "JOIN chat_session s ON s.id = e.session_id "
                "WHERE e.kind = 'done' AND e.meta != '' "
                "AND (s.owner = ? OR s.owner = '') "
                "ORDER BY e.ts DESC LIMIT 50000", (owner or "",)).fetchall()
    except Exception:  # noqa: BLE001 - chat tables may not exist yet
        usage_rows = []
    for r in usage_rows:
        entry = out.get(r["agent"])
        if entry is None:
            continue
        try:
            payload = _json.loads(r["meta"] or "{}")
        except ValueError:
            continue
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if not isinstance(usage, dict):
            continue
        counted = False
        for key in ("input_tokens", "output_tokens", "cache_read_tokens",
                    "cache_creation_tokens"):
            v = usage.get(key)
            if isinstance(v, (int, float)) and v > 0:
                entry[key] += int(v)
                counted = True
        cost = payload.get("cost_usd")
        if isinstance(cost, (int, float)) and cost > 0:
            entry["cost_usd"] = (entry["cost_usd"] or 0.0) + float(cost)
            counted = True
        if counted:
            entry["has_usage"] = True
    for entry in out.values():
        entry["sessions"] = (entry["owned_sessions"]
                             + entry["discovered_sessions"])
        if entry["has_usage"]:
            entry["total_tokens"] = (entry["input_tokens"]
                                     + entry["output_tokens"])
    return {"harnesses": list(out.values()),
            "source": "stored chat sessions, messages and "
                      "provider-reported usage"}
