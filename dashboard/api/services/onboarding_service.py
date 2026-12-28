"""Onboarding state — dashboard-owned, persisted in the dashboard DB.

One row (``onboarding_state`` id=1, same additive-table pattern as
``chat_setting``): whether onboarding is complete plus the agents and
providers the user selected. Selections are *recorded*, never faked into
a connection:

  * Providers: recording a selection does not switch the active provider
    (that stays ``POST /api/config/provider``) and stores no key — keys
    only ever enter through the existing key flow (``/api/keys/import``).
    ``key_present`` reports presence in the provider's existing key file
    (counted, never read out), so the UI can say "selected, no key yet"
    instead of implying a live connection.
  * Agents: Claude Code / Codex / Hermes have harness adapters, so they
    can be configured through the existing ``atlas setup <harness>`` path
    (``harness_service.apply``) when the caller explicitly asks.
    OpenCode has no adapter in this codebase — its selection is recorded
    only and reported as such, never as configured.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import config as dash_config
from .. import db
from ..ports_state import DASHBOARD_DEFAULT, PROXY_DEFAULT
from . import config_service, harness_service

# Agent ids the onboarding UI offers. Harness-configurability is NOT
# hardcoded here — it is whatever harness_service discovers at runtime.
AGENTS: tuple[tuple[str, str], ...] = (
    ("claude", "Claude Code"),
    ("codex", "Codex"),
    ("hermes", "Hermes"),
    ("opencode", "OpenCode"),
)
AGENT_IDS = [a for a, _ in AGENTS]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS onboarding_state (
    id                  INTEGER PRIMARY KEY CHECK (id = 1),
    onboarding_complete INTEGER NOT NULL DEFAULT 0,
    selected_agents     TEXT NOT NULL DEFAULT '[]',
    selected_providers  TEXT NOT NULL DEFAULT '[]',
    updated_at          INTEGER NOT NULL DEFAULT 0
);
"""


def _ensure_table(conn) -> None:
    # db.init_db() creates this too; ensuring here keeps the service
    # correct on a DB initialised before this table existed.
    conn.executescript(_SCHEMA)


def _loads_list(raw: Any) -> list[str]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data if isinstance(x, str)]


def read_state() -> dict[str, Any]:
    """Persisted onboarding state; defaults (incomplete, empty) pre-save."""
    with db.connect() as conn:
        _ensure_table(conn)
        row = conn.execute(
            "SELECT onboarding_complete, selected_agents, selected_providers,"
            " updated_at FROM onboarding_state WHERE id = 1").fetchone()
    if row is None:
        return {"onboarding_complete": False, "selected_agents": [],
                "selected_providers": [], "updated_at": None}
    return {
        "onboarding_complete": bool(row["onboarding_complete"]),
        "selected_agents": _loads_list(row["selected_agents"]),
        "selected_providers": _loads_list(row["selected_providers"]),
        "updated_at": row["updated_at"] or None,
    }


def write_state(*, onboarding_complete: bool, selected_agents: list[str],
                selected_providers: list[str]) -> dict[str, Any]:
    now = int(time.time())
    with db.write_lock() as conn:
        _ensure_table(conn)
        conn.execute(
            "INSERT INTO onboarding_state (id, onboarding_complete,"
            " selected_agents, selected_providers, updated_at)"
            " VALUES (1, ?, ?, ?, ?)"
            " ON CONFLICT(id) DO UPDATE SET"
            " onboarding_complete = excluded.onboarding_complete,"
            " selected_agents = excluded.selected_agents,"
            " selected_providers = excluded.selected_providers,"
            " updated_at = excluded.updated_at",
            (1 if onboarding_complete else 0,
             json.dumps(selected_agents), json.dumps(selected_providers), now))
    return read_state()


# ---------------------------------------------------------------------------
# Catalogues (live registries, not copies)
# ---------------------------------------------------------------------------
def known_providers() -> list[str]:
    return config_service.providers()


def _provider_labels() -> dict[str, str]:
    try:
        from . import model_service
        return {p["key"]: p["label"] for p in model_service.providers()}
    except Exception:  # noqa: BLE001 — labels are cosmetic
        return {}


def _key_present(provider: str, cfg) -> bool | None:
    """True/False when the provider uses a key file, None when keyless.

    Presence only: lines are counted, values never leave this function.
    """
    if not cfg.provider_requires_key(provider):
        if provider == "local":
            try:
                return bool(config_service.local_settings().get("has_api_key"))
            except Exception:  # noqa: BLE001
                return None
        return None
    try:
        path = Path(cfg.get_provider_config(provider).key_file)
        with path.open(encoding="utf-8", errors="replace") as fh:
            return any(line.strip() and not line.strip().startswith("#")
                       for line in fh)
    except OSError:
        return False


