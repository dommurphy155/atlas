"""Harness routes — configure Claude Code / Codex / Hermes to use Atlas.

Every state the UI renders comes from the adapter's own detect/inspect/verify,
so a badge cannot disagree with what ``atlas setup <harness>`` would do.

Mutations require session + CSRF + rate limit + audit. Agent setup /
configure deliberately does NOT require step-up password re-auth (operator
decision): the session is already authenticated, and setup only points the
harness at Atlas with backup/rollback. Reauth stays on genuinely sensitive
surfaces (API-key changes, system, security, config) — not here.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import security
from ..deps import client_ip, rate_limit, rate_limit_memory, require_csrf, require_session
from ..services import harness_service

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
    # Shallow detection is cache-served (harness_service) and polled
    # from split panes; deep verify shells out per agent and stays
    # tight. The limit is part of the bucket key, so the two budgets
    # are independent.
    rate_limit_memory(request, 10 if deep else 300, window=60)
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
    # Accepted for older clients, ignored: setup needs no reauth.
    password: str = ""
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
