"""Wizard-native dashboard onboarding (cleanup Stage 2).

Pins the owner decision 3 contract:
  * first admin is created ONLY by the wizard path
    (setup.dashboard_setup.ensure_admin) — the HTTP /setup/complete
    endpoint accepts no password (410), and the setup-token mechanism
    is gone;
  * ensure_admin keeps an existing admin, rejects mismatched/short
    passwords, and creates exactly once.

The subprocess creation path needs a venv python; these tests point it
at the repo .venv (skipped when absent, e.g. bare CI without bootstrap).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from setup import dashboard_setup as dash  # noqa: E402

VENV_PY = REPO / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
pytestmark = pytest.mark.skipif(
    not VENV_PY.exists(), reason="repo .venv not bootstrapped"
)


def _prompter(answers: list[str]):
    it = iter(answers)
    return lambda _label: next(it, "")


def test_ensure_admin_creates_then_keeps(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path / "data"))
    # Fresh repo root view: dashboard_setup resolves the DB via the child
    # process cwd=repo + DASHBOARD_DATA_DIR env inheritance.
    ok, msg = dash.ensure_admin(REPO, VENV_PY, _prompter(["dominic", "dominic@example.com", "pw-Long-Enough-1", "pw-Long-Enough-1"]))
    assert ok, msg
    # Second call: existing admin kept, no prompt consumed.
    def boom(_label):
        raise AssertionError("must not prompt when admin exists")
    ok2, msg2 = dash.ensure_admin(REPO, VENV_PY, boom)
    assert ok2 and msg2 == "already exists"


def test_ensure_admin_rejects_mismatch_and_short(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path / "data2"))
    ok, msg = dash.ensure_admin(REPO, VENV_PY, _prompter(["", "", "pw-Long-Enough-1", "pw-Different-1"]))
    assert not ok and "match" in msg
    ok, msg = dash.ensure_admin(REPO, VENV_PY, _prompter(["", "", "short", "short"]))
    assert not ok and "at least" in msg


def test_setup_complete_never_accepts_password(tmp_path, monkeypatch):
    """HTTP first-run creation is gone: 410 regardless of payload."""
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("dashboard.api.db.DB_PATH", tmp_path / "atlas.db", raising=False)
    from fastapi.testclient import TestClient

    from dashboard.api import db as _db
    _db.init_db()
    from dashboard.api.main import app
    client = TestClient(app)
    r = client.post("/api/setup/complete", json={"password": "pw-Long-Enough-1"})
    assert r.status_code == 410, r.text
    # And no admin was created by the attempt.
    from dashboard.api import security
    assert security.admin_exists() is False
    # Old token-era payload shape is equally refused.
    r = client.post("/api/setup/complete", json={"password": "pw-Long-Enough-1", "token": "x"})
    assert r.status_code == 410


def test_password_minimum_length_policy():
    from dashboard.api.security import password_strength_ok
    assert password_strength_ok("")[0] is False
    assert password_strength_ok("short")[0] is False
    assert password_strength_ok("pw-Long-Enough-1")[0] is True
