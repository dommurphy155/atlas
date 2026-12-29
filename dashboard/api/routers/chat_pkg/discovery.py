"""Chat agent discovery + slash-command routes."""
from __future__ import annotations

import os

from fastapi import APIRouter, Request

from ...deps import (
    rate_limit,
    require_session,
)
from ...services import harness_service, proxy_client, runtime_service
from ...services.chat import providers

REVALIDATE_SECONDS = 30
RUNNABLE_AGENTS = ("claude", "codex", "hermes", "opencode", "pi")


router = APIRouter(prefix="/api/chat", tags=["chat-discovery"])


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------
@router.get("/agents")
def agents(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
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
    # Proxy truth rides along: Chat shows a stopped-proxy banner with
    # Start/Restart and greys the agent dots instead of green dots
    # over a dead proxy (swarm3). One short probe, never raises.
    try:
        proxy_up = proxy_client.reachable(timeout=1.0)
    except Exception:  # noqa: BLE001
        proxy_up = False
    try:
        proxy_running = bool(runtime_service.status().get("running"))
    except Exception:  # noqa: BLE001
        proxy_running = proxy_up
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

    agents = []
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


