"""Harness service — the dashboard's view of ``atlas setup <harness>``.

Reuses the CLI's own adapter layer (``atlas/bin/harness``) verbatim: the same
``detect`` / ``install`` / ``inspect_and_plan`` / ``verify`` the CLI runs, the
same orchestrator guarantees (backup, atomic write, rollback). Nothing here
re-implements a config edit, and no adapter is special-cased — the harness
list is discovered from ``core.available_harnesses()``.

Two rules the UI depends on:

  * ``status()`` is read-only. It never installs, never writes. Every field is
    measured through the adapter, so a status badge cannot drift from reality.
  * ``apply()`` is the CLI's dispatch with ``auto=True`` — the exact path the
    installer's "All" option takes. It runs in a worker thread because an
    install can take minutes, and its console output is captured rather than
    printed so the caller gets the transcript back as data.
"""
from __future__ import annotations

import io
import sys
import threading
from contextlib import redirect_stdout, redirect_stderr
from typing import Any, Dict, List, Optional

from ..config import ATLAS_ROOT


# ---------------------------------------------------------------------------
# Adapter access
# ---------------------------------------------------------------------------
def _harness_dir() -> str:
    return str(ATLAS_ROOT / "atlas" / "bin")


def _core():
    """Import the CLI's harness core (the registry + orchestrator)."""
    d = _harness_dir()
    if d not in sys.path:
        sys.path.insert(0, d)
    from harness import core  # noqa: WPS433
    return core


def list_harnesses() -> List[str]:
    """Every harness the codebase supports, discovered — not hardcoded here."""
    try:
        return _core().available_harnesses()
    except Exception:  # noqa: BLE001 — a broken CLI must not 500 the page
        return []


def _adapter(harness: str):
    return _core()._load_adapter(harness)


# ---------------------------------------------------------------------------
# Status — read-only
# ---------------------------------------------------------------------------
def status(harness: str, deep: bool = False) -> Dict[str, Any]:
    """One harness's real state. Never raises, never writes."""
    try:
        return _adapter(harness).status(deep=deep)
    except Exception as exc:  # noqa: BLE001
        return {
            "name": harness, "display": harness, "installed": False,
            "configured": False, "active": False, "detected": "",
            "config_path": "", "detail": "", "error": str(exc),
            "verify_cmd": "",
        }


def overview(deep: bool = False) -> Dict[str, Any]:
    """Every harness, plus the proxy reachability the adapters will report on.

    ``deep`` runs each adapter's verify() — that shells out to the harness and
    costs seconds, so the UI asks for it only on an explicit refresh.
    """
    from . import proxy_client

    items = [status(h, deep=deep) for h in list_harnesses()]
    health = proxy_client.health()
    return {
        "harnesses": items,
        "proxy": {
            "reachable": health is not None,
            "status": (health or {}).get("status", "unreachable"),
            "listen": (health or {}).get("listen", ""),
        },
        "deep": deep,
        "summary": {
            "total": len(items),
            "installed": sum(1 for i in items if i["installed"]),
            "configured": sum(1 for i in items if i["configured"]),
            "active": sum(1 for i in items if i["active"]),
        },
    }


def plan(harness: str) -> Dict[str, Any]:
    """What ``atlas setup <harness>`` would change, without changing it."""
    try:
        adapter = _adapter(harness)
        installed, msg = adapter.detect()
        if not installed:
            return {"ok": False, "installed": False, "detected": msg,
                    "changes": [], "summary": ["not detected"]}
        res = adapter.inspect_and_plan()
        return {
            "ok": True,
            "installed": True,
            "detected": msg,
            "changes": [
                {"path": str(c.path),
                 "action": "create" if c.original_content is None else "edit"}
                for c in res.changes
            ],
            "summary": res.summary,
            "verify_hint": res.verify_hint,
            "already": not res.changes,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "installed": False, "detected": "",
                "changes": [], "summary": [], "error": str(exc)}


# ---------------------------------------------------------------------------
# Actions — these write, and go through the CLI orchestrator
# ---------------------------------------------------------------------------
_INSTALL_LOCK = threading.Lock()
_INSTALL_STATE: Dict[str, Any] = {"running": False, "harness": "", "log": "",
                                  "ok": None, "started": 0.0, "finished": 0.0}


def install_state() -> Dict[str, Any]:
    """Progress of the single in-flight install, if any.

    One at a time: an install rewrites shared config and the orchestrator's
    rollback journal is process-global, so concurrent runs would corrupt it.
    """
    return dict(_INSTALL_STATE)


def apply(harness: str, install_missing: bool = True) -> Dict[str, Any]:
    """Run the real ``atlas setup <harness>`` path (auto, no prompts).

    Returns the captured console transcript plus the exit code. Blocking —
    callers that must not block should use ``start_install`` and poll
    ``install_state``.
    """
    if harness not in list_harnesses():
        return {"ok": False, "error": f"unknown harness '{harness}'", "log": ""}

    buf = io.StringIO()
    rc = 1
    try:
        core = _core()
        adapter = _adapter(harness)
        # The dashboard has already shown the plan and the user confirmed;
        # dispatch(auto=True) is the non-interactive path the wizard uses.
        with redirect_stdout(buf), redirect_stderr(buf):
            if not adapter.detect()[0] and not install_missing:
                rc, _ = 0, "not installed; install skipped"
                buf.write("not installed; install skipped\n")
            else:
                rc = core.dispatch([harness], auto=True)
    except Exception as exc:  # noqa: BLE001
        buf.write(f"\n✘ {exc}\n")
        rc = 1
    return {"ok": rc == 0, "code": rc, "log": buf.getvalue().strip(),
            "harness": harness}


def start_install(harness: str, install_missing: bool = True) -> Dict[str, Any]:
    """Kick off an install in a worker thread. Returns immediately.

    ``install_missing=False`` configures an already-installed harness only
    (the UI's "configure without installing" path); the flag was previously
    accepted by the route and silently dropped here.
    """
    if harness not in list_harnesses():
        return {"ok": False, "error": f"unknown harness '{harness}'"}
    with _INSTALL_LOCK:
        if _INSTALL_STATE["running"]:
            return {"ok": False,
                    "error": f"{_INSTALL_STATE['harness']} is already running",
                    "state": install_state()}
        import time
        _INSTALL_STATE.update({
            "running": True, "harness": harness, "log": "",
            "ok": None, "started": time.time(), "finished": 0.0,
        })

    def _worker() -> None:
        import time
        res = apply(harness, install_missing=install_missing)
        _INSTALL_STATE.update({
            "running": False, "ok": res.get("ok"),
            "log": res.get("log", ""), "finished": time.time(),
        })

    threading.Thread(target=_worker, name=f"atlas-install-{harness}",
                     daemon=True).start()
    return {"ok": True, "started": True, "harness": harness,
            "state": install_state()}


def verify(harness: str) -> Dict[str, Any]:
    """Run the adapter's own post-config check. Read-only."""
    try:
        ok, msg = _adapter(harness).verify()
        return {"ok": bool(ok), "message": msg, "harness": harness}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"verification error: {exc}",
                "harness": harness}