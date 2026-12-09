"""Harness routes — configure Claude Code / Codex / Hermes to use Atlas.

Every state the UI renders comes from the adapter's own detect/inspect/verify,
so a badge cannot disagree with what ``atlas setup <harness>`` would do.

Mutations require session + CSRF + password re-auth, matching the other
destructive surfaces. ``/harness/install`` is exempt from re-auth only in the
sense that it still needs it — installs write config, so they are treated as
sensitive as any other change.
"""
from __future__ import annotations

from fastapi import APIRouter, Request, HTTPException
from pydantic import BaseModel

from ..deps import require_session, require_csrf, require_reauth_strict, client_ip, rate_limit
from ..services import harness_service
from .. import security

router = APIRouter(prefix="/api", tags=["harness"])


@router.get("/harness")
def list_harness(request: Request, deep: bool = False) -> dict:
    """Status of every supported harness. Read-only.

    ``deep=true`` runs each adapter's verify() (shells out, costs seconds) —
    the UI asks for it only on an explicit Test action.

    The window is generous because Overview polls this every few seconds
    alongside the page's own load; two open tabs must not trip the limiter.
    """
    require_session(request)
    rate_limit(request, 60, window=60)
    return harness_service.overview(deep=deep)


@router.get("/harness/{harness}/plan")
def harness_plan(harness: str, request: Request) -> dict:
    """What setup would change, without changing it. Read-only."""
    require_session(request)
    rate_limit(request, 20, window=60)
    if harness not in harness_service.list_harnesses():
        raise HTTPException(404, "Unknown harness")
    return harness_service.plan(harness)


@router.post("/harness/{harness}/verify")
def harness_verify(harness: str, request: Request) -> dict:
    """Run the harness's own post-config check. Read-only."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 10, window=60)
    if harness not in harness_service.list_harnesses():
        raise HTTPException(404, "Unknown harness")
    res = harness_service.verify(harness)
    security.audit("harness_verified", "", client_ip(request),
                   f"{harness}: {res.get('message', '')[:120]}")
    return res


class ApplyBody(BaseModel):
    password: str
    install_missing: bool = True


@router.post("/harness/{harness}/apply")
def harness_apply(harness: str, body: ApplyBody, request: Request) -> dict:
    """Configure the harness (installing it first if missing).

    This is ``atlas setup <harness>`` — backup, atomic write, rollback on
    failure. Returns the CLI transcript so the UI can show exactly what ran.
    """
    require_session(request)
    require_csrf(request)
    rate_limit(request, 3, window=60)  # installs are slow; 3/min is plenty
    if harness not in harness_service.list_harnesses():
        raise HTTPException(404, "Unknown harness")
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")

    res = harness_service.start_install(harness, install_missing=body.install_missing)
    if not res.get("ok"):
        raise HTTPException(409, res.get("error", "install already running"))
    security.audit("harness_apply_started", "", client_ip(request), harness)
    return res


@router.get("/harness/install/state")
def install_state(request: Request) -> dict:
    """Progress of the in-flight install (single-slot). Read-only."""
    require_session(request)
    rate_limit(request, 120, window=60)  # frontend polls at 1.5s while installing
    return harness_service.install_state()