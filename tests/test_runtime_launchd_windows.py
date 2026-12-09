"""Hermetic launchd / Windows-runtime tests (cleanup Stage 2.7).

The concrete LaunchdRuntime and WindowsRuntime had zero tests; a Windows
schtasks failure could present as a successful install. These tests mock
``_run_quiet``/subprocess so no launchctl/schtasks ever executes.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_runtime_launchd_windows.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import runtime  # noqa: E402
from runtime_pkg import launchd as _launchd_mod  # noqa: E402


def _env(**over):
    base = dict(
        os="macos", is_root=False, sudo_works=False, has_systemctl=False,
        systemd_pid1=False, has_user_systemd=False, has_loginctl=False,
        tmux_bin=None, has_nohup=True,
    )
    base.update(over)
    return runtime.RuntimeEnv(**base)


def _ok(cmd, timeout=5.0):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def _fail(cmd, timeout=5.0):
    return SimpleNamespace(returncode=1, stdout="", stderr="boom")


# ---------------------------------------------------------------------------
# launchd
# ---------------------------------------------------------------------------
class TestLaunchd:
    def _rt(self, tmp_path):
        return runtime.LaunchdRuntime(_env(), tmp_path, "atlas-proxy.service",
                                      tmp_path / "python", tmp_path / "run.log")

    def test_install_already_loaded_short_circuits(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        monkeypatch.setattr(_launchd_mod, "_run_quiet", _ok)
        ok, msg = rt.install()
        assert ok and "already loaded" in msg

    def test_install_bootstrap_success_writes_plist(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        calls = []

        def fake(cmd, timeout=5.0):
            calls.append(cmd)
            if cmd[1] == "print":
                return _fail(cmd, timeout)
            return _ok(cmd, timeout)

        monkeypatch.setattr(_launchd_mod, "_run_quiet", fake)
        monkeypatch.setattr(runtime.LaunchdRuntime, "_plist_path",
                            lambda self: tmp_path / "Library" / "com.atlas.proxy.plist")
        ok, msg = rt.install()
        assert ok, msg
        assert any("bootstrap" in c for c in calls)
        assert (tmp_path / "Library" / "com.atlas.proxy.plist").exists()

    def test_install_bootstrap_falls_back_to_load(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)

        def fake(cmd, timeout=5.0):
            if "bootstrap" in cmd:
                return _fail(cmd, timeout)
            return _ok(cmd, timeout)

        monkeypatch.setattr(_launchd_mod, "_run_quiet", fake)
        monkeypatch.setattr(runtime.LaunchdRuntime, "_plist_path",
                            lambda self: tmp_path / "p.plist")
        ok, msg = rt.install()
        assert ok, msg

    def test_install_both_fail_reports_error(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        monkeypatch.setattr(_launchd_mod, "_run_quiet", _fail)
        monkeypatch.setattr(runtime.LaunchdRuntime, "_plist_path",
                            lambda self: tmp_path / "p.plist")
        ok, msg = rt.install()
        assert not ok and "boom" in msg

    def test_start_kickstart_then_fallback(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        seq = iter([_fail(None), _ok(None), _ok(None)])
        monkeypatch.setattr(_launchd_mod, "_run_quiet", lambda cmd, timeout=5.0: next(seq))
        ok, msg = rt.start()
        assert ok

    def test_stop_bootout_then_unload_fallback(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        seq = iter([_fail(None), _ok(None)])
        monkeypatch.setattr(_launchd_mod, "_run_quiet", lambda cmd, timeout=5.0: next(seq))
        ok, _ = rt.stop()
        assert ok

    def test_status_not_loaded(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        monkeypatch.setattr(_launchd_mod, "_run_quiet", _fail)
        ok, msg = rt.status()
        assert not ok and "not loaded" in msg


# ---------------------------------------------------------------------------
# Windows (schtasks surface)
# ---------------------------------------------------------------------------
class TestWindows:
    def _rt(self, tmp_path):
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        return runtime.WindowsRuntime(_env(os="windows"), tmp_path,
                                      "atlas-proxy.service",
                                      tmp_path / "python.exe", tmp_path / "data" / "run.log")

    def test_schtasks_failure_is_surfaced_not_success(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        monkeypatch.setattr(rt, "start", lambda: (True, "proxy started"))
        fake_result = SimpleNamespace(returncode=1, stdout="", stderr="Access is denied")
        monkeypatch.setattr("subprocess.run", lambda *a, **k: fake_result)
        ok, msg = rt.install()
        assert ok  # proxy itself started detached...
        assert "not registered" in msg and "Access is denied" in msg  # ...but autostart failure is loud

    def test_schtasks_success_reports_registered(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        monkeypatch.setattr(rt, "start", lambda: (True, "proxy started"))
        fake_result = SimpleNamespace(returncode=0, stdout="SUCCESS", stderr="")
        monkeypatch.setattr("subprocess.run", lambda *a, **k: fake_result)
        ok, msg = rt.install()
        assert ok and "logon task registered" in msg

    def test_install_fails_when_proxy_start_fails(self, tmp_path, monkeypatch):
        rt = self._rt(tmp_path)
        monkeypatch.setattr(rt, "start", lambda: (False, "boom"))
        fake_result = SimpleNamespace(returncode=0, stdout="", stderr="")
        monkeypatch.setattr("subprocess.run", lambda *a, **k: fake_result)
        ok, msg = rt.install()
        assert not ok and "failed to start" in msg

    def test_get_runtime_windows_is_scheduled_task(self, tmp_path):
        runtime.get_runtime(tmp_path, tmp_path / "python.exe", "svc")  # host-detector smoke; builder asserted below
        # detect_env() on this Linux host is not windows; exercise the
        # builder directly instead of the host-dependent detector.
        env = _env(os="windows")
        built = runtime.build_runtime("scheduled-task", env, tmp_path,
                                      tmp_path / "python.exe", "svc")
        assert built.info.mode == "scheduled-task"
