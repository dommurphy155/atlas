"""Agent-native free model lanes.

OpenCode ships free models that only work *inside* OpenCode (its
free tier 403s other clients). Those must never become Atlas proxy
providers —
that would be spoofing another client's free tier. Instead a chat
session can carry a native lane in its ``model`` column:

    native:<provider>/<model-id>     e.g. native:opencode/big-pickle

Empty model = Atlas routing (the global proxy model), unchanged.
Picking a native model is per-session: it never writes
runtime_provider.json and never restarts the proxy.

The roster rotates fast, so it is discovered live from a
machine-readable source and cached; the seed lists below are only a fallback and are
labelled ``source: "seed"`` so the UI can say they may be stale.
"""
from __future__ import annotations

import json
import time
import urllib.request
from typing import Any

# agent -> native provider id used in the lane string
# OpenCode only: Hermes/Pi native free lanes needed their own
# sign-ins and were dropped (2026-12-29) — Atlas routing covers them.
AGENT_PROVIDER = {
    "opencode": "opencode",
}

LANE_LABEL = {
    "opencode": "OpenCode free — native, this agent only",
}

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_TTL = 6 * 3600


def parse_native(model: str) -> tuple[str, str] | None:
    """``native:opencode/big-pickle`` -> ("opencode", "big-pickle")."""
    m = (model or "").strip()
    if not m.startswith("native:"):
        return None
    rest = m[len("native:"):]
    provider, sep, model_id = rest.partition("/")
    if not sep or not provider or not model_id:
        return None
    return provider, model_id


def is_native_for(agent: str, model: str) -> bool:
    parsed = parse_native(model)
    return bool(parsed) and AGENT_PROVIDER.get((agent or "").lower()) == parsed[0]


def _entry(agent: str, model_id: str, name: str, note: str = "",
           badges: list[str] | None = None, context: str = "") -> dict[str, Any]:
    provider = AGENT_PROVIDER[agent]
    return {
        "id": model_id,
        "lane": f"native:{provider}/{model_id}",
        "name": name,
        "note": note,
        "badges": badges or [],
        "context": context,
    }


# --- seeds (fallback only; labelled stale in the UI) -----------------------
# OpenCode free roster + data terms, opencode.ai/docs/console/models
# (checked 2026-12-29). Jev excluded: decision model, not chat.
_OPENCODE_SEED = [
    ("big-pickle", "Big Pickle", "May be retained and used to improve the model."),
    ("claude-ember-1.1-free", "Muse Ember 1.1 Free",
     "Not trained on; kept 30 days; region-limited."),
    ("tidepool-alpha-free", "Tidepool Alpha Free",
     "May be retained and used to improve the model."),
    ("iceman-free", "Iceman Free",
     "May be retained and used to improve the model."),
    ("deepseek-v4.1-flash-1214-free", "DeepSeek V4.1 Flash 1214 Free",
     "Zero retention, no training."),
    ("flint-1.1-free", "Flint 1.1 Free",
     "May be used to improve the model; kept 30 days."),
    ("hy4.1-flash-free", "Hy4.1 flash Free", "Zero retention, no training."),
    ("mimo-v2.6-flash-free", "MiMo-V2.6-Flash Free", ""),
    ("nemotron-3.5-lightning-free", "Nemotron 3.5 Lightning Free",
     "NVIDIA free-tier endpoint — rate limits may apply; prompts may be logged."),
    ("nemotron-3.5-super-vl-free", "Nemotron 3.5 Super VL Free",
     "NVIDIA free-tier endpoint — rate limits may apply; prompts may be logged."),
]
_OPENCODE_NOTES = {mid: note for mid, _n, note in _OPENCODE_SEED}


def _opencode_live() -> list[dict[str, Any]] | None:
    """Zero-cost chat models from models.dev (the catalogue OpenCode
    itself reads). Returns None on any failure -> seed fallback."""
    try:
        req = urllib.request.Request(
            "https://models.dev/api.json",
            headers={"User-Agent": "atlas-dashboard"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        models = (data.get("opencode") or {}).get("models") or {}
        out = []
        for mid, m in models.items():
            if not isinstance(m, dict):
                continue
            cost = m.get("cost") or {}
            if float(cost.get("input") or 0) or float(cost.get("output") or 0):
                continue
            if m.get("status") == "deprecated":
                continue
            if "jev" in mid.lower():
                continue  # decision model, own endpoint, not chat
            modalities = (m.get("modalities") or {}).get("output") or ["text"]
            if "text" not in modalities:
                continue
            limit = m.get("limit") or {}
            ctx = limit.get("context")
            out.append(_entry(
                "opencode", mid, str(m.get("name") or mid),
                note=_OPENCODE_NOTES.get(mid, ""),
                badges=["native free", "no account", "limited time"],
                context=f"{int(ctx) // 1000}K" if ctx else ""))
        return out or None
    except Exception:  # noqa: BLE001 — discovery is best-effort
        return None


def catalogue(agent: str) -> dict[str, Any]:
    """Native free models for one agent, or an empty lane."""
    agent = (agent or "").lower()
    if agent not in AGENT_PROVIDER:
        return {"agent": agent, "lane": "", "models": [], "source": "none",
                "connected": True, "connect_hint": ""}
    cached = _CACHE.get(agent)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        return cached[1]

    live = _opencode_live()
    if live:
        models, source = live, "live"
    else:
        models = [_entry("opencode", mid, name, note=note,
                         badges=["native free", "no account",
                                 "limited time"])
                  for mid, name, note in _OPENCODE_SEED]
        source = "seed"

    result = {
        "agent": agent,
        "lane": LANE_LABEL[agent],
        "models": models,
        "source": source,
        "connected": True,
        "connect_hint": "",
    }
    _CACHE[agent] = (time.time(), result)
    return result
