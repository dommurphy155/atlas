"""Tests for `atlas update` — incremental, data-preserving self-update.

Covers both installation methods plus already-up-to-date, success and failure.
All git/subprocess interactions are faked — no real network or repo mutation.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_updater.py -v
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "atlas" / "bin"))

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
        # No ~/.atlas runtime.json in this fake, repo has .git → github.
        assert detect_method(git_repo) == "github"


# ---------------------------------------------------------------------------
# Already up to date
# ---------------------------------------------------------------------------
class TestAlreadyUpToDate:
    def test_github_no_update_when_shas_match(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater._local_sha", lambda r: "abc123")
        monkeypatch.setattr("updater._github_latest_sha", lambda r: "abc123")
        monkeypatch.setattr("updater.current_version", lambda r: "1.0.0")

        result = update_github(git_repo)
        assert result.updated is False
        assert "up to date" in result.message.lower()

    def test_run_update_reports_uptodate_cleanly(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater.update_github",
                            lambda r: UpdateResult("github", "1.0.0", "1.0.0", False,
                                                   "already up to date"))
        rc = run_update(git_repo)
        assert rc == 0


# ---------------------------------------------------------------------------
# Successful update
# ---------------------------------------------------------------------------
class TestSuccessfulUpdate:
    def test_github_fast_forward_applies(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        state = {"merged": False}

        monkeypatch.setattr("updater._local_sha",
                            lambda r: "newsha" if state["merged"] else "oldsha")
        monkeypatch.setattr("updater._github_latest_sha", lambda r: "newsha")
        monkeypatch.setattr("updater.current_version", lambda r: "1.0.0")

        def fake_merge(*a, **k):
            state["merged"] = True
            return _FakeCompleted(0)

        # _github_latest_sha calls _git for fetch/rev-parse; route _git here.
        monkeypatch.setattr("updater._git", fake_merge)
        # current_version after update reads git describe → bump it.
        versions = iter(["1.0.0", "1.0.1"])
        monkeypatch.setattr("updater.current_version", lambda r: next(versions))
        monkeypatch.setattr("updater.verify", lambda r: (True, "ok"))

        result = update_github(git_repo)
        assert result.updated is True
        assert state["merged"] is True

    def test_run_update_success_path(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater.update_github",
                            lambda r: UpdateResult("github", "1.0.0", "1.0.1", True, "ok"))
        monkeypatch.setattr("updater.verify", lambda r: (True, "ok"))
        rc = run_update(git_repo)
        assert rc == 0


# ---------------------------------------------------------------------------
# Failed update — tree must be left intact
# ---------------------------------------------------------------------------
class TestFailedUpdate:
    def test_diverged_ff_only_is_safe_failure(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater._local_sha", lambda r: "oldsha")
        monkeypatch.setattr("updater._github_latest_sha", lambda r: "newsha")
        monkeypatch.setattr("updater.current_version", lambda r: "1.0.0")
        monkeypatch.setattr("updater._git",
                            lambda *a, **k: _FakeCompleted(1, stderr="divergent branches"))
        with pytest.raises(UpdateError) as ei:
            update_github(git_repo)
        assert "fast-forward" in str(ei.value).lower() or "diverg" in str(ei.value).lower()

    def test_fetch_failure_raises(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater._git",
                            lambda *a, **k: _FakeCompleted(1, stderr="network down"))
        with pytest.raises(UpdateError):
            update_github(git_repo)

    def test_run_update_handles_failure(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        def boom(r):
            raise UpdateError("network down")
        monkeypatch.setattr("updater.update_github", boom)
        rc = run_update(git_repo)
        assert rc == 1

    def test_verification_failure_returns_nonzero(self, git_repo, monkeypatch):
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        monkeypatch.setattr("updater.update_github",
                            lambda r: UpdateResult("github", "1.0.0", "1.0.1", True, "ok"))
        monkeypatch.setattr("updater.verify", lambda r: (False, "import failed"))
        rc = run_update(git_repo)
        assert rc == 1


# ---------------------------------------------------------------------------
# npm method
# ---------------------------------------------------------------------------
class TestNpmUpdate:
    def test_npm_defers_to_shim(self, git_repo, monkeypatch):
        monkeypatch.setenv("ATLAS_NPM_INSTALL", "1")
        with pytest.raises(UpdateError) as ei:
            update_npm(git_repo)
        assert "npm" in str(ei.value).lower()

    def test_npm_not_a_git_checkout(self, tmp_path, monkeypatch):
        # No .git → not github; update_github must refuse.
        monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
        with pytest.raises(UpdateError):
            update_github(tmp_path)