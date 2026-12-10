"""Optional auth gate for the otherwise-unauthenticated proxy API.

The proxy hands out pooled upstream keys and has no authentication of its own.
Local tooling — the Hermes plugin, the dashboard, the ``atlas`` CLI — talks to
it over loopback without credentials, so the bind address is the security
boundary. ``LISTEN_HOST`` defaults to ``127.0.0.1``, which is fine.

When an operator deliberately binds wider (``0.0.0.0`` or a LAN IP, e.g. so
client harnesses on other machines can reach the proxy) they should also set
``ATLAS_API_TOKEN``. This middleware then requires that token from every
non-loopback client while loopback clients keep working untouched.

The token is accepted as:
  - ``Authorization: Bearer <token>`` — the OpenAI-standard form clients
    already send when a base_url is configured. The proxy ignores the client
    key itself, so there is no clash with the pool.
  - ``X-Atlas-Token: <token>``

Deliberately NOT accepted in the query string: URLs land in access logs and
proxy logs, so a query parameter would leak the credential into files that
outlive the request.

Pure ASGI, mirroring the other middleware: no BaseHTTP dependency, and it
never raises — a gate bug must not take down the data plane.
"""
from __future__ import annotations

import hmac
import json
from typing import Any

from .logger import get_logger

log = get_logger(__name__)


def is_loopback(host: str) -> bool:
    """True for loopback peers — the trusted local admin plane."""
    return host == "::1" or host == "localhost" or host.startswith("127.")


def _supplied_token(scope: dict) -> str:
    """Candidate token from headers. Empty when none was sent."""
    for key, value in scope.get("headers") or []:
        if not isinstance(key, (bytes, bytearray)):
            continue
        name = bytes(key).lower().decode("latin-1")
        if name == "authorization":
            raw = bytes(value).decode("latin-1").strip()
            if raw.lower().startswith("bearer "):
                return raw[7:].strip()
            return raw
        if name == "x-atlas-token":
            return bytes(value).decode("latin-1").strip()
    return ""


class AuthGateMiddleware:
    """Reject non-loopback clients that do not carry ATLAS_API_TOKEN.

    A no-op when the token is unset — the operator is then relying on the bind
    address alone, which is the documented default for a local install.
    """

    def __init__(self, app: Any, token: str = "") -> None:
        self.app = app
        self.token = token or ""

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if not self.token or scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        client = (scope.get("client") or ("", 0))[0]
        if not client or is_loopback(client):
            await self.app(scope, receive, send)
            return

        supplied = _supplied_token(scope)
        # compare_digest on str raises TypeError for non-ASCII input
        # (latin-1 headers can carry codepoints >= 128). Encode to
        # bytes first — compare_digest is defined on bytes for all
        # inputs — so a hostile non-ASCII token is a clean 401, never
        # an exception out of a middleware that must never raise.
        try:
            token_ok = bool(supplied) and hmac.compare_digest(
                supplied.encode("utf-8", "surrogatepass"),
                self.token.encode("utf-8", "surrogatepass"),
            )
        except Exception:  # noqa: BLE001 — gate must never raise
            token_ok = False
        if token_ok:
            await self.app(scope, receive, send)
            return

        log.warning(
            "auth gate refused %s %s from %s (token %s)",
            scope.get("method", "?"),
            scope.get("path", "?"),
            client,
            "wrong" if supplied else "missing",
        )
        await self._reject(send)

    async def _reject(self, send: Any) -> None:
        body = json.dumps({
            "error": {
                "message": (
                    "Unauthorized: this proxy hands out pooled API keys; "
                    "non-loopback access requires the configured ATLAS_API_TOKEN."
                ),
                "type": "auth_error",
            }
        }).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="atlas-proxy"'),
            ],
        })
        await send({"type": "http.response.body", "body": body})