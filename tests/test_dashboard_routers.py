"""Authenticated router coverage: auth, security, system, config, keys, models.

Drives the real FastAPI app with a real session (see _chat_helpers).
Service-layer behaviour is covered in test_dashboard_services.py; these
tests pin the HTTP contract: session/CSRF gates, status codes,
and the audit side effects.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Set env vars BEFORE any dashboard imports so config picks them up
# Must override, not setdefault, because test infrastructure may have set them
os.environ["DASHBOARD_ALLOWED_HOSTS"] = "localhost,127.0.0.1,::1,testserver,testserver.local"
os.environ["DASHBOARD_PUBLIC_TLS"] = "0"

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from _chat_helpers import signed_in_client  # noqa: E402

PW = "pw-Long-Enough-1"




@pytest.fixture()
def client(_db_env):
    return signed_in_client(PW, step_up=True)


@pytest.fixture()
def anon(_db_env):
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    return TestClient(app, base_url="http://testserver.local")


# ---------------------------------------------------------------------------
# auth
# ---------------------------------------------------------------------------
def test_auth_status_and_me(client, anon):
    st = anon.get("/api/auth/status")
    assert st.status_code == 200 and st.json()["configured"] is True
    assert st.json()["authenticated"] is False
    st2 = client.get("/api/auth/status")
    assert st2.json()["authenticated"] is True
    me = client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["username"] == "admin"
    assert "ip" in me.json()["session"]


def test_auth_unauthenticated_mutations_rejected(anon):
    assert anon.post("/api/auth/logout-all", json={}).status_code in (401, 403)
    assert anon.get("/api/security").status_code in (401, 403)
    assert anon.get("/api/config").status_code in (401, 403)
    assert anon.get("/api/keys").status_code in (401, 403)
    assert anon.get("/api/overview").status_code in (401, 403)


def test_login_wrong_then_right_password(client, anon):
    bad = anon.post("/api/auth/login", json={"identifier": "admin", "password": "wrong-password"})
    assert bad.status_code == 401
    ok = anon.post("/api/auth/login", json={"identifier": "admin", "password": PW})
    assert ok.status_code == 200 and ok.json()["ok"] is True
    assert "csrf_token" in ok.json()
    assert anon.cookies.get("atlas_session")


def test_login_when_not_configured(anon, monkeypatch):
    from dashboard.api import security
    monkeypatch.setattr(security, "admin_exists", lambda: False)
    monkeypatch.setattr(security, "get_admin", lambda: None)
    r = anon.post("/api/auth/login", json={"password": "x"})
    assert r.status_code == 409


def test_login_identifier_then_session_works(client, anon):
    """Email-or-username + password logs straight in (no 428/second factor)."""
    r = anon.post("/api/auth/login", json={"identifier": "admin", "password": PW})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert "428" not in str(r.status_code)
    assert anon.get("/api/auth/me").status_code == 200


def test_login_accepts_email_or_username(client, anon):
    from dashboard.api import security
    assert security.set_admin_identity(email="person@example.com")
    ok = anon.post("/api/auth/login",
                   json={"identifier": "Person@Example.com", "password": PW})
    assert ok.status_code == 200 and ok.json()["ok"] is True
    bad = anon.post("/api/auth/login",
                    json={"identifier": "other@example.com", "password": PW})
    assert bad.status_code == 401
    nopw_only = anon.post("/api/auth/login", json={"password": PW})
    assert nopw_only.status_code == 401


def test_logout_clears_and_revokes(client):
    r = client.post("/api/auth/logout")
    assert r.status_code == 200 and r.json()["ok"] is True
    # Session revoked server-side: me now fails.
    assert client.get("/api/auth/me").status_code in (401, 403)


# ---------------------------------------------------------------------------
# security
# ---------------------------------------------------------------------------
def test_security_overview_and_audit_verify(client):
    r = client.get("/api/security")
    assert r.status_code == 200
    body = r.json()
    assert "sessions" in body and "audit" in body and "audit_chain_ok" in body
    v = client.get("/api/security/audit/verify")
    assert v.status_code == 200 and v.json()["state"]


def test_password_change_flow(client):
    # No current-password reauth once logged in: weak new -> 400 first.
    weak = client.post("/api/security/password", json={"new": "short"})
    assert weak.status_code == 400
    # Good change with no current password -> ok, other sessions revoked.
    good = client.post("/api/security/password", json={"new": "New-Pass-Long-2"})
    assert good.status_code == 200 and good.json()["ok"] is True


def test_session_revoke_guards(client):
    # Cannot revoke own session via revoke endpoint.
    cur = client.cookies.get("atlas_session")
    r = client.post("/api/security/sessions/revoke", json={"session_id": cur})
    assert r.status_code == 400
    # Revoke-all-but-current succeeds.
    r2 = client.post("/api/security/sessions/revoke", json={"session_id": ""})
    assert r2.status_code == 200 and "revoked" in r2.json()


# ---------------------------------------------------------------------------
# system / overview
# ---------------------------------------------------------------------------
def test_overview_and_system_status(client, monkeypatch):
    import dashboard.api.services.proxy_client as pc
    monkeypatch.setattr(pc, "live_summary", lambda: {"keys": {"in_flight": 0}})
    monkeypatch.setattr(pc, "key_health", lambda: {"keys": [], "summary": {}})
    monkeypatch.setattr(pc, "health", lambda: {"status": "ok", "listen": "127.0.0.1:8788"})
    r = client.get("/api/overview")
    assert r.status_code == 200 and "metrics" in r.json()
    s = client.get("/api/system/status")
    assert s.status_code == 200 and "runtime" in s.json()


def test_system_readonly_endpoints(client, monkeypatch):
    import dashboard.api.services.system_service as ss
    monkeypatch.setattr(ss, "diagnostics", lambda: {"version": {}})
    monkeypatch.setattr(ss, "check_updates", lambda: {"ok": True, "available": False})
    monkeypatch.setattr(ss, "list_backups", lambda: [])
    monkeypatch.setattr(ss, "doctor", lambda: {"ok": True})
    monkeypatch.setattr(ss, "update_available", lambda: {"available": False})
    for path in ("/api/system/diagnostics", "/api/system/updates",
                 "/api/system/backups", "/api/system/doctor", "/api/system/update"):
        r = client.get(path)
        assert r.status_code == 200, path


def test_unit_action_validation(client, monkeypatch):
    import dashboard.api.services.system_service as ss
    monkeypatch.setattr(ss, "proxy_action", lambda a: {"ok": True, "message": "done"})
    bad_unit = client.post("/api/system/nope/restart", json={"identifier": "admin", "password": PW})
    assert bad_unit.status_code == 400
    bad_action = client.post("/api/system/proxy/explode", json={"identifier": "admin", "password": PW})
    assert bad_action.status_code == 400
    ok = client.post("/api/system/proxy/restart", json={"identifier": "admin", "password": PW})
    assert ok.status_code == 200 and ok.json()["message"] == "done"


def test_backup_endpoint(client, monkeypatch, tmp_path):
    import dashboard.api.services.system_service as ss
    monkeypatch.setattr(ss, "BACKUP_DIR", tmp_path / "backups")
    import os
    envf = tmp_path / ".env"
    envf.write_text("X=1\n")
    os.chmod(envf, 0o600)
    monkeypatch.setattr(ss, "ENV_FILE", envf)
    r = client.post("/api/system/backup", json={"password": PW, "label": "test"})
    assert r.status_code == 200 and r.json()["ok"] is True


# ---------------------------------------------------------------------------
# config + keys + models
# ---------------------------------------------------------------------------
def test_config_endpoints(client, monkeypatch, tmp_path):
    from dashboard.api.services import config_service as cs
    monkeypatch.setattr(cs, "_RUNTIME_PROVIDER", tmp_path / "rp.json")
    envf = tmp_path / ".env"
    envf.write_text("LISTEN_PORT=9000\n")
    monkeypatch.setattr(cs, "ENV_FILE", envf)
    r = client.get("/api/config")
    assert r.status_code == 200 and "resolved" in r.json()
    e = client.get("/api/config/env")
    assert e.status_code == 200
    bad = client.post("/api/config/provider", json={"provider": "nope", "password": PW})
    assert bad.status_code == 400
    good = client.post("/api/config/provider", json={"provider": "nvidia", "model": "m1", "password": PW})
    assert good.status_code == 200 and good.json()["runtime_provider"]["provider"] == "nvidia"
    prev = client.post("/api/config/env/preview", json={"values": {"LISTEN_PORT": "9100"}, "password": PW})
    assert prev.status_code == 200
    badenv = client.post("/api/config/env", json={"values": {"LISTEN_PORT": "x\nEVIL=1"}, "password": PW})
    assert badenv.status_code == 400


def test_keys_endpoints(client, monkeypatch, tmp_path):
    import proxy.config as cfg
    from dashboard.api.services import key_service as ks
    kf = tmp_path / "keys.txt"
    kf.write_text("sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa\n")
    monkeypatch.setattr(cfg, "KEY_FILE", str(kf))
    monkeypatch.setattr(cfg, "FALLBACK_KEY_FILE", str(kf))
    monkeypatch.setattr(ks, "_live_by_index", lambda: {})
    import dashboard.api.services.proxy_client as pc
    monkeypatch.setattr(pc, "key_health", lambda: {"summary": {"healthy": 1}})
    r = client.get("/api/keys")
    assert r.status_code == 200 and r.json()["pool"]["total"] == 1
    imp = client.post("/api/keys/import", json={"keys": ["sk-or-v1-bbbbbbbbbbbbbbbbbbbbbbbb"], "password": PW})
    assert imp.status_code == 200 and imp.json()["added"] == 1
    fp = ks.fingerprint("sk-or-v1-bbbbbbbbbbbbbbbbbbbbbbbb")
    tog = client.post("/api/keys/toggle", json={"fingerprint": fp, "enabled": False, "password": PW})
    assert tog.status_code == 200 and tog.json()["enabled"] is False
    bulk = client.post("/api/keys/bulk-toggle", json={"fingerprints": [fp], "enabled": True, "password": PW})
    assert bulk.status_code == 200 and bulk.json()["changed"] == 1
    rem = client.post("/api/keys/remove", json={"fingerprint": fp, "password": PW})
    assert rem.status_code == 200
    missing = client.post("/api/keys/remove", json={"fingerprint": "nope", "password": PW})
    assert missing.status_code == 404


def test_keys_import_file_outside_roots_rejected(client):
    r = client.post("/api/keys/import-file", json={"path": "/etc/passwd", "password": PW})
    assert r.status_code == 403


def test_models_providers_and_unknown_catalogue(client):
    r = client.get("/api/models/providers")
    assert r.status_code == 200 and len(r.json().get("providers", [])) >= 2
    c = client.get("/api/models/catalogue?provider=nope")
    assert c.status_code == 200 and c.json()["ok"] is False


def test_password_reuse_rejected(client):
    from dashboard.api import security as _sec
    _sec.record_password_history(_sec.get_admin()["password_hash"])
    reused = client.post("/api/security/password", json={"current": PW, "new": PW})
    assert reused.status_code == 400
