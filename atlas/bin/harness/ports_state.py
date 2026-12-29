"""Ports state persistence for harness configuration.

Extracted from harness/core.py so the setup orchestrator stays focused
on backup/apply/rollback. The state file honours ATLAS_DATA_DIR
(canonical user-data dir for npm installs) and falls back to <repo>/data
for GitHub installs.
"""
from __future__ import annotations

import json as _json
import os
from pathlib import Path
from typing import Any


def _harness_repo_root() -> Path:
    here = Path(__file__).resolve().parent  # atlas/bin/harness
    candidate = here.parent.parent.parent
    if (candidate / "proxy" / "main.py").is_file():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "proxy" / "main.py").is_file():
        return cwd
    raise RuntimeError("Could not locate proxy repo root")


def _data_dir() -> Path:
    override = os.environ.get("ATLAS_DATA_DIR")
    if override:
        return Path(override)
    return _harness_repo_root() / "data"


def _ports_state_file() -> Path:
    """Resolve the ports state file path (ATLAS_DATA_DIR-aware)."""
    return _data_dir() / "ports_state.json"


def _resolve_ports_state_file() -> Path:
    """Honour a monkeypatched ``core._ports_state_file`` (test seam)."""
    try:
        import sys as _sys
        core_mod = _sys.modules.get("harness.core")
        if core_mod is not None:
            override = core_mod.__dict__.get("_ports_state_file")
            # Only honour it when it is not our own re-export.
            if override is not None and override is not _ports_state_file:
                return Path(override())
    except Exception:
        pass
    return _ports_state_file()


def _load_ports_state() -> dict:
    """Load ports state, returning defaults if the file is missing or invalid."""
    state: dict[str, Any] = {
        "proxy": {"active_port": 8788, "default_port": 8788},
        "dashboard": {"active_port": 8080, "default_port": 8080},
        "harnesses": {
            "codex": {"configured": False, "active_proxy_port": None},
            "claude": {"configured": False, "active_proxy_port": None},
            "hermes": {"configured": False, "active_proxy_port": None},
            "pi": {"configured": False, "active_proxy_port": None},
            "opencode": {"configured": False, "active_proxy_port": None},
        },
    }
    p = _resolve_ports_state_file()
    if not p.is_file():
        return state
    try:
        data = _json.loads(p.read_text(encoding="utf-8"))
        for section in ("proxy", "dashboard"):
            if section in data:
                state[section].update(data[section])
        if "harnesses" in data:
            for h in state["harnesses"]:
                if h in data["harnesses"]:
                    state["harnesses"][h].update(data["harnesses"][h])
    except (OSError, ValueError):
        pass
    return state


def _save_ports_state(state: dict) -> None:
    """Atomically write ports state to disk."""
    p = _resolve_ports_state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(_json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def record_harness_configured(harness: str, port: int) -> None:
    """Mark *harness* as configured by Atlas with the given proxy port."""
    harness = harness.lower().strip()
    if harness not in ("codex", "claude", "hermes", "opencode", "pi"):
        return
    state = _load_ports_state()
    state["harnesses"][harness]["configured"] = True
    state["harnesses"][harness]["active_proxy_port"] = port
    state["proxy"]["active_port"] = port
    _save_ports_state(state)


def get_configured_harnesses() -> list[str]:
    """Return harness ids that Atlas has previously configured."""
    state = _load_ports_state()
    return [h for h, v in state["harnesses"].items() if v.get("configured")]


def get_harness_active_port(harness: str) -> int | None:
    """Return the proxy port Atlas last configured *harness* with, or None."""
    state = _load_ports_state()
    return state["harnesses"].get(harness, {}).get("active_proxy_port")


def get_ports_state() -> dict:
    """Return the full ports state dict."""
    return _load_ports_state()
