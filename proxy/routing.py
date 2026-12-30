"""Per-request provider/model routing (Atlas Operator brain switching).

The proxy normally serves one global active provider/model
(``runtime_provider.json``, hot-applied, force-default overrides the
client model). The operator agent must be able to switch brains for a
single request without hijacking every other agent, so a request may
carry an internal route field::

    {"_atlas_route": {"provider": "nvidia", "model": "some/model-id"},
     "model": "...", "messages": [...]}

Contract (ARCHITECTURE.md §2):

- The field is stripped before anything reaches an upstream, on every
  path (here, plus defence-in-depth pops in translation/classify).
- It is honoured ONLY from loopback or with a valid ``ATLAS_API_TOKEN``
  (``Authorization: Bearer`` / ``X-Atlas-Token``, same forms as the auth
  gate). Anyone else gets a secure reject — never a silent fall-back to
  the global provider, which would mask a misrouted operator turn.
- Unknown provider / empty model / malformed field is a clean 400.
- A valid route never touches ``runtime_provider.json`` or the global
  provider/pool: ``ProxyCore.for_route`` builds a per-request clone
  with that provider's own lazily-built, cached ``KeyPool``.
"""
from __future__ import annotations

import hmac
from dataclasses import dataclass
from typing import Any

from . import config as _cfg
from .auth_gate import _supplied_token, is_loopback
from .logger import get_logger
from .providers import normalize_provider

log = get_logger(__name__)

ROUTE_FIELD = "_atlas_route"

# Model ids are echoed in the x-atlas-model telemetry header, so they
# must be header-safe: no whitespace/control characters, bounded length.
_MAX_MODEL_LEN = 512


@dataclass(frozen=True)
class AtlasRoute:
    """One validated per-request route: exact provider + exact model."""

    provider: str
    model: str


class RouteError(ValueError):
    """Clean, client-facing route rejection (400 validation / 403 auth)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def route_authorized(request: Any) -> bool:
    """True when *request* may use ``_atlas_route``.

    Loopback peers are the trusted local admin plane (the dashboard
    calls the proxy server-side). Non-loopback callers must present the
    configured ``ATLAS_API_TOKEN``; when no token is configured there
    is nothing valid to present, so non-loopback routing stays off.
    A missing/unknown peer address is NOT loopback (fail closed) —
    unlike the auth gate, which only guards an already-tokened bind.
    """
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    if host and is_loopback(host):
        return True
    token = _cfg.ATLAS_API_TOKEN or ""
    if not token:
        return False
    supplied = _supplied_token(getattr(request, "scope", {}) or {})
    if not supplied:
        return False
    try:
        return hmac.compare_digest(
            supplied.encode("utf-8", "surrogatepass"),
            token.encode("utf-8", "surrogatepass"),
        )
    except Exception:  # noqa: BLE001 — auth check must never raise
        return False


def extract_route(request: Any, body: dict) -> AtlasRoute | None:
    """Pop and validate ``_atlas_route`` from *body* (mutates *body*).

    Returns None when the field is absent (or explicitly null — the
    dashboard's "auto" shape). Raises RouteError for an unauthorised
    caller (403, checked before validation so remote callers cannot
    probe the provider registry) or a malformed/unknown route (400).
    The field is stripped in every case, including rejections.
    """
    if ROUTE_FIELD not in body:
        return None
    raw = body.pop(ROUTE_FIELD)
    if raw is None:
        return None
    if not route_authorized(request):
        log.warning(
            "refused %s from non-loopback client without a valid "
            "ATLAS_API_TOKEN", ROUTE_FIELD,
        )
        raise RouteError(
            403,
            "_atlas_route is only honoured from loopback or with a "
            "valid ATLAS_API_TOKEN",
        )
    if not isinstance(raw, dict):
        raise RouteError(
            400, '_atlas_route must be an object {"provider": ..., "model": ...}'
        )
    provider_raw = raw.get("provider")
    model_raw = raw.get("model")
    if not isinstance(provider_raw, str) or not provider_raw.strip():
        raise RouteError(400, "_atlas_route.provider must be a non-empty string")
    provider = normalize_provider(provider_raw)
    if provider not in _cfg.PROVIDERS:
        raise RouteError(
            400,
            f"unknown _atlas_route provider: {provider_raw.strip()!r} "
            f"(registered: {', '.join(sorted(_cfg.PROVIDERS))})",
        )
    if not isinstance(model_raw, str) or not model_raw.strip():
        raise RouteError(400, "_atlas_route.model must be a non-empty string")
    model = model_raw.strip()
    if len(model) > _MAX_MODEL_LEN or not model.isascii() or any(
        c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in model
    ):
        raise RouteError(400, "_atlas_route.model is not a valid model id")
    return AtlasRoute(provider=provider, model=model)
