"""Appearance routes.

GET  /api/appearance — {appearance: {theme, accent, font, textSize,
     cursor, glow, density}}; defaults until first save.
POST /api/appearance — {appearance: {...}} (partial updates merge over
     the saved state); returns the saved appearance in the same shape.

Auth mirrors onboarding: session for reads, session + CSRF for writes,
same rate limits. Invalid/unknown values are 422 — validated manually
because main.py's RequestValidationError handler deliberately rewrites
pydantic errors to a generic 400 envelope, and this contract is 422.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .. import security
from ..deps import client_ip, rate_limit, require_csrf, require_session
from ..services import appearance_service

router = APIRouter(prefix="/api", tags=["appearance"])


@router.get("/appearance")
def get_appearance(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"appearance": appearance_service.read_state()}


@router.post("/appearance")
async def post_appearance(request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — any unparseable body is a 422 here
        raise HTTPException(422, "Request body must be valid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(422, "Request body must be an object")
    unknown = [k for k in body if k != "appearance"]
    if unknown:
        raise HTTPException(
            422, f"Unknown field(s): {', '.join(sorted(map(str, unknown)))}")
    if "appearance" not in body:
        raise HTTPException(422, "Missing 'appearance' object")
    try:
        merged = appearance_service.validate(
            body["appearance"], appearance_service.read_state())
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    saved = await run_in_threadpool(appearance_service.write_state, merged)
    security.audit(
        "appearance_updated", "", client_ip(request),
        " ".join(f"{k}={v}" for k, v in saved.items()))
    return {"appearance": saved}
