"""Local (TUI) session bootstrap: token + direct loopback, never proxied."""
import os
import stat
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response

from dashboard.api import deps, security
from dashboard.api.deps import (
    client_ip,
    ensure_local_token,
    is_direct_loopback,
    local_session_allowed,
)
from dashboard.api.routers import auth
from dashboard.api.services import model_service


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
    "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
    "x-atlas-tunnel", "x-atlas-client-ip", "cf-connecting-ip",
    "true-client-ip"])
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


# --- token requirement -----------------------------------------------------
def test_loopback_alone_no_longer_mints(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "LOCAL_TOKEN_PATH", tmp_path / "local_token")
    monkeypatch.delenv("ATLAS_ALLOW_LOCAL_SESSION", raising=False)
    assert not local_session_allowed(req())
    monkeypatch.setattr(security, "audit", lambda *a: None)
    with pytest.raises(HTTPException) as e:
        auth.local_session(req(), Response())
    assert e.value.status_code == 403


def test_token_file_generated_0600_and_accepted(tmp_path, monkeypatch):
    path = tmp_path / "data" / "local_token"
    monkeypatch.setattr(deps, "LOCAL_TOKEN_PATH", path)
    monkeypatch.delenv("ATLAS_ALLOW_LOCAL_SESSION", raising=False)
    token = ensure_local_token()
    assert len(token) >= 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert ensure_local_token() == token  # stable across calls
    assert local_session_allowed(
        req(headers={"x-atlas-local-token": token}))
    assert not local_session_allowed(
        req(headers={"x-atlas-local-token": "wrong-token-value"}))
    # Tunnel marker denies even with the real token.
    assert not local_session_allowed(req(headers={
        "x-atlas-local-token": token, "x-atlas-tunnel": "1"}))
    assert not local_session_allowed(req(
        peer="203.0.113.9", headers={"x-atlas-local-token": token}))


def test_env_opt_in_still_rejects_tunnel(tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "LOCAL_TOKEN_PATH", tmp_path / "local_token")
    monkeypatch.setenv("ATLAS_ALLOW_LOCAL_SESSION", "1")
    assert local_session_allowed(req())
    assert not local_session_allowed(req(headers={"x-atlas-tunnel": "1"}))
    assert not local_session_allowed(
        req(headers={"x-forwarded-for": "203.0.113.9"}))


def test_tui_sends_token_only_to_loopback(tmp_path, monkeypatch):
    (tmp_path / "local_token").write_text("t" * 43 + "\n")
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from tui.client import AtlasClient
    for base, expect_token in (("http://127.0.0.1:8080", True),
                               ("https://dashboard.example.com", False)):
        client = AtlasClient(base)
        seen = {}

        class Resp:
            status_code = 200

            def json(self):
                return {"csrf_token": "csrf", "username": "admin"}

        def fake_post(path, json=None, headers=None, _seen=seen):
            _seen.update(headers or {})
            return Resp()

        monkeypatch.setattr(client._http, "post", fake_post)
        assert client.local_login()
        assert ("X-Atlas-Local-Token" in seen) is expect_token


# --- session IP -------------------------------------------------------------
def test_atlas_client_ip_only_from_loopback():
    assert client_ip(req(headers={
        "x-atlas-tunnel": "1", "x-atlas-client-ip": "203.0.113.9"})) \
        == "203.0.113.9"
    # Remote peer cannot spoof it.
    assert client_ip(req(peer="198.51.100.7", headers={
        "x-atlas-client-ip": "203.0.113.9"})) == "198.51.100.7"
    # Malformed falls back to the peer.
    assert client_ip(req(headers={"x-atlas-client-ip": "not-an-ip"})) \
        == "127.0.0.1"


def test_atlas_client_ip_ignored_on_nginx_path():
    # nginx controls XFF/X-Real-IP but passes X-Atlas-* through: the
    # generic chain must win so a client cannot spoof its session IP.
    assert client_ip(req(headers={
        "x-forwarded-for": "203.0.113.9",
        "x-atlas-client-ip": "198.51.100.7"})) == "203.0.113.9"


# --- local model test URL guard ---------------------------------------------
@pytest.mark.parametrize("url", [
    "http://127.0.0.1:11434", "http://localhost:8000/v1",
    "http://[::1]:8000", "http://192.168.1.50:1234",
    "http://10.0.0.5:8000", "http://172.16.0.9:8000",
    "http://100.101.102.103:8000",  # Tailscale CGNAT
    "https://ollama.localhost:8443",
])
def test_local_url_allowed(url):
    assert model_service.validate_local_base_url(url) == url


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data",  # cloud metadata
    "http://169.254.170.2/", "http://[fe80::1]:8000/",
    "http://100.100.100.100/", "http://[fd00:ec2::254]/",
    "http://metadata.google.internal/", "http://8.8.8.8:8000",
    "http://example.com:8000", "http://0.0.0.0:8000",
    "ftp://127.0.0.1:8000", "http://user:pass@127.0.0.1:8000",
    "http://127.0.0.1:8000/?x=1", "http://2130706433:8000",
    "", "not a url",
])
def test_local_url_blocked(url):
    with pytest.raises(ValueError):
        model_service.validate_local_base_url(url)


def test_local_url_configured_hostname_must_resolve_private(monkeypatch):
    configured = ["http://ollama.lan:11434"]
    monkeypatch.setattr(
        model_service.socket, "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("192.168.1.50", 11434))])
    assert model_service.validate_local_base_url(
        "http://ollama.lan:11434", configured)
    # Same name resolving to metadata (rebinding) is blocked.
    monkeypatch.setattr(
        model_service.socket, "getaddrinfo",
        lambda *a, **k: [(2, 1, 6, "", ("169.254.169.254", 11434))])
    with pytest.raises(ValueError):
        model_service.validate_local_base_url(
            "http://ollama.lan:11434", configured)
    # Unconfigured hostname never reaches DNS.
    with pytest.raises(ValueError):
        model_service.validate_local_base_url("http://other.lan:11434",
                                              configured)


def test_test_local_never_fetches_blocked_url():
    res = model_service.test_local("http://169.254.169.254/")
    assert res["ok"] is False and res["models"] == []


# --- log perms / umask --------------------------------------------------------
def test_startup_hardening_tightens_logs(tmp_path, monkeypatch):
    from dashboard.api import config as cfg
    from dashboard.api import main
    log = tmp_path / "dashboard.log"
    log.write_text("secret-ish\n")
    os.chmod(log, 0o644)
    for name in ("PROXY_LOG", "RUNTIME_LOG", "DASHBOARD_LOG"):
        monkeypatch.setattr(cfg, name, log)
    monkeypatch.setattr(main._config, "DASHBOARD_LOG", log)
    old_umask = os.umask(0o022)
    try:
        main._harden_file_permissions()
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        probe = tmp_path / "created.log"
        probe.write_text("x")
        assert stat.S_IMODE(probe.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)
