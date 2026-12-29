"""Coverage: runtime backends (tmux/nohup/manual/systemd/windows).

Every backend seam (subprocess, os.kill, Popen) is mocked — no real
process, session, service, or scheduled task is touched. Env objects
are constructed directly (no host detection).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from runtime_pkg.base import RuntimeEnv  # noqa: E402
from runtime_pkg.manual import ManualRuntime  # noqa: E402
from runtime_pkg.nohup import NohupRuntime  # noqa: E402
from runtime_pkg.systemd import SystemdRuntime, SystemdUserRuntime  # noqa: E402
from runtime_pkg.tmux import TmuxRuntime  # noqa: E402
from runtime_pkg.windows import WindowsRuntime  # noqa: E402


def _env(**kw):
    base = dict(os="linux", is_root=True, sudo_works=True, has_systemctl=True,
                systemd_pid1=True, has_user_systemd=False, has_loginctl=True,
                tmux_bin="/usr/bin/tmux", has_nohup=True)
    base.update(kw)
    return RuntimeEnv(**base)


def _done(rc=0, out="", err=""):
    return SimpleNamespace(returncode=rc, stdout=out, stderr=err)


# ---------------------------------------------------------------------------
# manual
# ---------------------------------------------------------------------------
def test_manual_runtime():
    rt = ManualRuntime()
    assert rt.info.mode == "manual"
    assert rt.start()[0] is False and "manually" in rt.start()[1]
    assert rt.stop()[0] is False
    assert rt.status()[0] is False
    assert rt.logs() == 1
    rt.cleanup()  # no-op, never raises
    assert rt.env_summary() == {"mode": "manual"}


# ---------------------------------------------------------------------------
# tmux
# ---------------------------------------------------------------------------
def test_tmux_lifecycle(tmp_path, monkeypatch):
    calls = []
    state = {"running": False}

    def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        if cmd[1] == "has-session":
            return _done(0 if state["running"] else 1)
        if cmd[1] == "new-session":
            state["running"] = True
            return _done(0)
        if cmd[1] == "kill-session":
            state["running"] = False
            return _done(0)
        return _done(0)

    import runtime_pkg.tmux as tm
    monkeypatch.setattr(tm, "_run_quiet", fake_run)
    rt = TmuxRuntime(_env(), tmp_path, "/usr/bin/tmux", tmp_path / "py", tmp_path / "run.log")
    assert rt.status()[0] is False
    ok, msg = rt.start()
    assert ok is True and "started (tmux)" in msg
    # Already running -> idempotent.
    assert rt.start()[0] is True
    assert rt.status()[0] is True
    ok, _ = rt.stop()
    assert ok is True and state["running"] is False
    # stop when not running -> True "not running".
    assert rt.stop() == (True, "not running")
    rt.cleanup()
    assert rt.env_summary()["mode"] == "tmux"
    assert rt.info.label.startswith("tmux")


def test_tmux_start_failure(tmp_path, monkeypatch):
    import runtime_pkg.tmux as tm
    monkeypatch.setattr(tm, "_run_quiet", lambda cmd, timeout=5.0: _done(1, err="nope")
                        if cmd[1] == "has-session" else _done(1, err="boom"))
    rt = TmuxRuntime(_env(), tmp_path, "/usr/bin/tmux", tmp_path / "py", tmp_path / "run.log")
    ok, msg = rt.start()
    assert ok is False and "boom" in msg


def _tmux_logs_rt(tmp_path, monkeypatch, *, running=True, piping=False,
                  start_cmd=".venv/bin/python -m proxy.main",
                  pane="live line 1\nlive line 2\n\n\n"):
    """TmuxRuntime with a mocked tmux binary; returns (rt, calls)."""
    calls = []

    def fake_run(cmd, timeout=5.0):
        calls.append(cmd)
        if cmd[1] == "has-session":
            return _done(0 if running else 1)
        if cmd[1] == "capture-pane":
            return _done(0, out=pane)
        if cmd[1] == "display-message":
            return _done(0, out=f"{1 if piping else 0}\t{start_cmd}\n")
        return _done(0)

    import runtime_pkg.tmux as tm
    monkeypatch.setattr(tm, "_run_quiet", fake_run)
    log = tmp_path / "run.log"
    log.write_text("STALE line from an old run\n")
    rt = TmuxRuntime(_env(), tmp_path, "/usr/bin/tmux", tmp_path / "py", log)
    return rt, calls


def test_tmux_logs_shows_live_pane_not_stale_file(tmp_path, monkeypatch, capsys):
    # Proxy launched by hand in tmux (no tee): run.log is stale, the
    # pane is current. logs() must show the pane.
    rt, calls = _tmux_logs_rt(tmp_path, monkeypatch)
    assert rt.logs(follow=False) == 0
    out = capsys.readouterr().out
    assert "live line 2" in out
    assert "STALE" not in out
    assert any(c[1] == "capture-pane" for c in calls)


def test_tmux_logs_follow_opens_pipe_when_not_teeing(tmp_path, monkeypatch):
    rt, calls = _tmux_logs_rt(tmp_path, monkeypatch)
    tails = []
    monkeypatch.setattr("subprocess.call",
                        lambda cmd: tails.append(cmd) or 0)
    assert rt.logs(follow=True) == 0
    pipe = [c for c in calls if c[1] == "pipe-pane"]
    assert len(pipe) == 1 and "run.log" in pipe[0][-1]
    # History already printed from the pane: follow only new output.
    assert tails and tails[0][:4] == ["tail", "-n", "0", "-f"]


def test_tmux_logs_follow_no_pipe_when_already_teeing(tmp_path, monkeypatch):
    log = tmp_path / "run.log"
    rt, calls = _tmux_logs_rt(
        tmp_path, monkeypatch,
        start_cmd=f"bash -lc '.venv/bin/python -m proxy.main 2>&1 | tee -a {log}'")
    monkeypatch.setattr("subprocess.call", lambda cmd: 0)
    assert rt.logs(follow=True) == 0
    assert not any(c[1] == "pipe-pane" for c in calls)


def test_tmux_logs_stopped_falls_back_to_log_file(tmp_path, monkeypatch, capsys):
    rt, calls = _tmux_logs_rt(tmp_path, monkeypatch, running=False)
    monkeypatch.setattr("subprocess.call", lambda cmd: 0)
    assert rt.logs(follow=False) == 0
    assert "not running" in capsys.readouterr().err
    assert not any(c[1] == "capture-pane" for c in calls)


# ---------------------------------------------------------------------------
# nohup
# ---------------------------------------------------------------------------
class _FakeProc:
    pid = 424242


def test_nohup_lifecycle(tmp_path, monkeypatch):
    import runtime_pkg.nohup as nh
    # Identity guard: the fake pid 424242 is not a readable process on
    # this host; stub the guard (its own tests cover the real logic)
    # so the lifecycle flow is what is exercised here.
    monkeypatch.setattr(nh, "pid_is_ours", lambda pid, allow_unverifiable=False: True)
    spawned = []

    def fake_popen(argv, **kw):
        spawned.append(argv)
        return _FakeProc()

    monkeypatch.setattr(nh.subprocess, "Popen", fake_popen)
    alive = {424242}
    real_kill = os.kill

    def fake_kill(pid, sig):
        if sig == 0 and pid not in alive:
            raise ProcessLookupError
        if sig in (15, 9):
            alive.discard(pid)
            return None
        return real_kill(pid, sig) if pid == os.getpid() else None

    monkeypatch.setattr(nh.os, "kill", fake_kill)
    rt = NohupRuntime(_env(), tmp_path, tmp_path / "py", tmp_path / "run.pid", tmp_path / "run.log")
    assert rt.status()[0] is False
    ok, msg = rt.start()
    assert ok is True and "424242" in msg
    assert rt.status()[0] is True
    ok, msg = rt.stop()
    assert ok is True and "stopped" in msg
    assert not rt.pid_file.exists()
    assert rt.stop() == (True, "not running")
    assert rt.env_summary()["mode"] == "nohup"
    rt.cleanup()


def test_nohup_bad_pidfile(tmp_path):
    rt = NohupRuntime(_env(), tmp_path, tmp_path / "py", tmp_path / "run.pid", tmp_path / "run.log")
    rt.pid_file.write_text("not-a-pid")
    assert rt._pid() is None and rt.status()[0] is False


# ---------------------------------------------------------------------------
# systemd (system + user) — argv recorded, never executed
# ---------------------------------------------------------------------------
def _record_run(calls, results=None):
    results = results or {}

    def fake(cmd, timeout=10.0):
        calls.append(cmd)
        key = tuple(cmd)
        return results.get(key, _done(0, out="active\n" if "is-active" in cmd else ""))

    return fake


def test_systemd_runtime_authorised_root(tmp_path, monkeypatch):
    import runtime_pkg.systemd as sd
    calls = []
    monkeypatch.setattr(sd, "_run_quiet", _record_run(calls))
    rt = SystemdRuntime(_env(is_root=True), tmp_path, "atlas-proxy.service", tmp_path / "py")
    assert rt._authorized() is True  # root: no env opt-in needed
    assert rt._sudo_prefix() == []
    ok, _ = rt.start()
    assert ok is True and calls[-1][-2:] == ["start", "atlas-proxy.service"]
    ok, _ = rt.stop()
    assert ok is True
    assert rt.status() == (True, "active")
    assert rt.env_summary()["mode"] == "systemd"
    rt.cleanup()  # authorised: runs disable/rm/daemon-reload (mocked)


def test_systemd_runtime_denied_nonroot_without_optin(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_ALLOW_SYSTEM_SYSTEMD", raising=False)
    rt = SystemdRuntime(_env(is_root=False), tmp_path, "atlas-proxy.service", tmp_path / "py")
    assert rt._authorized() is False
    assert rt.start()[0] is False and "not authorised" in rt.start()[1]
    assert rt.stop()[0] is False
    assert rt.logs(follow=False) == 1
    rt.cleanup()  # unauthorised: silent no-op
    assert rt._sudo_prefix() == ["sudo"]


def test_systemd_user_runtime(tmp_path, monkeypatch):
    import runtime_pkg.systemd as sd
    calls = []
    monkeypatch.setattr(sd, "_run_quiet", _record_run(calls))
    rt = SystemdUserRuntime(_env(), tmp_path, "atlas-proxy.service", tmp_path / "py")
    ok, _ = rt.install()
    assert ok is True
    # install() writes the unit to ~/.config/systemd/user/ (real home —
    # Path.home() is not tmp_path here) and drives systemctl
    # daemon-reload/enable/start. Assert the recorded verbs for real
    # (previously `or True` made this check vacuous).
    flat = " ".join(str(c) for c in calls)
    assert "daemon-reload" in flat and "enable" in flat and "start" in flat
    assert rt.start()[0] is True and rt.stop()[0] is True
    assert rt.status() == (True, "active")
    rt.cleanup()
    assert rt.env_summary()["mode"] == "systemd-user"
    assert rt.service_name == "atlas-proxy.service"


def test_systemd_service_name_sanitized(tmp_path):
    rt = SystemdRuntime(_env(), tmp_path, "../../etc/evil.service", tmp_path / "py")
    assert "/" not in rt.service_name and ".." not in rt.service_name


# ---------------------------------------------------------------------------
# windows runtime (schtasks + detached popen mocked)
# ---------------------------------------------------------------------------
def test_windows_install_and_start(tmp_path, monkeypatch):
    import runtime_pkg.windows as win
    class _Proc:
        pid = 31337

        def poll(self):
            return None

    monkeypatch.setattr(win, "_popen_detached", lambda *a, **k: _Proc())

    class R:
        returncode = 0
        stdout = ""
        stderr = ""

    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda *a, **k: R())
    rt = WindowsRuntime(_env(os="windows"), tmp_path, "atlas-proxy.service",
                        tmp_path / "py.exe", tmp_path / "run.log")
    import runtime_pkg.factory as fac
    monkeypatch.setattr(fac, "check_health", lambda **k: (True, "ok"))
    monkeypatch.setattr(rt, "status", lambda: (False, "not running"))
    ok, msg = rt.install()
    assert ok is True and "logon task" in msg
    wrapper = tmp_path / "data" / "atlas-start.cmd"
    assert wrapper.exists() and "proxy.main" not in wrapper.read_text()  # wrapper calls atlas start


def test_windows_status_pidfile(tmp_path, monkeypatch):
    import subprocess as _sp
    pid = os.getpid()
    monkeypatch.setattr(_sp, "run", lambda cmd, **k: SimpleNamespace(
        returncode=0, stdout=f'"python.exe","{pid}","Console","1","12,000 K"\r\n', stderr=""))
    # Identity gate: status() now requires the CIM command line to name
    # proxy.main (recycled-PID protection). The test pid is this process
    # (not a proxy) — stub the identity probe as verified.
    import runtime_pkg.base as _rpb
    monkeypatch.setattr(_rpb, "pid_identity_ok", lambda p, markers=("proxy.main",): True)
    rt = WindowsRuntime(_env(os="windows"), tmp_path, "svc", tmp_path / "py.exe", tmp_path / "run.log")
    pidfile = tmp_path / "data" / "run.pid"
    pidfile.parent.mkdir(parents=True, exist_ok=True)
    pidfile.write_text(str(pid))
    ok, msg = rt.status()
    assert ok is True and str(pid) in msg
    assert rt._action() == str(tmp_path / "py.exe")
    assert rt.env_summary()["mode"] == "scheduled-task"
