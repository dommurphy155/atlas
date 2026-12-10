"""Mirror .env port selections into data/ports_state.json.

.env is the single source of truth for ports (``atlas ports``,
``setup.core.persist_port``, the dashboard config editor all write it);
this module keeps the state file — read by ``atlas ports``, the harness
registry and diagnostics — a faithful copy instead of a competing one.
Writes are atomic (tmp + replace) and preserve unrelated keys, including
per-harness configuration records.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .config import REPO_ROOT

PROXY_DEFAULT = 8788
DASHBOARD_DEFAULT = 8080

STATE_FILE = Path(os.environ.get("ATLAS_DATA_DIR") or REPO_ROOT / "data") / "ports_state.json"


def state_file() -> Path:
    override = os.environ.get("ATLAS_DATA_DIR")
    return Path(override) / "ports_state.json" if override else STATE_FILE


def sync_ports_state(proxy: int | None = None,
                     dashboard: int | None = None) -> Path:
    """Write *proxy*/*dashboard* active ports into ports_state.json."""
    path = state_file()
    state: dict = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
    state.setdefault("proxy", {})
    state.setdefault("dashboard", {})
    if not isinstance(state["proxy"], dict):
        state["proxy"] = {}
    if not isinstance(state["dashboard"], dict):
        state["dashboard"] = {}
    state["proxy"].setdefault("default_port", PROXY_DEFAULT)
    state["dashboard"].setdefault("default_port", DASHBOARD_DEFAULT)
    if proxy is not None:
        state["proxy"]["active_port"] = int(proxy)
    if dashboard is not None:
        state["dashboard"]["active_port"] = int(dashboard)
    state.setdefault("harnesses", {})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path
