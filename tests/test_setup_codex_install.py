"""Tests for the Codex adapter installation flow in `atlas setup codex`.

Covers the four required behaviours:
  1. Successful installation (binary appears after install).
  2. Declined installation (user says no → no install attempted).
  3. Installation failure (installer exits non-zero → reported, no crash).
  4. Existing-install detection (never re-installs / clobbers).

All subprocess / PATH interactions are monkeypatched — no real installs run.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_setup_codex_install.py -v
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "atlas" / "bin"))

from harness import core  # noqa: E402
from harness.codex import CodexAdapter  # noqa: E402


class _FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _no_confirm(_prompt):
    return False


def _yes_confirm(_prompt):
    return True


# ---------------------------------------------------------------------------
# 1. Successful installation
# ---------------------------------------------------------------------------
class TestSuccessfulInstall:
    def test_install_runs_npm_then_detects_binary(self, monkeypatch):
        """After a successful install the binary is on PATH and install() says ok."""
        adapter = CodexAdapter()
        # Not present initially.
        monkeypatch.setattr(core.shutil, "which", lambda name: None)
        # After install, codex is available.
        state = {"installed": False}

        def fake_which(name):
            if name == "codex":
                return "/usr/bin/codex" if state["installed"] else None
            return None

        monkeypatch.setattr("harness.codex.shutil.which", fake_which)

        def fake_run(cmd, **kw):
            state["installed"] = True  # simulate the install succeeding
            return _FakeCompleted(0, stdout="installed")

        monkeypatch.setattr(subprocess, "run", fake_run)
        # Force a known method so we don't depend on the host.
        monkeypatch.setattr(adapter, "_install_methods",
                            lambda: [("npm", ["npm", "install", "-g", "@openai/codex"])])

        ok, msg = adapter.install()
        assert ok is True
        assert state["installed"] is True

    def test_dispatch_continues_to_config_after_install(self, monkeypatch):
        """A full dispatch: not installed → approve install → install → configure."""
        adapter = CodexAdapter()
        state = {"installed": False, "planned": False}

        monkeypatch.setattr(core, "_load_adapter", lambda h: adapter)
        monkeypatch.setattr(core, "_confirm", _yes_confirm)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)

        def fake_detect():
            if state["installed"]:
                return True, "found /usr/bin/codex"
            return False, "not found"

        monkeypatch.setattr(adapter, "detect", fake_detect)
        monkeypatch.setattr(adapter, "install",
                            lambda: (state.__setitem__("installed", True) or (True, "ok")))

        # After install, inspect_and_plan returns a change to apply.
        def fake_plan():
            state["planned"] = True
            import tempfile
            d = Path(tempfile.mkdtemp())
            f = d / "config.toml"
            f.write_text("model = \"x\"\n")
            return core.AdapterResult(
                changes=[core.FileChange(path=f, original_content="model = \"x\"\n",
                                         new_content="model_provider = \"atlas\"\n", mode=0o600)],
                summary=["edit config"],
                verify_hint="codex doctor",
            )

        monkeypatch.setattr(adapter, "inspect_and_plan", fake_plan)
        monkeypatch.setattr(adapter, "verify", lambda: (True, "ok"))

        rc = core.dispatch(["codex"])
        assert rc == 0
        assert state["installed"] is True
        assert state["planned"] is True


# ---------------------------------------------------------------------------
# 2. Declined installation
# ---------------------------------------------------------------------------
class TestDeclinedInstall:
    def test_declining_install_makes_no_changes(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr(core, "_load_adapter", lambda h: adapter)
        monkeypatch.setattr(core, "_confirm", _no_confirm)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(adapter, "detect", lambda: (False, "not found"))

        called = {"install": False}
        monkeypatch.setattr(adapter, "install",
                            lambda: called.__setitem__("install", True) or (True, "ok"))

        rc = core.dispatch(["codex"])
        assert rc == 0
        assert called["install"] is False  # install never attempted


# ---------------------------------------------------------------------------
# 3. Installation failure
# ---------------------------------------------------------------------------
class TestInstallFailure:
    def test_install_failure_is_reported_and_aborts(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr(core, "_load_adapter", lambda h: adapter)
        monkeypatch.setattr(core, "_confirm", _yes_confirm)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(adapter, "detect", lambda: (False, "not found"))
        monkeypatch.setattr(adapter, "install", lambda: (False, "npm exited 1: boom"))

        planned = {"x": False}
        monkeypatch.setattr(adapter, "inspect_and_plan",
                            lambda: planned.__setitem__("x", True))

        rc = core.dispatch(["codex"])
        assert rc == 1
        assert planned["x"] is False  # never reached configuration

    def test_installer_nonzero_exit_returns_failure(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr("harness.codex.shutil.which", lambda name: None)
        monkeypatch.setattr(adapter, "_install_methods",
                            lambda: [("npm", ["npm", "install", "-g", "@openai/codex"])])
        monkeypatch.setattr(subprocess, "run",
                            lambda cmd, **kw: _FakeCompleted(1, stderr="EACCES: permission denied"))

        ok, msg = adapter.install()
        assert ok is False
        assert "EACCES" in msg or "exited 1" in msg

    def test_no_install_method_returns_failure(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr("harness.codex.shutil.which", lambda name: None)
        monkeypatch.setattr(adapter, "_install_methods", lambda: [])
        ok, msg = adapter.install()
        assert ok is False
        assert "manually" in msg.lower()


# ---------------------------------------------------------------------------
# 4. Existing-install detection
# ---------------------------------------------------------------------------
class TestExistingInstall:
    def test_install_does_not_clobber_existing_binary(self, monkeypatch):
        """If codex is already on PATH, install() is a no-op success."""
        adapter = CodexAdapter()
        monkeypatch.setattr("harness.codex.shutil.which", lambda name: "/usr/bin/codex")

        def boom(*a, **k):
            raise AssertionError("installer must not run when codex exists")

        monkeypatch.setattr(subprocess, "run", boom)
        ok, msg = adapter.install()
        assert ok is True
        assert "already present" in msg.lower()

    def test_detect_finds_existing_install(self, monkeypatch):
        """detect() reports an existing install without trying to install."""
        adapter = CodexAdapter()
        monkeypatch.setattr("harness.codex.shutil.which", lambda name: "/usr/bin/codex")
        monkeypatch.setattr(subprocess, "run",
                            lambda cmd, **kw: _FakeCompleted(0, stdout="codex-cli 0.172.0"))
        installed, msg = adapter.detect()
        assert installed is True
        assert "0.172.0" in msg


# ---------------------------------------------------------------------------
# Method selection (cross-platform)
# ---------------------------------------------------------------------------
class TestInstallMethods:
    def test_npm_is_primary_all_platforms(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.codex.shutil.which",
                            lambda n: "/usr/bin/npm" if n == "npm" else None)
        methods = adapter._install_methods()
        assert methods[0][0] == "npm install -g @openai/codex"
        assert "@openai/codex" in methods[0][1]

    def test_posix_falls_back_to_curl_script(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.codex.shutil.which",
                            lambda n: "/usr/bin/curl" if n == "curl"
                            else "/usr/bin/bash" if n == "bash" else None)
        methods = adapter._install_methods()
        script = next(m[1] for m in methods if "install.sh" in " ".join(m[1]))
        assert "chatgpt.com/codex/install.sh" in " ".join(script)

    def test_windows_falls_back_to_powershell(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr("platform.system", lambda: "Windows")
        monkeypatch.setattr("harness.codex.shutil.which",
                            lambda n: "C:/Windows/powershell.exe" if n == "powershell" else None)
        methods = adapter._install_methods()
        ps = next(m[1] for m in methods if "install.ps1" in " ".join(m[1]))
        assert "chatgpt.com/codex/install.ps1" in " ".join(ps)

    def test_none_available_returns_empty(self, monkeypatch):
        adapter = CodexAdapter()
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.codex.shutil.which", lambda n: None)
        assert adapter._install_methods() == []

    def test_install_env_sets_non_interactive(self):
        env = CodexAdapter._install_env()
        assert env["CODEX_NON_INTERACTIVE"] == "1"

    def test_falls_back_when_npm_fails(self, monkeypatch):
        """npm exits non-zero → the curl script fallback is tried and succeeds."""
        adapter = CodexAdapter()
        state = {"installed": False}
        monkeypatch.setattr("harness.codex.shutil.which",
                            lambda n: "/usr/bin/npm" if n == "npm"
                            else "/usr/bin/curl" if n == "curl"
                            else "/usr/bin/bash" if n == "bash"
                            else "/usr/bin/codex" if n == "codex" and state["installed"]
                            else None)
        monkeypatch.setattr(adapter, "_install_methods",
                            lambda: [("npm", ["npm", "install", "-g", "@openai/codex"]),
                                     ("source installer", ["bash", "-c", "curl … | bash"])])

        def fake_run(cmd, **kw):
            if cmd[0] == "npm":
                return _FakeCompleted(1, stderr="npm failed")
            state["installed"] = True  # script install works
            return _FakeCompleted(0)

        monkeypatch.setattr(subprocess, "run", fake_run)
        ok, msg = adapter.install()
        assert ok is True