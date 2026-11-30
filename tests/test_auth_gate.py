"""Tests for AuthGateMiddleware.

Synchronous on purpose: pytest-asyncio is not a project dependency, so an
``async def`` test would never be awaited and would silently vanish. The async
middleware is driven with ``asyncio.run()``.
"""
import asyncio
import os
import sys
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from proxy.auth_gate import AuthGateMiddleware, is_loopback  # noqa: E402

TOKEN = "test-token-123"


def make_scope(path="/health", method="GET", headers=None,
               client=("203.0.113.9", 55555)):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers or [],
        "client": client,
    }


def run(scope, token=TOKEN):
    """Drive the middleware; return (status, app_called)."""
    app = AsyncMock()
    send = AsyncMock()
    mw = AuthGateMiddleware(app, token=token)
    asyncio.run(mw(scope, AsyncMock(), send))
    status = None
    for call in send.call_args_list:
        msg = call.args[0]
        if isinstance(msg, dict) and msg.get("type") == "http.response.start":
            status = msg["status"]
    return status, app.called


def bearer(value):
    return [(b"authorization", f"Bearer {value}".encode())]


def test_loopback_always_passes_without_token():
    status, called = run(make_scope(client=("127.0.0.1", 5000)))
    assert called and status is None


def test_ipv6_loopback_passes():
    assert is_loopback("::1")
    _, called = run(make_scope(client=("::1", 5000)))
    assert called


def test_remote_without_token_is_rejected():
    status, called = run(make_scope())
    assert status == 401 and not called


def test_remote_with_correct_bearer_passes():
    status, called = run(make_scope(headers=bearer(TOKEN)))
    assert called and status is None


def test_remote_with_wrong_bearer_is_rejected():
    status, called = run(make_scope(headers=bearer("nope")))
    assert status == 401 and not called


def test_custom_header_passes():
    scope = make_scope(headers=[(b"x-atlas-token", TOKEN.encode())])
    _, called = run(scope)
    assert called


def test_empty_token_disables_the_gate():
    # An unset token must not lock anyone out — the bind address is the boundary.
    status, called = run(make_scope(), token="")
    assert called and status is None


def test_query_string_token_is_not_accepted():
    # Deliberate: URLs are logged, so a query credential would leak.
    scope = make_scope()
    scope["query_string"] = f"access_token={TOKEN}".encode()
    status, called = run(scope)
    assert status == 401 and not called


def test_non_http_scope_is_ignored():
    app = AsyncMock()
    mw = AuthGateMiddleware(app, token=TOKEN)
    asyncio.run(mw({"type": "lifespan"}, AsyncMock(), AsyncMock()))
    assert app.called