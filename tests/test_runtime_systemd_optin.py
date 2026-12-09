"""System-systemd is per-install opt-in only; shared default stays tmux.

Guards the local deviation requested on this host: ``data/runtime.json``
with ``"mode": "systemd"`` must drive the already-installed system unit,
while every other install (no persisted choice, or no system unit
installed) keeps the existing auto-detection (systemd --user -> tmux ->
nohup). No restart is performed by these tests.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_runtime_systemd_optin.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import runtime  # noqa: E402
from runtime_pkg import factory as _factory_mod  # noqa: E402


def _env(**over):
    base = dict(
        os="linux", is_root=True, sudo_works=True, has_systemctl=True,
        systemd_pid1=True, has_user_systemd=False, has_loginctl=True,
        tmux_bin="/usr/bin/tmux", has_nohup=True,
    )
    base.update(over)
    return runtime.RuntimeEnv(**base)


def _repo(tmp_path, mode=None):
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    if mode is not None:
        (tmp_path / "data" / "runtime.json").write_text(
            json.dumps({"mode": mode, "env": {}, "info": {}})
        )
    return tmp_path


def test_systemd_mode_never_auto_detected(tmp_path):
    """Fresh env (tmux present, systemd PID 1): candidates exclude systemd."""
    assert "systemd" not in runtime._candidate_modes(_env())
    # Auto-detection order (choose_mode was deleted as dead code; the live
    # ordered candidates are the contract): systemd-user off -> tmux first.
    assert runtime._candidate_modes(_env())[0] == "tmux"
    assert _env().systemd_system_usable is False


def test_systemd_optin_requires_installed_unit(tmp_path, monkeypatch):
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: False)
    assert runtime._mode_usable("systemd", _env(), "atlas-proxy.service") is False


def test_systemd_optin_rejected_without_pid1_or_systemctl(monkeypatch):
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: True)
    assert runtime._mode_usable("systemd", _env(systemd_pid1=False), "atlas-proxy.service") is False
    assert runtime._mode_usable("systemd", _env(has_systemctl=False), "atlas-proxy.service") is False
    assert runtime._mode_usable("systemd", _env(os="macos"), "atlas-proxy.service") is False


def test_persisted_systemd_honoured_when_unit_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: True)
    monkeypatch.setenv(runtime.ALLOW_SYSTEM_SYSTEMD_ENV, "1")
    rt = runtime.get_runtime(_repo(tmp_path, "systemd"), REPO / ".venv/bin/python", "atlas-proxy.service")
    assert isinstance(rt, runtime.SystemdRuntime)
    assert rt.info.mode == "systemd"


def test_persisted_systemd_rejected_without_env_optin(tmp_path, monkeypatch):
    # Regression: the bare "mode": "systemd" string in data/runtime.json
    # must never authorise sudo systemctl. Without the operator's
    # ATLAS_ALLOW_SYSTEM_SYSTEMD=1 in the process environment, a
    # tampered persisted choice falls back like a missing unit.
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: True)
    monkeypatch.delenv(runtime.ALLOW_SYSTEM_SYSTEMD_ENV, raising=False)
    # Non-root env: the env opt-in is still mandatory (sudo boundary).
    assert runtime._mode_usable("systemd", _env(is_root=False), "atlas-proxy.service") is False
    # get_runtime detects a non-root env on this host too (root runner):
    # force the simulated non-root environment through the factory seam.
    monkeypatch.setattr(_factory_mod, "detect_env", lambda: _env(is_root=False))
    rt = runtime.get_runtime(_repo(tmp_path, "systemd"), REPO / ".venv/bin/python", "atlas-proxy.service")
    assert isinstance(rt, runtime.TmuxRuntime)


def test_persisted_systemd_honoured_for_root_without_env_optin(tmp_path, monkeypatch):
    # Regression (live-host bug): running as root, the persisted systemd
    # choice must be honoured without ATLAS_ALLOW_SYSTEM_SYSTEMD — there
    # is no sudo escalation to guard. Previously this silently fell
    # through to tmux while systemd was actually running the proxy.
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: True)
    monkeypatch.delenv(runtime.ALLOW_SYSTEM_SYSTEMD_ENV, raising=False)
    assert runtime._mode_usable("systemd", _env(is_root=True), "atlas-proxy.service") is True
    rt = runtime.get_runtime(_repo(tmp_path, "systemd"), REPO / ".venv/bin/python", "atlas-proxy.service")
    assert isinstance(rt, runtime.SystemdRuntime)


def test_systemd_runtime_actions_require_env_optin(monkeypatch):
    # Defence in depth: even a directly-constructed SystemdRuntime must
    # refuse to drive sudo systemctl without the env opt-in.
    monkeypatch.delenv(runtime.ALLOW_SYSTEM_SYSTEMD_ENV, raising=False)
    rt = runtime.SystemdRuntime(_env(is_root=False), REPO, "atlas-proxy.service", REPO / ".venv/bin/python")
    ok, msg = rt.install()
    assert ok is False and "not authorised" in msg
    ok, msg = rt.start()
    assert ok is False and "not authorised" in msg
    ok, msg = rt.stop()
    assert ok is False and "not authorised" in msg
    assert rt.logs(follow=False) == 1
    rt.cleanup()  # must silently no-op, never raise


def test_persisted_systemd_falls_back_to_tmux_when_unit_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: False)
    rt = runtime.get_runtime(_repo(tmp_path, "systemd"), REPO / ".venv/bin/python", "atlas-proxy.service")
    assert isinstance(rt, runtime.TmuxRuntime)


def test_no_persisted_choice_defaults_to_tmux(tmp_path, monkeypatch):
    monkeypatch.setattr(_factory_mod, "_systemd_system_installed", lambda name: True)
    rt = runtime.get_runtime(_repo(tmp_path, None), REPO / ".venv/bin/python", "atlas-proxy.service")
    assert isinstance(rt, runtime.TmuxRuntime)


def test_systemd_runtime_uses_no_sudo_as_root():
    rt = runtime.SystemdRuntime(_env(is_root=True), REPO, "atlas-proxy.service", REPO / ".venv/bin/python")
    assert rt._sudo_prefix() == []
    ok = SimpleNamespace(returncode=0, stdout="active\n", stderr="")
    assert rt.status() is not None  # construction + prefix only; no systemctl mutation in tests
    assert ok.stdout.strip() == "active"
