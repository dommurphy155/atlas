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
    install can take minutes, and it runs in a subprocess so its console
    output is captured without hijacking this process's stdout, and the
    caller gets the transcript back as data.
"""
from __future__ import annotations

import copy
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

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


def list_harnesses() -> list[str]:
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
def status(harness: str, deep: bool = False) -> dict[str, Any]:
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


# Shallow detection cache (lane I): status() shells out to each
# agent's --version (Hermes is seconds on a cold start), and the page
# paid that serially on every visit past the adapter's 30s detect
# cache — the long "detecting…" skeleton. Detection results change
# when an install/configure runs, not at poll frequency, so: fresh
# for 30s, then served stale (marked) while one background refresh
# runs, for up to 10 minutes. Deep verify always runs live and
# refreshes the cache. Install/verify invalidate. The proxy block is
# composed fresh on every serve so reachability is never stale.
_OVERVIEW_FRESH_SECONDS = 30.0
_OVERVIEW_STALE_SECONDS = 600.0
_overview_lock = threading.Lock()
_overview_cache: dict[str, Any] | None = None
_overview_refreshing = False


def _detect_all(deep: bool) -> list[dict[str, Any]]:
    names = list_harnesses()
    if len(names) <= 1:
        return [status(h, deep=deep) for h in names]
    # Parallel: serial detection cost the SUM of five --version
    # probes; the page should wait for the slowest, not all of them.
    with ThreadPoolExecutor(max_workers=len(names),
                            thread_name_prefix="harness-detect") as ex:
        return list(ex.map(lambda h: status(h, deep=deep), names))


def _store_overview(items: list[dict[str, Any]]) -> dict[str, Any]:
    global _overview_cache
    entry = {
        "at": time.monotonic(),
        "checked_at": int(time.time()),
        "harnesses": items,
        "summary": {
            "total": len(items),
            "installed": sum(1 for i in items if i["installed"]),
            "configured": sum(1 for i in items if i["configured"]),
            "active": sum(1 for i in items if i["active"]),
        },
    }
    with _overview_lock:
        _overview_cache = entry
    return entry


def _refresh_overview_bg() -> None:
    global _overview_refreshing
    try:
        _store_overview(_detect_all(deep=False))
    except Exception:  # noqa: BLE001 — stale copy keeps serving
        pass
    finally:
        with _overview_lock:
            _overview_refreshing = False


def invalidate_overview() -> None:
    """Drop the detection cache (install/verify changed reality)."""
    global _overview_cache
    with _overview_lock:
        _overview_cache = None


def overview(deep: bool = False) -> dict[str, Any]:
    """Every harness, plus the proxy reachability the adapters will report on.

    ``deep`` runs each adapter's verify() — that shells out to the harness and
    costs seconds, so the UI asks for it only on an explicit refresh.
    Shallow results are cache-served stale-while-revalidate (above).
    """
    from . import proxy_client, runtime_service

    global _overview_refreshing
    stale = False
    if deep:
        entry = _store_overview(_detect_all(deep=True))
    else:
        with _overview_lock:
            entry = _overview_cache
            age = time.monotonic() - entry["at"] if entry else None
            if entry is not None and age is not None \
                    and _OVERVIEW_FRESH_SECONDS <= age < _OVERVIEW_STALE_SECONDS \
                    and not _overview_refreshing:
                _overview_refreshing = True
                threading.Thread(target=_refresh_overview_bg,
                                 name="harness-detect-refresh",
                                 daemon=True).start()
        if entry is None or age is None or age >= _OVERVIEW_STALE_SECONDS:
            entry = _store_overview(_detect_all(deep=False))
            stale = False
        else:
            stale = age >= _OVERVIEW_FRESH_SECONDS
    live = proxy_client.live_summary()
    return {
        "harnesses": copy.deepcopy(entry["harnesses"]),
        "proxy": {
            "reachable": bool(live.get("reachable")),
            "stale": bool(live.get("stale")),
            # Lets Integrations offer Start vs Restart where the
            # "proxy unreachable" complaint actually is.
            "running": bool(runtime_service.status().get("running")),
            "status": (live.get("proxy") or {}).get("status", "unreachable"),
            "listen": (live.get("proxy") or {}).get("listen", ""),
        },
        "deep": deep,
        "stale": stale,
        "checked_at": entry["checked_at"],
        "summary": dict(entry["summary"]),
    }

def plan(harness: str) -> dict[str, Any]:
    """What ``atlas setup <harness>`` would change, without changing it."""
    try:
        adapter = _adapter(harness)
        installed, msg = adapter.detect()
        # Config-only (onboarding wrote it, binary missing) is not installed.
        if installed and not adapter.binary_path():
            installed, msg = False, f"config present but no {adapter.display} binary found — setup will install it"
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
_INSTALL_TIMEOUT_SECONDS = 1800  # installs can take minutes, not forever
_INSTALL_LOCK = threading.Lock()
_INSTALL_STATE: dict[str, Any] = {"running": False, "harness": "", "log": "",
                                  "ok": None, "started": 0.0, "finished": 0.0}


def install_state() -> dict[str, Any]:
    """Progress of the single in-flight install, if any.

    One at a time: an install rewrites shared config and the orchestrator's
    rollback journal is process-global, so concurrent runs would corrupt it.
    """
    return dict(_INSTALL_STATE)


def apply(harness: str, install_missing: bool = True) -> dict[str, Any]:
    """Run the real ``atlas setup <harness>`` path (auto, no prompts).

    Returns the captured console transcript plus the exit code. Blocking —
    callers that must not block should use ``start_install`` and poll
    ``install_state``.
    """
    if harness not in list_harnesses():
        return {"ok": False, "error": f"unknown harness '{harness}'", "log": ""}

    # Run dispatch in a SUBPROCESS, never under redirect_stdout/stderr:
    # those swap the process-global sys.stdout, so every other thread's
    # output (request logs, chat, sampler) was hijacked into the install
    # transcript for the whole install — and the transcript collected
    # theirs. A child process also gets dispatch's signal handlers on a
    # real main thread. The dashboard has already shown the plan and the
    # user confirmed; dispatch(auto=True) is the non-interactive path.
    try:
        adapter = _adapter(harness)
        if not adapter.binary_path() and not install_missing:
            return {"ok": True, "code": 0,
                    "log": "not installed; install skipped",
                    "harness": harness}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": 1, "log": f"✘ {exc}",
                "harness": harness}
    script = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from harness import core;"
        "raise SystemExit(core.dispatch([sys.argv[2]], auto=True))"
    )
    env = {**os.environ, "NO_COLOR": "1", "PYTHONUNBUFFERED": "1"}
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script, _harness_dir(), harness],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace",
            timeout=_INSTALL_TIMEOUT_SECONDS, env=env,
            cwd=str(ATLAS_ROOT),
        )
        rc, log = proc.returncode, proc.stdout or ""
    except subprocess.TimeoutExpired as exc:
        rc = 124
        log = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        log += f"\n✘ install timed out after {_INSTALL_TIMEOUT_SECONDS}s\n"
    except Exception as exc:  # noqa: BLE001
        rc, log = 1, f"✘ {exc}\n"
    return {"ok": rc == 0, "code": rc, "log": log.strip(),
            "harness": harness}


def start_install(harness: str, install_missing: bool = True) -> dict[str, Any]:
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
        invalidate_overview()
        _INSTALL_STATE.update({
            "running": False, "ok": res.get("ok"),
            "log": res.get("log", ""), "finished": time.time(),
        })

    threading.Thread(target=_worker, name=f"atlas-install-{harness}",
                     daemon=True).start()
    return {"ok": True, "started": True, "harness": harness,
            "state": install_state()}


def verify(harness: str) -> dict[str, Any]:
    """Run the adapter's own post-config check. Read-only."""
    invalidate_overview()
    try:
        ok, msg = _adapter(harness).verify()
        return {"ok": bool(ok), "message": msg, "harness": harness}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"verification error: {exc}",
                "harness": harness}