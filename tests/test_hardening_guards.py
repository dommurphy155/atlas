"""Regression tests for the audit hardening pass.

Pins:
  * proxy refuses a non-loopback bind without ATLAS_API_TOKEN (fail closed)
  * streamed inbound body cap on proxy POSTs (413, not unbounded buffer)
  * TOTP replay: the same accepted code cannot be replayed in its window
  * single version source across npm / proxy / dashboard / CLI
  * npm tarball ships the built dashboard frontend (dist/index.html)
"""
from __future__ import annotations

import json
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


def test_nonloopback_bind_without_token_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTEN_HOST", "0.0.0.0")
    monkeypatch.delenv("ATLAS_API_TOKEN", raising=False)
    # Reload proxy.main in a subprocess so import-time guard fires cleanly.
    code = (
        "import os, sys\n"
        "os.environ['LISTEN_HOST']='0.0.0.0'\n"
        "os.environ.pop('ATLAS_API_TOKEN', None)\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "try:\n"
        "    import proxy.main\n"
        "    print('IMPORTED_OK')\n"
        "except RuntimeError as e:\n"
        "    print('REFUSED:', e)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(REPO))
    assert "REFUSED:" in r.stdout, r.stdout + r.stderr
    assert "ATLAS_API_TOKEN" in r.stdout


def test_loopback_bind_without_token_allowed():
    from proxy.config import is_loopback_bind
    assert is_loopback_bind("127.0.0.1") is True
    assert is_loopback_bind("::1") is True
    assert is_loopback_bind("localhost") is True
    assert is_loopback_bind("0.0.0.0") is False
    assert is_loopback_bind("192.168.1.5") is False


def test_proxy_body_cap_rejects_oversized(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_MAX_REQUEST_BYTES", "1024")
    # Fresh subprocess: cap is read at import.
    code = (
        "import os, sys\n"
        "os.environ['ATLAS_MAX_REQUEST_BYTES']='1024'\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from fastapi.testclient import TestClient\n"
        "import proxy.main as m\n"
        "c = TestClient(m.app, raise_server_exceptions=False)\n"
        "big = 'x' * 5000\n"
        "r = c.post('/v1/chat/completions', content=big, headers={'content-type':'application/json'})\n"
        "print(r.status_code)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=str(REPO))
    assert "\n413" in "\n" + r.stdout, r.stdout + r.stderr[-500:]


def test_totp_replay_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db, security
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db", raising=False)
    db.init_db()
    secret = security.new_totp_secret()
    code = security._pyotp().TOTP(secret).now()
    assert security.verify_totp(secret, code) is True
    # Same code, same window: pyotp accepts, replay guard must not.
    assert security.verify_totp(secret, code) is False


def test_single_version_source():
    npm_v = json.loads((REPO / "npm" / "package.json").read_text())["version"]
    from proxy.config import VERSION as proxy_v
    assert proxy_v == npm_v
    dash_cfg = (REPO / "dashboard" / "api" / "config.py").read_text()
    assert "_PXY_VERSION" in dash_cfg
    atlas_cli = (REPO / "atlas" / "bin" / "atlas").read_text()
    assert "_PXY_VERSION" in atlas_cli
    web_v = json.loads((REPO / "dashboard" / "web" / "package.json").read_text())["version"]
    assert web_v == npm_v
    pyproject = (REPO / "pyproject.toml").read_text()
    assert f'version = "{npm_v}"' in pyproject


def test_tarball_ships_frontend():
    archive = REPO / "npm" / "app" / "atlas-repo.tar.gz"
    if not archive.exists():
        pytest.skip("tarball not built (run node npm/scripts/prebuild.js)")
    with tarfile.open(archive, "r:gz") as tf:
        names = {n.lstrip("./") for n in tf.getnames()}
    assert any(n.endswith("dashboard/web/dist/index.html") for n in names), \
        "npm tarball is missing the built dashboard frontend (dist/index.html)"
    assert not any("node_modules/" in n for n in names), "tarball must not ship node_modules"


def test_totp_previous_step_replay_rejected_next_step(tmp_path, monkeypatch):
    """The flagged bypass: a code from step N replayed at step N+1 (still
    inside valid_window) must be rejected — acceptance binds to the
    MATCHED step, so claiming N+1 for an N-code is impossible."""
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db, security
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db", raising=False)
    db.init_db()
    secret = security.new_totp_secret()
    totp = security._pyotp().TOTP(secret)
    from datetime import datetime, timedelta, timezone
    prev_step_time = datetime.now(timezone.utc) - timedelta(seconds=30)
    prev_code = totp.at(prev_step_time)
    # First use of the previous-step code: accepted, claims prev step.
    assert security.verify_totp(secret, prev_code) is True
    # Immediate replay: rejected.
    assert security.verify_totp(secret, prev_code) is False
    # Current-step code still works after that.
    assert security.verify_totp(secret, totp.now()) is True
