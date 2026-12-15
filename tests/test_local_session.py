"""Local-trust (TUI) session bootstrap: loopback only, never proxied."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response

from dashboard.api import security
from dashboard.api.deps import is_direct_loopback
from dashboard.api.routers import auth


def req(peer="127.0.0.1", headers=None):
    return SimpleNamespace(
        client=SimpleNamespace(host=peer),
        headers=headers or {}, cookies={}, scope={})


def test_direct_loopback_allowed():
    assert is_direct_loopback(req())
    assert is_direct_loopback(req("::1"))
    assert is_direct_loopback(req("127.0.0.53"))


def test_remote_denied():
    assert not is_direct_loopback(req("203.0.113.9"))
    assert not is_direct_loopback(req("192.168.1.5"))
    assert not is_direct_loopback(req("unknown"))


@pytest.mark.parametrize("header", [
    "x-forwarded-for", "x-real-ip", "forwarded", "via",
    "x-forwarded-host", "x-forwarded-proto"])
def test_proxied_loopback_denied(header):
    # nginx on the same host proxies public traffic from 127.0.0.1;
    # forwarding headers are what give it away.
    assert not is_direct_loopback(req(headers={header: "203.0.113.9"}))


def test_spoofed_loopback_xff_still_denied():
    assert not is_direct_loopback(
        req(headers={"x-forwarded-for": "127.0.0.1"}))


def test_endpoint_denies_proxied(monkeypatch):
    monkeypatch.setattr(security, "audit", lambda *a: None)
    with pytest.raises(HTTPException) as e:
        auth.local_session(req(headers={"x-real-ip": "203.0.113.9"}),
                           Response())
    assert e.value.status_code == 403


def test_endpoint_denies_remote(monkeypatch):
    monkeypatch.setattr(security, "audit", lambda *a: None)
    with pytest.raises(HTTPException) as e:
        auth.local_session(req(peer="203.0.113.9"), Response())
    assert e.value.status_code == 403


def test_local_cookies_not_secure(monkeypatch):
    # Regression: with DASHBOARD_PUBLIC_TLS=1 the local session cookie was
    # Secure, so it was never sent back over http://127.0.0.1 -> TUI 401.
    monkeypatch.setattr(auth, "COOKIE_SECURE", True)
    resp = Response()
    auth._set_cookies(resp, "sid", "csrf", secure=False)
    cookies = [v.decode() for k, v in resp.raw_headers if k == b"set-cookie"]
    assert cookies and all("Secure" not in c for c in cookies)
