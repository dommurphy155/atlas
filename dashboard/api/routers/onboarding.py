"""Onboarding state routes.

GET  /api/onboarding — persisted state (onboarding_complete/completed,
     selected_agents/agents, selected_providers/providers) + defaults
     (proxy 8788 / dashboard 8080) + configured ports + agent/provider
     catalogues (available_*) with measured harness status and key
     presence.
POST /api/onboarding — partial update of the same fields.
POST /api/onboarding/selections — {agents, providers} (web gate shape).
POST /api/onboarding/complete — {agents, providers, skipped}; skipped
     completes with whatever (possibly empty) selection exists.

Recording a provider selection never switches the active provider and
never stores a key (extra fields, e.g. an api_key, are rejected rather
than silently swallowed — keys enter only via /api/keys/import).
Configuring agents is opt-in (``configure_agents``) because it rewrites
harness config through the existing ``atlas setup`` path, so it demands
the same strict password re-auth as POST /api/harness/{h}/apply.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from .. import security
from ..deps import (
    client_ip,
    rate_limit,
    require_csrf,
    require_reauth_strict,
    require_session,
)
from ..services import onboarding_service

router = APIRouter(prefix="/api", tags=["onboarding"])


@router.get("/onboarding")
def get_onboarding(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return onboarding_service.view()


class OnboardingBody(BaseModel):
    # forbid: a key/password-for-provider field sent here must fail
    # loudly, not be ignored while the UI believes it was stored.
    model_config = ConfigDict(extra="forbid")

    onboarding_complete: bool | None = None
    selected_agents: list[str] | None = None
    selected_providers: list[str] | None = None
    agents: list[str] | None = None       # alias of selected_agents
    providers: list[str] | None = None    # alias of selected_providers
    configure_agents: bool = False
    install_missing: bool = False
    password: str = ""


class SelectionsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agents: list[str] = []
    providers: list[str] = []


class CompleteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agents: list[str] | None = None
    providers: list[str] | None = None
    skipped: bool = False


def _normalise(values: list[str], known: list[str], kind: str) -> list[str]:
    out: list[str] = []
    for raw in values:
        value = str(raw).strip().lower()
        if value and value not in out:
            out.append(value)
    unknown = [v for v in out if v not in known]
    if unknown:
        raise HTTPException(
            400, f"Unknown {kind}(s): {', '.join(unknown)}. "
                 f"Known: {', '.join(known)}")
    return out


def _apply(request: Request, *, complete: bool | None,
           agents_in: list[str] | None, providers_in: list[str] | None,
           configure_agents: bool = False, install_missing: bool = False,
           password: str = "", allow_empty_complete: bool = False) -> dict:
    current = onboarding_service.read_state()
    selected_agents = (
        _normalise(agents_in, onboarding_service.AGENT_IDS, "agent")
        if agents_in is not None else current["selected_agents"])
    selected_providers = (
        _normalise(providers_in, onboarding_service.known_providers(),
                   "provider")
        if providers_in is not None else current["selected_providers"])
    if complete is None:
        complete = current["onboarding_complete"]

    if complete and not allow_empty_complete and (
            not selected_agents or not selected_providers):
        # The wizard cannot finish with nothing chosen (unless the user
        # explicitly skipped); recording complete=true anyway would hide
        # onboarding forever on a selection that does not exist.
        raise HTTPException(
            400, "Select at least one agent and one provider before "
                 "completing onboarding")

    if configure_agents:
        if not require_reauth_strict(request, password):
            raise HTTPException(403, "Reauthentication failed")
        if onboarding_service.configure_busy():
            raise HTTPException(
                409, "Agent configuration is already running")

    state = onboarding_service.write_state(
        onboarding_complete=complete,
        selected_agents=selected_agents,
        selected_providers=selected_providers)
    security.audit(
        "onboarding_updated", "", client_ip(request),
        f"complete={complete} agents={','.join(selected_agents)} "
        f"providers={','.join(selected_providers)}")

    started = False
    if configure_agents and selected_agents:
        started = onboarding_service.start_configure_agents(
            selected_agents, install_missing=install_missing)
        security.audit("onboarding_agent_config_started", "",
                       client_ip(request), ",".join(selected_agents))

    return {
        "ok": True,
        **onboarding_service.view(state),
        "agent_config_started": started,
        "note": ("Selections recorded. Active provider unchanged — switch "
                 "via POST /api/config/provider; add keys via "
                 "POST /api/keys/import."),
    }


@router.post("/onboarding")
def post_onboarding(body: OnboardingBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    return _apply(
        request,
        complete=body.onboarding_complete,
        agents_in=(body.selected_agents if body.selected_agents is not None
                   else body.agents),
        providers_in=(body.selected_providers
                      if body.selected_providers is not None
                      else body.providers),
        configure_agents=body.configure_agents,
        install_missing=body.install_missing,
        password=body.password)


@router.post("/onboarding/selections")
def post_selections(body: SelectionsBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    return _apply(request, complete=None, agents_in=body.agents,
                  providers_in=body.providers)


@router.post("/onboarding/complete")
def post_complete(body: CompleteBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    return _apply(request, complete=True, agents_in=body.agents,
                  providers_in=body.providers,
                  allow_empty_complete=body.skipped)
