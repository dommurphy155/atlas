"""ServiceSpec generalisation: proxy regression + llama spec threading."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from runtime_pkg import ServiceSpec, build_runtime, proxy_service_spec  # noqa: E402
from runtime_pkg.base import RuntimeEnv, _argv_matches_markers  # noqa: E402
from runtime_pkg.launchd import LaunchdRuntime  # noqa: E402
from runtime_pkg.systemd import SystemdUserRuntime  # noqa: E402
from runtime_pkg.tmux import TmuxRuntime  # noqa: E402


def _env(**kw):
    base = dict(os="linux", is_root=False, sudo_works=False, has_systemctl=True,
                systemd_pid1=True, has_user_systemd=True, has_loginctl=True,
                tmux_bin="/usr/bin/tmux", has_nohup=True)
    base.update(kw)
    return RuntimeEnv(**base)


def _llama_spec(tmp_path):
    return ServiceSpec(
        name="atlas-local-llama",
        argv=("/opt/llama/llama-server", "--host", "127.0.0.1", "--port", "8123",
              "--api-key-file", str(tmp_path / "api_keys.txt")),
        cwd=tmp_path, pid_file=tmp_path / "local_data" / "run.pid",
        log_file=tmp_path / "local_data" / "llama.log",
        health_url="http://127.0.0.1:8123/health",
        description="Atlas Local Llama", identity_markers=("llama-server",))


def test_proxy_spec_legacy_names(tmp_path):
    spec = proxy_service_spec(tmp_path, tmp_path / "py", "atlas-proxy.service")
    assert spec.argv == (str(tmp_path / "py"), "-m", "proxy.main")
    assert spec.session_name == "atlas"
    assert spec.unit_name == "atlas-proxy.service"
    assert spec.launchd_label == "com.atlas.proxy"
    assert spec.task_name == "Atlas Proxy"
    assert spec.pid_file.name == "run.pid" and spec.log_file.name == "run.log"


def test_proxy_tmux_command_unchanged_shape(tmp_path, monkeypatch):
    rt = TmuxRuntime(_env(), tmp_path, "/usr/bin/tmux", tmp_path / "py",
                     tmp_path / "run.log")
    calls = []
    monkeypatch.setattr(rt, "_run", lambda *a: calls.append(a) or
                        SimpleNamespace(returncode=1 if a[0] == "has-session" else 0,
                                        stdout="", stderr=""))
    ok, _ = rt.start()
    assert ok and rt.session == "atlas"
    cmd = calls[-1][-1]
    assert "-m proxy.main" in cmd and "run.log" in cmd


def test_llama_spec_tmux_and_systemd_and_launchd(tmp_path, monkeypatch):
    spec = _llama_spec(tmp_path)
    rt = TmuxRuntime(_env(), tmp_path, "/usr/bin/tmux", tmp_path / "py",
                     tmp_path / "run.log", spec=spec)
    assert rt.session == "atlas-local-llama"
    calls = []
    monkeypatch.setattr(rt, "_run", lambda *a: calls.append(a) or
                        SimpleNamespace(returncode=1 if a[0] == "has-session" else 0,
                                        stdout="", stderr=""))
    assert rt.start()[0]
    assert "llama-server" in calls[-1][-1] and "--api-key-file" in calls[-1][-1]
    assert "--api-key " not in calls[-1][-1]

    su = SystemdUserRuntime(_env(), tmp_path, "x.service", tmp_path / "py",
                            spec=spec)
    assert su.service_name == "atlas-local-llama.service"
    monkeypatch.setattr(su, "_run", lambda *a: SimpleNamespace(
        returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert su.install()[0]
    unit = (tmp_path / ".config/systemd/user/atlas-local-llama.service").read_text()
    assert "Description=Atlas Local Llama" in unit
    assert "llama-server" in unit and "EnvironmentFile" not in unit
    assert "Restart=on-failure" in unit

    ld = LaunchdRuntime(_env(os="macos"), tmp_path, "x", tmp_path / "py",
                        tmp_path / "run.log", spec=spec)
    plist = ld._plist()
    assert "com.atlas.atlas-local-llama" in plist
    assert "llama-server" in plist and "proxy.main" not in plist


def test_build_runtime_spec_threading(tmp_path):
    spec = _llama_spec(tmp_path)
    for mode in ("systemd", "systemd-user", "tmux", "nohup", "launchd",
                 "scheduled-task", "manual"):
        rt = build_runtime(mode, _env(), tmp_path, tmp_path / "py",
                           "atlas-proxy.service", spec=spec)
        assert rt.spec is spec, mode
    proxy_rt = build_runtime("tmux", _env(), tmp_path, tmp_path / "py",
                             "atlas-proxy.service")
    assert proxy_rt.session == "atlas"


def test_pid_identity_llama_marker():
    assert _argv_matches_markers(
        ["/opt/llama-server", "--port", "8123"], ("llama-server",))
    assert _argv_matches_markers(
        ["llama-server.exe", "--port", "8123"], ("llama-server",))
    assert not _argv_matches_markers(
        ["/usr/bin/python3", "-m", "proxy.main"], ("llama-server",))
    assert _argv_matches_markers(
        ["/usr/bin/python3", "-m", "proxy.main"], ("proxy.main",))
