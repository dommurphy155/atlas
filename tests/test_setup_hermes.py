"""Tests for `atlas setup hermes`.

All filesystem work in temp dirs (HERMES_HOME) — the real ~/.hermes is never
touched, no Hermes service is contacted. Verifies the literal-key requirement
(no env var, no key_env, .env untouched), preservation, idempotency, malformed
safety, proxy health, and install method selection.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_setup_hermes.py -v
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
from harness.hermes import (  # noqa: E402
    HermesAdapter, ATLAS_LOCAL_KEY, _openai_base, _DEFAULT_MODEL,
)


def _OPENAI_BASE() -> str:
    # The adapter computes the OpenAI base at call time; resolve it the
    # same way so port changes are tracked.
    return _openai_base()


class _FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _yes(_p): return True
def _no(_p): return False


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _write(home, text):
    (home / "config.yaml").write_text(text)


# ---------------------------------------------------------------------------
# Detection / install
# ---------------------------------------------------------------------------
class TestDetect:
    def test_detects_binary(self, hermes_home, monkeypatch):
        monkeypatch.setattr("harness.hermes.shutil.which", lambda n: "/usr/bin/hermes")
        monkeypatch.setattr(subprocess, "run",
                            lambda *a, **k: _FakeCompleted(0, stdout="Hermes Agent v0.23.4"))
        ok, msg = HermesAdapter().detect()
        assert ok and "0.23.4" in msg

    def test_missing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "nope"))
        monkeypatch.setattr("harness.hermes.shutil.which", lambda n: None)
        ok, _ = HermesAdapter().detect()
        assert ok is False


class TestInstall:
    def test_declined(self, hermes_home, monkeypatch):
        a = HermesAdapter()
        monkeypatch.setattr(core, "_load_adapter", lambda h: a)
        monkeypatch.setattr(core, "_confirm", _no)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(a, "detect", lambda: (False, "no"))
        called = {"x": False}
        monkeypatch.setattr(a, "install", lambda: called.__setitem__("x", True) or (True, "ok"))
        assert core.dispatch(["hermes"]) == 0
        assert called["x"] is False

    def test_failure_aborts(self, hermes_home, monkeypatch):
        a = HermesAdapter()
        monkeypatch.setattr(core, "_load_adapter", lambda h: a)
        monkeypatch.setattr(core, "_confirm", _yes)
        monkeypatch.setattr(core, "_install_signal_handlers", lambda: None)
        monkeypatch.setattr(a, "detect", lambda: (False, "no"))
        monkeypatch.setattr(a, "install", lambda: (False, "installer exited 1"))
        assert core.dispatch(["hermes"]) == 1

    def test_no_clobber_existing(self, hermes_home, monkeypatch):
        a = HermesAdapter()
        monkeypatch.setattr("harness.hermes.shutil.which", lambda n: "/usr/bin/hermes")
        monkeypatch.setattr(subprocess, "run",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("no run")))
        ok, _ = a.install()
        assert ok is True

    def test_install_completes_when_binary_appears(self, hermes_home, monkeypatch):
        """Installer must be detected as finished by the binary appearing, not
        by a pipe EOF (which a detached daemon can hold open forever)."""
        a = HermesAdapter()
        state = {"installed": False}
        monkeypatch.setattr("harness.hermes.shutil.which",
                            lambda n: "/usr/bin/hermes" if state["installed"] else None)
        monkeypatch.setattr(a, "_pick_install_method",
                            lambda: ("source installer", ["bash", "-c", "true"]))

        class _Proc:
            def wait(self, timeout=None):
                state["installed"] = True  # binary appears as the script finishes
                return 0
            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _Proc())
        ok, msg = a.install()
        assert ok is True

    def test_install_detaches_from_tty(self, hermes_home, monkeypatch):
        """Popen must use start_new_session=True so the installer can never be
        suspended by a stray SIGTSTP (the overnight-hang cause)."""
        a = HermesAdapter()
        captured = {}

        class _Proc:
            def wait(self, timeout=None):
                return 0
            def kill(self):
                pass

        def fake_popen(cmd, **kwargs):
            captured.update(kwargs)
            return _Proc()

        state = {"installed": False}
        monkeypatch.setattr("harness.hermes.shutil.which",
                            lambda n: "/usr/bin/hermes" if state["installed"] else None)
        monkeypatch.setattr(a, "_pick_install_method",
                            lambda: ("source installer", ["bash", "-c", "true"]))

        class _Proc:
            def wait(self, timeout=None):
                state["installed"] = True
                return 0
            def kill(self):
                pass

        def fake_popen(cmd, **kwargs):
            captured.update(kwargs)
            return _Proc()

        monkeypatch.setattr(subprocess, "Popen", fake_popen)
        a.install()
        assert captured.get("start_new_session") is True
        assert captured.get("stdin") == subprocess.DEVNULL

    def test_install_nonzero_exit_is_failure(self, hermes_home, monkeypatch):
        a = HermesAdapter()
        monkeypatch.setattr("harness.hermes.shutil.which", lambda n: None)
        monkeypatch.setattr(a, "_pick_install_method",
                            lambda: ("source installer", ["bash", "-c", "false"]))

        class _Proc:
            def wait(self, timeout=None):
                return 1
            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _Proc())
        ok, msg = a.install()
        assert ok is False
        assert "exited 1" in msg


# ---------------------------------------------------------------------------
# Config generation / preservation / literal key
# ---------------------------------------------------------------------------
class TestConfig:
    def test_no_config_creates_block(self, hermes_home):
        res = HermesAdapter().inspect_and_plan()
        out = res.changes[0].new_content
        assert "provider: custom" in out
        assert f"base_url: {_OPENAI_BASE()}" in out
        assert f"api_key: {ATLAS_LOCAL_KEY}" in out
        assert f"default: {_DEFAULT_MODEL}" in out

    def test_literal_key_no_env_indirection(self, hermes_home):
        _write(hermes_home, "model:\n  default: x\n  provider: openrouter\n")
        res = HermesAdapter().inspect_and_plan()
        out = res.changes[0].new_content
        assert f"api_key: {ATLAS_LOCAL_KEY}" in out
        # No env-var reference, no key_env for the model block.
        assert "${" not in out
        assert "key_env" not in out

    def test_preserves_unrelated(self, hermes_home):
        existing = (
            "model:\n  default: claude-opus-5\n  provider: openrouter\n"
            "  base_url: https://openrouter.ai/api/v1\n  api_key: sk-real\n"
            "  context_length: 300000\n"
            "agent:\n  max_turns: 150\n  personalities:\n    surfer: chill\n"
            "custom_providers:\n  - name: Other\n    base_url: https://o/v1\n    key_env: OTHER\n"
            "tools:\n  browser: true\n"
        )
        _write(hermes_home, existing)
        out = HermesAdapter().inspect_and_plan().changes[0].new_content
        assert "max_turns: 150" in out
        assert "surfer: chill" in out
        assert "name: Other" in out and "key_env: OTHER" in out
        assert "browser: true" in out
        assert "context_length: 300000" in out
        assert "sk-real" not in out

    def test_preserves_user_model_choice(self, hermes_home):
        _write(hermes_home, "model:\n  default: my-fav-model\n  provider: openrouter\n")
        out = HermesAdapter().inspect_and_plan().changes[0].new_content
        assert "default: my-fav-model" in out

    def test_idempotent(self, hermes_home):
        from harness.core import _atomic_write
        _write(hermes_home, "model:\n  default: x\n  provider: openrouter\n")
        r = HermesAdapter().inspect_and_plan()
        for c in r.changes:
            _atomic_write(c.path, c.new_content, c.mode)
        assert len(HermesAdapter().inspect_and_plan().changes) == 0

    def test_malformed_yaml_reported_not_destroyed(self, hermes_home):
        # A tab-indented / structurally broken file: our line editor must not
        # crash; it either patches the model block or leaves the file intact.
        bad = "model:\n\tdefault: x\n  provider: openrouter\n"
        _write(hermes_home, bad)
        res = HermesAdapter().inspect_and_plan()  # must not raise
        # Original content preserved as the base (no data loss).
        assert "default: x" in res.changes[0].new_content or res.changes == []

    def test_resulting_yaml_parses(self, hermes_home):
        import yaml
        _write(hermes_home, "model:\n  default: x\n  provider: openrouter\nagent:\n  max_turns: 5\n")
        out = HermesAdapter().inspect_and_plan().changes[0].new_content
        parsed = yaml.safe_load(out)
        assert parsed["model"]["provider"] == "custom"
        assert parsed["model"]["api_key"] == ATLAS_LOCAL_KEY
        assert parsed["agent"]["max_turns"] == 5


# ---------------------------------------------------------------------------
# Proxy health + no .env / env mutation
# ---------------------------------------------------------------------------
class TestProxyAndEnv:
    def test_check_proxy_tuple(self, hermes_home):
        ok, msg = HermesAdapter().check_proxy()
        assert isinstance(ok, bool) and isinstance(msg, str)

    def test_no_dotenv_written(self, hermes_home):
        _write(hermes_home, "model:\n  default: x\n  provider: openrouter\n")
        HermesAdapter().inspect_and_plan()
        # The adapter must not create/modify .env.
        assert not (hermes_home / ".env").exists()

    def test_no_env_notes(self, hermes_home):
        _write(hermes_home, "model:\n  default: x\n  provider: openrouter\n")
        res = HermesAdapter().inspect_and_plan()
        assert res.env_notes == []


class TestPickInstall:
    def test_posix_native(self, monkeypatch):
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.hermes.shutil.which",
                            lambda n: "/usr/bin/" + n if n in ("curl", "bash") else None)
        m = HermesAdapter()._pick_install_method()
        assert m and "source installer" in m[0]

    def test_posix_is_non_interactive(self, monkeypatch):
        """The install command must pass --non-interactive so it never blocks
        on the interactive setup menu."""
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.hermes.shutil.which",
                            lambda n: "/usr/bin/" + n if n in ("curl", "bash") else None)
        _label, cmd = HermesAdapter()._pick_install_method()
        joined = " ".join(cmd)
        assert "--non-interactive" in joined
        assert "bash -s --" in joined

    def test_windows_is_non_interactive(self, monkeypatch):
        """The PowerShell installer must pass -NonInteractive so it never blocks
        on the interactive setup stages."""
        monkeypatch.setattr("platform.system", lambda: "Windows")
        monkeypatch.setattr("harness.hermes.shutil.which",
                            lambda n: "C:/Windows/powershell.exe" if n == "powershell" else None)
        _label, cmd = HermesAdapter()._pick_install_method()
        assert "-NonInteractive" in cmd

    def test_none(self, monkeypatch):
        monkeypatch.setattr("platform.system", lambda: "Linux")
        monkeypatch.setattr("harness.hermes.shutil.which", lambda n: None)
        assert HermesAdapter()._pick_install_method() is None