def _agents_view(selected: list[str]) -> list[dict[str, Any]]:
    harnesses = set(harness_service.list_harnesses())
    out = []
    for agent_id, label in AGENTS:
        configurable = agent_id in harnesses
        entry: dict[str, Any] = {
            "id": agent_id,
            "label": label,
            "selected": agent_id in selected,
            "harness_configurable": configurable,
            # Measured through the adapter when there is one; None means
            # "no mechanism exists", never a guessed False/True.
            "installed": None,
            "configured": None,
            "active": None,
        }
        if configurable:
            status = harness_service.status(agent_id)
            entry["installed"] = bool(status.get("installed"))
            entry["configured"] = bool(status.get("configured"))
            entry["active"] = bool(status.get("active"))
        out.append(entry)
    return out


def _providers_view(selected: list[str]) -> list[dict[str, Any]]:
    cfg = config_service._proxy_config()
    labels = _provider_labels()
    active = config_service.read_runtime_provider().get("provider")
    out = []
    for name in known_providers():
        pcfg = cfg.get_provider_config(name)
        out.append({
            "id": name,
            "label": labels.get(name, name),
            "tier": pcfg.tier,
            "category": pcfg.category,
            "selected": name in selected,
            "active": name == active,
            "requires_key": bool(cfg.provider_requires_key(name)),
            "key_present": _key_present(name, cfg),
        })
    return out


def _configured_proxy_port() -> int:
    port = urlparse(dash_config.PROXY_BASE).port
    return port if port else PROXY_DEFAULT


def view(state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Full GET payload: persisted state + defaults + live catalogues."""
    state = state if state is not None else read_state()
    return {
        **state,
        # Aliases the web gate reads: `completed` flag and the selected
        # ids under agents/providers (catalogues are available_* below,
        # so a selected list can never be mistaken for the full list).
        "completed": state["onboarding_complete"],
        "agents": state["selected_agents"],
        "providers": state["selected_providers"],
        "defaults": {
            "proxy_host": "127.0.0.1",
            "proxy_port": PROXY_DEFAULT,
            "dashboard_host": dash_config.APP_HOST,
            "dashboard_port": DASHBOARD_DEFAULT,
        },
        # What is actually configured right now (may differ from defaults
        # after `atlas ports`); the UI must not print 8788/8080 as fact
        # when the user moved them.
        "ports": {
            "proxy": _configured_proxy_port(),
            "dashboard": dash_config.APP_PORT,
        },
        "available_agents": _agents_view(state["selected_agents"]),
        "available_providers": _providers_view(state["selected_providers"]),
        "agent_config": agent_config_state(),
    }


# ---------------------------------------------------------------------------
# Agent configuration via the existing harness mechanism (opt-in)
# ---------------------------------------------------------------------------
_CONFIG_LOCK = threading.Lock()
_CONFIG_STATE: dict[str, Any] = {
    "running": False, "agents": [], "results": {},
    "started": 0.0, "finished": 0.0,
}
_config_thread: threading.Thread | None = None


def agent_config_state() -> dict[str, Any]:
    with _CONFIG_LOCK:
        return {**_CONFIG_STATE, "results": dict(_CONFIG_STATE["results"])}


def configure_busy() -> bool:
    with _CONFIG_LOCK:
        return bool(_CONFIG_STATE["running"])


def start_configure_agents(agents: list[str],
                           install_missing: bool = False) -> bool:
    """Configure selected agents sequentially in a worker thread.

    Returns False (starting nothing) when a run is already in flight —
    harness applies rewrite shared config, so they never overlap.
    Agents without an adapter are reported skipped, not configured.
    """
    global _config_thread
    with _CONFIG_LOCK:
        if _CONFIG_STATE["running"]:
            return False
        _CONFIG_STATE.update({
            "running": True, "agents": list(agents), "results": {},
            "started": time.time(), "finished": 0.0,
        })

    def _worker() -> None:
        harnesses = set(harness_service.list_harnesses())
        for agent in agents:
            if agent not in harnesses:
                result: dict[str, Any] = {
                    "ok": False, "skipped": True,
                    "error": "no harness adapter; selection recorded only",
                }
            else:
                res = harness_service.apply(
                    agent, install_missing=install_missing)
                result = {
                    "ok": bool(res.get("ok")),
                    "skipped": False,
                    # Transcript tail only — enough to show what ran,
                    # bounded so state polling stays small.
                    "log": str(res.get("log", ""))[-2000:],
                }
                if res.get("error"):
                    result["error"] = str(res["error"])
            with _CONFIG_LOCK:
                _CONFIG_STATE["results"][agent] = result
        with _CONFIG_LOCK:
            _CONFIG_STATE.update({"running": False, "finished": time.time()})

    _config_thread = threading.Thread(
        target=_worker, name="atlas-onboarding-configure", daemon=True)
    _config_thread.start()
    return True
