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
import logging
import os
import tempfile
import time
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
            if not isinstance(loaded, dict):
                raise ValueError("ports_state is not a JSON object")
            state = loaded
        except Exception:
            # Never silently wipe: the file carries per-harness records.
            # Preserve the corrupt bytes beside it for recovery, log
            # loudly, and only then start from a fresh state.
            quarantine = path.with_name(
                f"{path.name}.corrupt-{int(time.time())}-{os.getpid()}")
            try:
                os.replace(path, quarantine)
            except OSError:
                logging.getLogger(__name__).warning(
                    "ports_state %s is corrupt and could not be quarantined; "
                    "leaving it untouched", path, exc_info=True)
                raise
            logging.getLogger(__name__).warning(
                "ports_state %s was corrupt; preserved as %s and rebuilt",
                path, quarantine)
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
    # Unique tmp per writer: a fixed "<name>.tmp" let concurrent syncs
    # interleave writes and replace each other's half-written file.
    fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                               prefix=f".{path.name}.", suffix=".tmp")
    try:
        # Preserve the existing file's mode (mkstemp is 0600; the state
        # file was historically umask-default and other same-user tools
        # read it).
        try:
            os.fchmod(fd, path.stat().st_mode & 0o777)
        except OSError:
            os.fchmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
