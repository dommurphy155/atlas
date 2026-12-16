"""Configuration + provider/model routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import security
from ..deps import client_ip, rate_limit, require_csrf, require_reauth_strict, require_session
from ..services import config_service, proxy_client

router = APIRouter(prefix="/api", tags=["config"])


@router.get("/config")
def get_config(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    health = proxy_client.health()
    return {
        # Lets the UI say "will use when started" instead of inventing
        # a live proxy from resolved file values (swarm4).
        "proxy": {"reachable": health is not None},
        "resolved": config_service.resolved(),
        "runtime_provider": config_service.read_runtime_provider(),
        "providers": config_service.providers(),
    }


@router.get("/config/env")
def get_env(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return config_service.read_env()


class ProviderBody(BaseModel):
    provider: str
    model: str = ""
    password: str


@router.post("/config/provider")
def set_provider(body: ProviderBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)  # max 5 provider switches/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    if body.provider not in config_service.providers():
        raise HTTPException(400, "Unknown provider")
    payload = config_service.write_runtime_provider(body.provider, body.model)
    security.audit("provider_changed", "", client_ip(request),
                   f"{body.provider} model={body.model}")
    return {"ok": True, "runtime_provider": payload,
            "note": "Applied on next proxy restart."}


class EnvBody(BaseModel):
    values: dict[str, str]
    password: str = ""


@router.post("/config/env/preview")
def preview_env(body: EnvBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)  # max 20 previews/min
    # Preview is a read-only diff of values the session already sees on
    # this page; demanding the password just to LOOK was pure friction.
    # Applying (POST /config/env) still requires reauth.
    return config_service.preview_env(body.values)


@router.post("/config/env")
def write_env(body: EnvBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 5, window=60)  # max 5 env writes/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    res = config_service.write_env(body.values)
    if not res.get("ok"):
        raise HTTPException(400, "; ".join(res.get("errors", ["Invalid values"])))
    security.audit("config_written", "", client_ip(request),
                   f"keys={len(body.values)} backup={bool(res.get('backup'))}")
    return res


class RestartBody(BaseModel):
    password: str


@router.post("/system/restart")
def restart(body: RestartBody, request: Request) -> dict:
    from ..services import runtime_service
    require_session(request)
    require_csrf(request)
    rate_limit(request, 3, window=60)  # max 3 restarts/min
    if not require_reauth_strict(request, body.password):
        raise HTTPException(403, "Reauthentication failed")
    res = runtime_service.action("restart")
    security.audit("proxy_restarted" if res.get("ok") else "proxy_restart_failed",
                   "", client_ip(request), res.get("message", ""))
    return res
