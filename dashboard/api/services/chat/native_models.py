"""Agent-native free model lanes.

Some agents ship their own free models that only work *inside* that
agent (OpenCode's free tier 403s other clients; Nous Portal's free
plan only applies through Hermes' OAuth sign-in; Pi's free Flint is
a Radius login). Those must never become Atlas proxy providers —
that would be spoofing another client's free tier. Instead a chat
session can carry a native lane in its ``model`` column:

    native:<provider>/<model-id>     e.g. native:opencode/big-pickle
                                          native:radius/recursive/flint
                                          native:nous/upstage/solar-mini-4-5:free

Empty model = Atlas routing (the global proxy model), unchanged.
Picking a native model is per-session: it never writes
runtime_provider.json and never restarts the proxy.

Catalogues rotate fast (Hermes went 3 free models -> 1 in a month),
so lists are discovered live where a machine-readable source exists
and cached; the seed lists below are only a fallback and are
labelled ``source: "seed"`` so the UI can say they may be stale.
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any

# agent -> native provider id used in the lane string
AGENT_PROVIDER = {
    "opencode": "opencode",
    "pi": "radius",
    "hermes": "nous",
}

LANE_LABEL = {
    "opencode": "OpenCode free — native, this agent only",
    "pi": "Radius free — native, this agent only",
    "hermes": "Nous Portal free — native, this agent only",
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
     "NVIDIA trial endpoint — logged; no personal/confidential data."),
    ("nemotron-3.5-super-vl-free", "Nemotron 3.5 Super VL Free",
     "NVIDIA trial endpoint — logged; no personal/confidential data."),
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


def _hermes_connected() -> bool:
    home = Path(os.environ.get("HERMES_HOME")
                or Path.home() / ".hermes").expanduser()
    auth = home / "auth.json"
    try:
        if not auth.is_file():
            return False
        data = json.loads(auth.read_text(encoding="utf-8", errors="replace"))
        text = json.dumps(data).lower()
        return "nous" in text
    except Exception:  # noqa: BLE001
        return False


def _pi_connected() -> bool:
    # Pi stores provider logins under ~/.pi/agent (auth.json).
    for candidate in (Path.home() / ".pi" / "agent" / "auth.json",
                      Path.home() / ".pi" / "auth.json"):
        try:
            if candidate.is_file() and "radius" in candidate.read_text(
                    encoding="utf-8", errors="replace").lower():
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def catalogue(agent: str) -> dict[str, Any]:
    """Native free models for one agent, or an empty lane."""
    agent = (agent or "").lower()
    if agent not in AGENT_PROVIDER:
        return {"agent": agent, "lane": "", "models": [], "source": "none",
                "connected": True, "connect_hint": ""}
    cached = _CACHE.get(agent)
    if cached and time.time() - cached[0] < _CACHE_TTL:
        return cached[1]

    models: list[dict[str, Any]] = []
    source = "seed"
    connected = True
    connect_hint = ""

    if agent == "opencode":
        live = _opencode_live()
        if live:
            models, source = live, "live"
        else:
            models = [_entry("opencode", mid, name, note=note,
                             badges=["native free", "no account",
                                     "limited time"])
                      for mid, name, note in _OPENCODE_SEED]
    elif agent == "pi":
        connected = _pi_connected()
        connect_hint = ("Run `pi` in a terminal, then `/login radius`, "
                        "then pick Flint here. Atlas routing keeps "
                        "working either way.")
        models = [_entry(
            "pi", "recursive/flint", "(Free) Flint (trains on data)",
            note="Trains on your data. Radius sign-in required; "
                 "free-model daily limit applies.",
            badges=["native free", "sign-in required", "trains on data"],
            context="262K")]
    elif agent == "hermes":
        connected = _hermes_connected()
        connect_hint = ("Run `hermes setup --portal` in a terminal to "
                        "sign in to Nous Portal (free plan). Atlas "
                        "routing keeps working either way — the native "
                        "lane only applies to chats where you pick it.")
        models = [_entry(
            "hermes", "upstage/solar-mini-4-5:free",
            "Upstage Solar Mini 4.5 (free)",
            note="Nous Portal free plan; free in Hermes until "
                 "6 Jan 2027 (UTC), then it rotates off.",
            badges=["native free", "sign-in required", "limited time"],
            context="524K")]

    result = {
        "agent": agent,
        "lane": LANE_LABEL[agent],
        "models": models,
        "source": source,
        "connected": connected,
        "connect_hint": connect_hint,
    }
    _CACHE[agent] = (time.time(), result)
    return result
