"""Chat agent discovery + slash-command routes."""
from __future__ import annotations

import os
import threading
import time

from fastapi import APIRouter, Request

from ...http_cache import cached_json

from ...deps import (
    rate_limit,
    rate_limit_memory,
    require_session,
)
from ...services import harness_service, proxy_client, runtime_service
from ...services.chat import providers
from ...services.chat.agents import RUNNABLE_AGENTS  # noqa: F401  (re-export, canonical registry)

REVALIDATE_SECONDS = 30


router = APIRouter(prefix="/api/chat", tags=["chat-discovery"])

# /agents payload cache (lane B): the handler probes the proxy over
# HTTP (measured 3-199ms) and runtime status (9-91ms) on every call,
# and Chat mount waited on it before it could even pick an agent.
# Agent installed/configured truth changes on human timescales; a
# few seconds of cache + ETag turns remounts/polls into 304s.
_AGENTS_TTL = 3.0
_agents_cache: tuple[float, dict] | None = None
_agents_lock = threading.Lock()


def _agents_cache_clear() -> None:
    global _agents_cache
    with _agents_lock:
        _agents_cache = None


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------
@router.get("/agents")
def agents(request: Request):
    require_session(request)
    rate_limit_memory(request, 240, window=60)  # 15s poll x 4 panes + switches
    global _agents_cache
    now = time.monotonic()
    with _agents_lock:
        cached = _agents_cache
    if cached is not None and now - cached[0] < _AGENTS_TTL:
        payload = cached[1]
    else:
        payload = _agents_payload()
        with _agents_lock:
            _agents_cache = (time.monotonic(), payload)
    if request is None:  # direct unit-test callers get the dict
        return payload
    return cached_json(request, payload, max_age=3, swr=30)


def _agents_payload() -> dict:
    # Fast path: do NOT call harness_service.overview() — that runs each
    # adapter's detect(), which shells out to `<agent> --version` and can block
    # the request for tens of seconds (Hermes loads plugins first). The picker
    # only needs name/display/installed/configured, so use the harness
    # registry + a cheap presence check and skip the slow version probe.
    import shutil
    from pathlib import Path
    items = []
    try:
        for name in harness_service.list_harnesses():
            adapter = harness_service._adapter(name)
            display = getattr(adapter, "display", name)
            installed = False
            for exe in getattr(adapter, "executables", lambda name=name: [name])():
                if shutil.which(exe) or (Path.home() / ".local" / "bin" / exe).exists():
                    installed = True
                    break
            configured = False
            try:
                configured = bool(adapter.config_state().get("points_at_proxy"))
            except Exception:  # noqa: BLE001
                configured = False
            item = {"name": name, "display": display,
                    "installed": installed, "configured": configured}
            if (name or "").lower() == "codex":
                # Truthful preflight (complaint B): how will this launch
                # authenticate? Values are categorical, never secret material.
                try:
                    item["auth_source"] = providers.codex_auth_source()
                    item["binary"] = providers.which("codex") or ""
                except Exception:  # noqa: BLE001
                    item["auth_source"] = "unknown"
            items.append(item)
    except Exception:  # noqa: BLE001
        items = []
    # Atlas Operator: in-process agent, always installed (it IS the
    # dashboard), configured when a brain is available (keyless lane,
    # any enabled key, or a configured local model) and the kill
    # switch is off. Not a harness: no fake adapter, no setup entry.
    try:
        from ...services.atlas import brain as _atlas_brain
        atlas_configured = _atlas_brain.configured()
    except Exception:  # noqa: BLE001
        atlas_configured = False
    items = [{"name": "atlas", "display": "Atlas", "installed": True,
              "configured": atlas_configured, "operator": True}] + [
        i for i in items if i.get("name") != "atlas"]
    # Proxy truth rides along: Chat shows a stopped-proxy banner with
    # Start/Restart and greys the agent dots instead of green dots
    # over a dead proxy (swarm3). The two probes are independent and
    # each can take 10-400ms under load, so they run in parallel —
    # serially they were the cold /agents latency (lane B).
    from concurrent.futures import ThreadPoolExecutor

    def _probe_up() -> bool:
        try:
            return bool(proxy_client.reachable(timeout=1.0))
        except Exception:  # noqa: BLE001
            return False

    def _probe_running() -> bool | None:
        try:
            return bool(runtime_service.status().get("running"))
        except Exception:  # noqa: BLE001
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        up_fut = pool.submit(_probe_up)
        run_fut = pool.submit(_probe_running)
        proxy_up = up_fut.result()
        running = run_fut.result()
    proxy_running = proxy_up if running is None else running
    return {"agents": items,
            "proxy": {"reachable": proxy_up, "running": proxy_running}}


# ---------------------------------------------------------------------------
# Slash commands — what "/" can offer in the composer
# ---------------------------------------------------------------------------
def _skill_names() -> list:
    """Skill directory names, one level deep, sorted. Read straight off disk:
    a skill is a directory with a SKILL.md, nothing more."""
    out = []
    for root in (os.path.expanduser("~/.hermes/skills"),):
        for dirpath, dirnames, filenames in os.walk(root):
            if "SKILL.md" in filenames:
                out.append(os.path.basename(dirpath))
            # Only descend a couple of levels; skills are shallow by convention.
            if dirpath.count(os.sep) - root.count(os.sep) >= 2:
                dirnames[:] = []
    return sorted(set(out))


def _plugin_names() -> list:
    root = os.path.expanduser("~/.hermes/plugins")
    try:
        return sorted(d for d in os.listdir(root)
                      if os.path.isdir(os.path.join(root, d)))
    except OSError:
        return []


@router.get("/commands")
def commands(request: Request) -> dict:
    """Everything the composer's "/" menu can insert.

    Agents come from the harness registry (only installed ones are offered —
    a command that cannot run is worse than no command). Skills and plugins are
    read from the profile directory, so a newly dropped-in skill appears on the
    next keystroke without a restart.
    """
    require_session(request)
    # Only installed agents are offered: a command that cannot run is worse
    # than no command at all. Same cheap presence check the /agents picker uses
    # — no `--version` probing, which can block for tens of seconds.
    import shutil
    from pathlib import Path

    agents = [{"name": "atlas", "display": "Atlas"}]
    try:
        for name in harness_service.list_harnesses():
            adapter = harness_service._adapter(name)
            installed = False
            for exe in getattr(adapter, "executables", lambda name=name: [name])():
                if shutil.which(exe) or (Path.home() / ".local" / "bin" / exe).exists():
                    installed = True
                    break
            if installed:
                agents.append({"name": name,
                               "display": getattr(adapter, "display", name)})
    except Exception:  # noqa: BLE001
        agents = []
    return {
        "agents": agents,
        "skills": _skill_names(),
        "plugins": _plugin_names(),
    }


