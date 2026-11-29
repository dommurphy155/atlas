"""Tests for `atlas update` — incremental, data-preserving self-update.

Covers both installation methods plus already-up-to-date, success and failure.
All git/npm/subprocess interactions are faked — no real network or repo mutation.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_updater.py -v
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from updater import (  # noqa: E402
    UpdateError,
    UpdateResult,
    detect_method,
    run_update,
    update_github,
    update_npm,
)


class _FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture
def git_repo(tmp_path):
    """A fake git checkout: has .git/ and a proxy package."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "proxy").mkdir()
    (tmp_path / "proxy" / "main.py").write_text("# app\n")
    return tmp_path


# ---------------------------------------------------------------------------
# Method detection
# ---------------------------------------------------------------------------
class TestDetectMethod:
    def test_npm_env_marker(self, git_repo, monkeypatch):
        monkeypatch.setenv("ATLAS_NPM_INSTALL", "1")
        assert detect_method(git_repo) == "npm"

    def test_github_default(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        assert detect_method(git_repo) == "github"


# ---------------------------------------------------------------------------
# Already up to date
# ---------------------------------------------------------------------------
class TestAlreadyUpToDate:
    def test_github_no_update_when_pull_is_noop(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater._local_sha", lambda r: "abc123")
        monkeypatch.setattr("updater.current_version", lambda r: "1.0.0")
        # git pull returns 0 but HEAD is unchanged → no update.
        monkeypatch.setattr("updater._git", lambda *a, **k: _FakeCompleted(0))
        result = update_github(git_repo)
        assert result.updated is False
        assert "up to date" in result.message.lower()

    def test_run_update_reports_uptodate_cleanly(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater.update_github",
                            lambda r: UpdateResult("github", "1.0.0", "1.0.0", False,
                                                   "already up to date"))
        assert run_update(git_repo) == 0


# ---------------------------------------------------------------------------
# Successful update
# ---------------------------------------------------------------------------
class TestSuccessfulUpdate:
    def test_github_pull_applies(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        state = {"pulled": False}

        def fake_local(r):
            return "newsha" if state["pulled"] else "oldsha"

        monkeypatch.setattr("updater._local_sha", fake_local)
        versions = iter(["1.0.0", "1.0.1"])
        monkeypatch.setattr("updater.current_version", lambda r: next(versions))

        def fake_git(*a, **k):
            state["pulled"] = True
            return _FakeCompleted(0)

        monkeypatch.setattr("updater._git", fake_git)
        monkeypatch.setattr("updater.verify", lambda r: (True, "ok"))

        result = update_github(git_repo)
        assert result.updated is True
        assert state["pulled"] is True

    def test_run_update_success_path(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater.update_github",
                            lambda r: UpdateResult("github", "1.0.0", "1.0.1", True, "ok"))
        monkeypatch.setattr("updater.verify", lambda r: (True, "ok"))
        assert run_update(git_repo) == 0


# ---------------------------------------------------------------------------
# Failed update — tree must be left intact
# ---------------------------------------------------------------------------
class TestFailedUpdate:
    def test_pull_failure_is_safe(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater._local_sha", lambda r: "oldsha")
        monkeypatch.setattr("updater.current_version", lambda r: "1.0.0")
        monkeypatch.setattr("updater._git",
                            lambda *a, **k: _FakeCompleted(1, stderr="divergent branches"))
        with pytest.raises(UpdateError) as ei:
            update_github(git_repo)
        assert "pull" in str(ei.value).lower() or "diverg" in str(ei.value).lower()

    def test_run_update_handles_failure(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)

        def boom(r):
            raise UpdateError("network down")

        monkeypatch.setattr("updater.update_github", boom)
        assert run_update(git_repo) == 1

    def test_verification_failure_returns_nonzero(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater.update_github",
                            lambda r: UpdateResult("github", "1.0.0", "1.0.1", True, "ok"))
        monkeypatch.setattr("updater.verify", lambda r: (False, "import failed"))
        assert run_update(git_repo) == 1

    def test_github_not_a_checkout(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        with pytest.raises(UpdateError):
            update_github(tmp_path)


# ---------------------------------------------------------------------------
# npm method — refresh global package + apply locally
# ---------------------------------------------------------------------------
class TestNpmUpdate:
    def test_npm_refreshes_then_applies(self, git_repo, monkeypatch):
        monkeypatch.setenv("ATLAS_NPM_INSTALL", "1")
        monkeypatch.setattr("updater.shutil.which",
                            lambda n: "/usr/bin/npm" if n == "npm"
                            else "/usr/bin/atlas" if n == "atlas" else None)
        state = {"version": "0.1.6"}
        monkeypatch.setattr("updater._npm_active_version", lambda: state["version"])
        monkeypatch.setattr("updater._npm_registry_version", lambda npm: "0.1.7")

        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            # The local `atlas update` step bumps the active version.
            if cmd[:2] == ["/usr/bin/atlas", "update"]:
                state["version"] = "0.1.7"
            return _FakeCompleted(0)

        monkeypatch.setattr("updater._run", fake_run)
        result = update_npm(git_repo)
        assert result.updated is True
        assert result.latest == "0.1.7"
        # Step 1: npm install -g; Step 2: atlas update.
        assert any("install" in " ".join(c) for c in calls)
        assert any(c[:2] == ["/usr/bin/atlas", "update"] for c in calls)

    def test_npm_already_latest(self, git_repo, monkeypatch):
        monkeypatch.setenv("ATLAS_NPM_INSTALL", "1")
        monkeypatch.setattr("updater.shutil.which",
                            lambda n: "/usr/bin/npm" if n == "npm"
                            else "/usr/bin/atlas" if n == "atlas" else None)
        monkeypatch.setattr("updater._npm_active_version", lambda: "0.1.7")
        monkeypatch.setattr("updater._npm_registry_version", lambda npm: "0.1.7")
        monkeypatch.setattr("updater._run", lambda cmd, **kw: _FakeCompleted(0))
        result = update_npm(git_repo)
        assert result.updated is False

    def test_npm_missing_binary(self, git_repo, monkeypatch):
        monkeypatch.setenv("ATLAS_NPM_INSTALL", "1")
        monkeypatch.setattr("updater.shutil.which", lambda n: None)
        with pytest.raises(UpdateError):
            update_npm(git_repo)

    def test_npm_install_failure(self, git_repo, monkeypatch):
        monkeypatch.setenv("ATLAS_NPM_INSTALL", "1")
        monkeypatch.setattr("updater.shutil.which",
                            lambda n: "/usr/bin/npm" if n == "npm" else None)
        monkeypatch.setattr("updater._npm_active_version", lambda: "0.1.6")
        monkeypatch.setattr("updater._run",
                            lambda cmd, **kw: _FakeCompleted(1, stderr="E404 not found"))
        with pytest.raises(UpdateError):
            update_npm(git_repo)