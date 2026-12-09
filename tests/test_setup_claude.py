"""Tests for `atlas setup claude`.

Covers detection, install (declined/accepted/failure), config generation with
full preservation, idempotency, malformed-config safety, proxy health, and the
npm/github data-dir-independent path resolution. All filesystem work happens in
temp dirs — the real ~/.claude is never touched.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_setup_claude.py -v
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from harness import core  # noqa: E402
from harness.claude import ClaudeAdapter, ATLAS_DUMMY_KEY  # noqa: E402


def ATLAS_BASE_URL() -> str:
    # The adapter resolves the base URL at call time via
    # core.get_atlas_base_url() (env LISTEN_PORT -> .env -> proxy.config
    # -> 8788), so the test must resolve it the same way.
    return core.get_atlas_base_url()


class _FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _yes(_p): return True
def _no(_p): return False


@pytest.fixture
def claude_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    return tmp_path


def _write_settings(home, data):
    (home / "settings.json").write_text(json.dumps(data, indent=2))


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------
class TestDetect:
    def test_detects_binary_on_path(self, claude_home, monkeypatch):
        monkeypatch.setattr("harness.claude.shutil.which", lambda n: "/usr/bin/claude")
        monkeypatch.setattr(subprocess, "run",
                            lambda *a, **k: _FakeCompleted(0, stdout="2.1.332 (Claude Code)"))
        installed, msg = ClaudeAdapter().detect()
        assert installed is True
        assert "2.1.332" in msg

    def test_missing_everywhere(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "nope"))
        monkeypatch.setattr("harness.claude.shutil.which", lambda n: None)
        installed, msg = ClaudeAdapter().detect()
        assert installed is False


# ---------------------------------------------------------------------------
# Install declined / accepted / failure
# ---------------------------------------------------------------------------
class TestInstall:
    def test_declined_makes_no_changes(self, claude_home, monkeypatch):
        a = ClaudeAdapter()
        monkeypatch.setattr(core, "_load_adapter", lambda h: a)
        monkeypatch.setattr(core, "_confirm", _no)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(a, "detect", lambda: (False, "not found"))
        called = {"x": False}
        monkeypatch.setattr(a, "install", lambda: called.__setitem__("x", True) or (True, "ok"))
        rc = core.dispatch(["claude"])
        assert rc == 0
        assert called["x"] is False

    def test_install_failure_aborts(self, claude_home, monkeypatch):
        a = ClaudeAdapter()
        monkeypatch.setattr(core, "_load_adapter", lambda h: a)
        monkeypatch.setattr(core, "_confirm", _yes)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(a, "detect", lambda: (False, "not found"))
        monkeypatch.setattr(a, "install", lambda: (False, "npm exited 1"))
        rc = core.dispatch(["claude"])
        assert rc == 1

    def test_installer_nonzero_returns_failure(self, claude_home, monkeypatch):
        a = ClaudeAdapter()
        monkeypatch.setattr("harness.claude.shutil.which", lambda n: None)
        monkeypatch.setattr(a, "_pick_install_method", lambda: ("npm", ["npm", "i", "-g", "x"]))
        monkeypatch.setattr(subprocess, "run", lambda *x, **k: _FakeCompleted(1, stderr="boom"))
        ok, msg = a.install()
        assert ok is False
        assert "boom" in msg or "exited 1" in msg

    def test_install_does_not_clobber_existing(self, claude_home, monkeypatch):
        a = ClaudeAdapter()
        monkeypatch.setattr("harness.claude.shutil.which", lambda n: "/usr/bin/claude")
        monkeypatch.setattr(subprocess, "run",
                            lambda *x, **k: (_ for _ in ()).throw(AssertionError("must not run")))
        ok, msg = a.install()
        assert ok is True


# ---------------------------------------------------------------------------
# Config generation + preservation
# ---------------------------------------------------------------------------
class TestConfigGeneration:
    def test_no_config_creates_minimal(self, claude_home):
        res = ClaudeAdapter().inspect_and_plan()
        assert len(res.changes) == 1
        data = json.loads(res.changes[0].new_content)
        assert data == {"env": {"ANTHROPIC_BASE_URL": ATLAS_BASE_URL(),
                                "ANTHROPIC_AUTH_TOKEN": ATLAS_DUMMY_KEY}}

    def test_preserves_unrelated_settings(self, claude_home):
        existing = {
            "permissions": {"allow": ["Bash(ls)"]},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]},
            "enabledPlugins": {"foo": True},
            "model": "claude-opus-5",
            "availableModels": ["claude-opus-5"],
            "env": {"KEEP": "me"},
        }
        _write_settings(claude_home, existing)
        res = ClaudeAdapter().inspect_and_plan()
        out = json.loads(res.changes[0].new_content)
        for k in ("permissions", "hooks", "enabledPlugins", "model", "availableModels"):
            assert out[k] == existing[k], f"{k} not preserved"
        assert out["env"]["KEEP"] == "me"
        assert out["env"]["ANTHROPIC_BASE_URL"] == ATLAS_BASE_URL()

    def test_env_key_order_and_no_dupes(self, claude_home):
        _write_settings(claude_home, {"env": {"ANTHROPIC_BASE_URL": "http://old:1"}})
        res = ClaudeAdapter().inspect_and_plan()
        out = json.loads(res.changes[0].new_content)
        assert out["env"]["ANTHROPIC_BASE_URL"] == ATLAS_BASE_URL()
        # No duplicate keys possible in a dict; count of the key is 1.
        assert res.changes[0].new_content.count('"ANTHROPIC_BASE_URL"') == 1

    def test_idempotent_rerun(self, claude_home):
        from harness.core import _atomic_write
        a = ClaudeAdapter()
        for c in a.inspect_and_plan().changes:
            _atomic_write(c.path, c.new_content, c.mode)
        res2 = ClaudeAdapter().inspect_and_plan()
        assert len(res2.changes) == 0

    def test_malformed_json_aborts(self, claude_home):
        (claude_home / "settings.json").write_text("{ not json ")
        with pytest.raises(core.SetupError):
            ClaudeAdapter().inspect_and_plan()

    def test_env_not_object_aborts(self, claude_home):
        _write_settings(claude_home, {"env": "not-an-object"})
        with pytest.raises(core.SetupError):
            ClaudeAdapter().inspect_and_plan()

    def test_resulting_json_parses(self, claude_home):
        _write_settings(claude_home, {"model": "x", "permissions": {"allow": []}})
        res = ClaudeAdapter().inspect_and_plan()
        parsed = json.loads(res.changes[0].new_content)
        assert parsed["model"] == "x"
        assert parsed["env"]["ANTHROPIC_AUTH_TOKEN"] == ATLAS_DUMMY_KEY


# ---------------------------------------------------------------------------
# Proxy health
# ---------------------------------------------------------------------------
class TestProxyHealth:
    def test_check_proxy_returns_tuple(self, claude_home, monkeypatch):
        ok, msg = ClaudeAdapter().check_proxy()
        assert isinstance(ok, bool)
        assert isinstance(msg, str)


# ---------------------------------------------------------------------------
# Method selection (cross-platform)
# ---------------------------------------------------------------------------
class TestPickInstallMethod:
    def test_linux_prefers_native(self, monkeypatch):
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.claude.shutil.which",
                            lambda n: "/usr/bin/" + n if n in ("curl", "bash", "npm") else None)
        label, cmd = ClaudeAdapter()._pick_install_method()
        assert "native" in label

    def test_macos_has_option(self, monkeypatch):
        monkeypatch.setattr("platform.system", lambda: "Darwin")
        monkeypatch.setattr("harness.claude.shutil.which",
                            lambda n: "/opt/homebrew/bin/brew" if n == "brew" else None)
        method = ClaudeAdapter()._pick_install_method()
        assert method is not None

    def test_none_available(self, monkeypatch):
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.claude.shutil.which", lambda n: None)
        assert ClaudeAdapter()._pick_install_method() is None