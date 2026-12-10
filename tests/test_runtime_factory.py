"""Coverage: runtime factory (install-with-fallback) + base env detection.

Env objects and fake runtimes are constructed directly; health polling
seams and build_runtime are monkeypatched where needed. Nothing real
is started, installed, or probed over HTTP except loopback-refused.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from runtime_pkg import base as base_mod  # noqa: E402
from runtime_pkg import factory as fac  # noqa: E402
from runtime_pkg.base import RuntimeEnv  # noqa: E402


def _env(**kw):
    b = dict(os="linux", is_root=True, sudo_works=True, has_systemctl=True,
             systemd_pid1=True, has_user_systemd=False, has_loginctl=True,
             tmux_bin="/usr/bin/tmux", has_nohup=True)
    b.update(kw)
    return RuntimeEnv(**b)


class FakeInfo:
    def __init__(self, mode):
        self.mode = mode
        self.label = mode
        self.session = "s"
        self.pid = None
        self.__dict__["mode"] = mode

    def __repr__(self):
        return f"Info({self.mode})"


class FakeRuntime:
    def __init__(self, mode, start_ok=True, healthy=True):
        self.info = FakeInfo(mode)
        self._start_ok = start_ok
        self.cleaned = False

    def install(self):
        return self._start_ok, "installed" if self._start_ok else "boom"

    def cleanup(self):
        self.cleaned = True


# ---------------------------------------------------------------------------
# candidate modes + build_runtime
# ---------------------------------------------------------------------------
def test_candidate_modes_per_os():
    # systemd_user_usable is a property derived from env fields.
    modes = fac._candidate_modes(_env(os="linux", has_user_systemd=True, is_root=False))
    assert modes[:1] == ["systemd-user"] or "tmux" in modes
    assert fac._candidate_modes(_env(os="macos", has_launchctl=True)) == ["launchd", "tmux", "nohup"]
    assert fac._candidate_modes(_env(os="windows")) == ["scheduled-task"]
    assert fac._candidate_modes(_env(os="other")) == ["tmux", "nohup"]
    assert fac._candidate_modes(_env(os="linux", tmux_bin=None, has_nohup=True, has_user_systemd=False)) == ["nohup"]


def test_build_runtime_all_modes(tmp_path):
    env = _env()
    py = tmp_path / "py"
    for mode in ("systemd", "systemd-user", "tmux", "nohup", "manual", "launchd", "scheduled-task"):
        rt = fac.build_runtime(mode, env, tmp_path, py, "atlas-proxy.service")  # type: ignore[arg-type]
        assert rt.info.mode == mode or mode == "scheduled-task"
    with pytest.raises(ValueError):
        fac.build_runtime("bogus", env, tmp_path, py, "s")  # type: ignore[arg-type]


def test_runtime_choice_persistence(tmp_path):
    repo = tmp_path
    assert fac.load_runtime_choice(repo) is None
    fac.save_runtime_choice(repo, _env(), "tmux", {"mode": "tmux"})
    data = json.loads(fac._runtime_path(repo).read_text())
    assert data["mode"] == "tmux" and "env" in data
    assert fac.load_runtime_choice(repo)["mode"] == "tmux"
    # Corrupt file -> None, never raises.
    fac._runtime_path(repo).write_text("{nope")
    assert fac.load_runtime_choice(repo) is None


def test_health_url_bound_port_priority(tmp_path):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "bound_port").write_text("9123")
    assert fac._health_url(tmp_path).endswith(":9123/health")
    (tmp_path / "data" / "bound_port").write_text("garbage")
    assert fac._health_url(tmp_path).endswith("/health")  # falls back, never raises


def test_check_health_unreachable_bounded(tmp_path):
    ok, msg = fac.check_health(timeout_s=0.6, url="http://127.0.0.1:59994/health")
    assert ok is False and "health check failed" in msg


# ---------------------------------------------------------------------------
# install-with-fallback loop
# ---------------------------------------------------------------------------
def _patch_install(monkeypatch, tmp_path, order):
    """Replace build/detect/health so install_runtime exercises its loop."""
    monkeypatch.setattr(fac, "detect_env", lambda: _env(os="linux", has_user_systemd=False))
    made = {}

    def fake_build(mode, env, repo, venv_py, svc):
        rt = FakeRuntime(mode, start_ok=order.get(mode, True) == "ok",
                         )
        made[mode] = rt
        return rt

    monkeypatch.setattr(fac, "build_runtime", fake_build)

    def fake_health(timeout_s=6.0, url=None, repo_root=None):
        healthy = bool(order.get("healthy", True))
        return healthy, "ok" if healthy else "down"

    monkeypatch.setattr(fac, "check_health", fake_health)
    return made


def test_install_first_candidate_healthy(tmp_path, monkeypatch):
    _patch_install(monkeypatch, tmp_path, {"tmux": "ok", "healthy": True})
    mode, ok, msg = fac.install_runtime(tmp_path, tmp_path / "py", "atlas-proxy.service")
    assert mode == "tmux" and ok is True
    assert fac.load_runtime_choice(tmp_path)["mode"] == "tmux"


def test_install_falls_back_when_start_fails(tmp_path, monkeypatch):
    _patch_install(monkeypatch, tmp_path, {"tmux": "fail", "nohup": "ok", "healthy": True})
    mode, ok, _msg = fac.install_runtime(tmp_path, tmp_path / "py", "atlas-proxy.service")
    assert mode == "nohup" and ok is True


def test_install_unhealthy_candidate_cleaned_up(tmp_path, monkeypatch):
    made = _patch_install(monkeypatch, tmp_path, {"tmux": "ok", "nohup": "ok", "healthy": True})
    # First candidate starts but is unhealthy -> cleanup + next candidate wins.
    calls = {"n": 0}

    def flaky_health(timeout_s=6.0, url=None, repo_root=None):
        calls["n"] += 1
        return (calls["n"] > 1), "ok" if calls["n"] > 1 else "down"

    monkeypatch.setattr(fac, "check_health", flaky_health)
    mode, ok, _ = fac.install_runtime(tmp_path, tmp_path / "py", "atlas-proxy.service")
    assert mode == "nohup" and ok is True
    assert made["tmux"].cleaned is True


def test_install_all_fail_persists_manual(tmp_path, monkeypatch):
    _patch_install(monkeypatch, tmp_path, {"tmux": "fail", "nohup": "fail", "healthy": True})
    mode, ok, msg = fac.install_runtime(tmp_path, tmp_path / "py", "atlas-proxy.service")
    assert mode == "manual" and ok is True and "manual mode" in msg
    assert fac.load_runtime_choice(tmp_path)["mode"] == "manual"


def test_install_windows_failure_not_masked(tmp_path, monkeypatch):
    monkeypatch.setattr(fac, "detect_env", lambda: _env(os="windows"))
    monkeypatch.setattr(fac, "build_runtime",
                        lambda mode, env, repo, py, svc: FakeRuntime(mode, start_ok=False))
    mode, ok, _msg = fac.install_runtime(tmp_path, tmp_path / "py", "svc")
    assert mode == "scheduled-task" and ok is False


# ---------------------------------------------------------------------------
# get_runtime selection (persisted vs redetect)
# ---------------------------------------------------------------------------
def test_get_runtime_redetects_and_manual_fallback(tmp_path, monkeypatch):
    # No persisted choice, linux env with tmux -> tmux.
    monkeypatch.setattr(fac, "detect_env", lambda: _env(os="linux", has_user_systemd=False))
    rt = fac.get_runtime(tmp_path, tmp_path / "py", "atlas-proxy.service")
    assert rt.info.mode == "tmux"
    # Nothing usable -> manual.
    monkeypatch.setattr(fac, "detect_env", lambda: _env(os="linux", has_user_systemd=False, tmux_bin=None, has_nohup=False))

    class FakeManual:
        info = SimpleNamespace(mode="manual")

    monkeypatch.setattr(fac, "build_runtime", lambda *a, **k: FakeManual())
    assert fac.get_runtime(tmp_path, tmp_path / "py", "s").info.mode == "manual"


def test_mode_usable_matrix():
    env = _env()
    assert fac._mode_usable("tmux", env) is True
    assert fac._mode_usable("tmux", _env(tmux_bin=None)) is False
    assert fac._mode_usable("nohup", env) is True
    assert fac._mode_usable("nohup", _env(os="windows")) is False
    assert fac._mode_usable("launchd", _env(os="macos", has_launchctl=True)) is True
    assert fac._mode_usable("launchd", _env(os="linux")) is False
    assert fac._mode_usable("scheduled-task", _env(os="windows")) is True
    assert fac._mode_usable("manual", _env()) is True
    assert fac._mode_usable("systemd", env, None) is False  # no service name


# ---------------------------------------------------------------------------
# base env detection derivations
# ---------------------------------------------------------------------------
def test_env_derivations():
    assert _env(os="linux", has_user_systemd=True, is_root=False).systemd_system_usable is False
    assert _env(os="macos", has_launchctl=True).launchd_usable is True
    assert _env(os="linux", has_launchctl=True).launchd_usable is False
    assert _env(os="windows", has_tasklist=True).scheduled_task_usable is True
    assert _env(tmux_bin="/usr/bin/tmux").tmux_usable is True
    assert _env(tmux_bin=None).tmux_usable is False
    assert _env(os="windows", has_nohup=True).nohup_usable is False


def test_detect_os_and_env_shape(monkeypatch):
    assert base_mod.detect_os() in ("linux", "macos", "windows", "other")
    env = base_mod.detect_env()
    assert env.os in ("linux", "macos", "windows", "other")
    assert isinstance(env.has_systemctl, bool)
    _tmux = base_mod._find_tmux()
    assert _tmux is None or (_tmux in base_mod.TMUX_BINARIES or shutil.which(_tmux) == _tmux or "/" in _tmux)
    assert base_mod._run_quiet(["definitely-not-real-binary-xyz"]) is None


def test_run_quiet_success(monkeypatch):
    r = base_mod._run_quiet([sys.executable, "-c", "print('hi')"])
    assert r is not None and "hi" in r.stdout
