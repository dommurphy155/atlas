"""Runtime service — wraps the EXISTING atlas/bin/runtime.py strategy layer.

Allow-listed lifecycle actions only. No arbitrary shell.
"""
from __future__ import annotations

import sys
from pathlib import Path

from ..config import REPO_ROOT

SERVICE_NAME = "atlas-proxy.service"


def _venv_py() -> Path:
    py = REPO_ROOT / ".venv" / "bin" / "python"
    return py if py.exists() else Path(sys.executable)


def _runtime_module():
    """Load atlas/bin/runtime.py by file location (no sys.path mutation
    in this long-lived process — runtime.load_runtime caches the module)."""
    import importlib.util
    cached = sys.modules.get("_atlas_runtime")
    if cached is not None:
        return cached
    path = REPO_ROOT / "atlas" / "bin" / "runtime.py"
    spec = importlib.util.spec_from_file_location("_atlas_runtime", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load runtime from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_runtime"] = module
    spec.loader.exec_module(module)
    return module


def _runtime():
    return _runtime_module().get_runtime(REPO_ROOT, _venv_py(), SERVICE_NAME)


def status() -> dict:
    try:
        rt = _runtime()
        running, msg = rt.status()
        return {
            "running": running,
            "message": msg,
            "mode": rt.info.label,
            "session": rt.info.session,
        }
    except Exception as e:  # noqa: BLE001
        return {"running": False, "message": f"runtime error: {e}", "mode": "unknown", "session": ""}


ALLOWED_ACTIONS = {"start", "stop", "restart"}


def action(name: str) -> dict:
    if name not in ALLOWED_ACTIONS:
        return {"ok": False, "message": f"action not allowed: {name}"}
    try:
        rt = _runtime()
        if name == "start":
            ok, msg = rt.start()
        elif name == "stop":
            ok, msg = rt.stop()
        else:
            ok1, m1 = rt.stop()
            import time
            time.sleep(1)
            ok2, m2 = rt.start()
            ok, msg = ok1 and ok2, f"{m1}; {m2}"
        return {"ok": ok, "message": msg}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "message": f"runtime error: {e}"}
