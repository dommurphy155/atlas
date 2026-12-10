"""Coverage: atlas/bin/dashboard_cli.py (was 0%) + thin dashboard routers
(analytics/monitor/harness/models-switch/runtime_service).

All systemctl/subprocess seams are mocked; _with_path runs in-process
against the isolated test DB.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))
sys.path.insert(0, str(REPO / "tests"))

import dashboard_cli as dc  # noqa: E402
from _chat_helpers import signed_in_client  # noqa: E402

PW = "pw-Long-Enough-1"


@pytest.fixture()
def _db_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    return tmp_path


@pytest.fixture()
def dash(_db_env):
    return signed_in_client(PW, step_up=True)


# ---------------------------------------------------------------------------
# dashboard_cli lifecycle (systemd mocked; never touches the real units)
# ---------------------------------------------------------------------------
def test_dc_systemd_detection(monkeypatch):
    monkeypatch.setattr(dc.shutil, "which", lambda name: None)
    assert dc._systemd() is False
    monkeypatch.setattr(dc.shutil, "which", lambda name: "/usr/bin/systemctl")
    # /proc/1/comm on this host decides; just assert bool.
    assert isinstance(dc._systemd(), bool)


def test_dc_running_pidfile(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    monkeypatch.setattr(dc, "_dashboard_pidfile", lambda: tmp_path / "dashboard.pid")
    # Identity guard: the test pid is the pytest process itself (not a
    # dashboard). Stub the state probe as "ours" — the guard's real
    # logic is covered by pid-identity tests; here we test pidfile
    # presence/liveness/cleanup plumbing.
    import runtime_pkg.base as _rpb
    monkeypatch.setattr(_rpb, "_pid_identity_state",
                        lambda pid, markers: True)
    assert dc._running() is False
    (tmp_path / "dashboard.pid").write_text(str(__import__("os").getpid()))
    assert dc._running() is True
    (tmp_path / "dashboard.pid").write_text("garbage")
    assert dc._running() is False
    assert not (tmp_path / "dashboard.pid").exists()  # stale cleaned


def test_dc_start_refuses_unconfigured_non_systemd(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_running", lambda: False)
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    monkeypatch.setattr(dc, "_admin_configured", lambda: False)
    assert dc.cmd_start(None) == 1


def test_dc_start_already_running(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_running", lambda: True)
    assert dc.cmd_start(None) == 0


def test_dc_start_systemd_path(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_running", lambda: False)
    monkeypatch.setattr(dc, "_systemd", lambda: True)
    monkeypatch.setattr(dc, "_admin_configured", lambda: True)
    monkeypatch.setattr(dc, "_systemctl", lambda action: (0, "ok"))
    assert dc.cmd_start(None) == 0
    monkeypatch.setattr(dc, "_systemctl", lambda action: (3, "boom"))
    assert dc.cmd_start(None) == 3


def test_dc_stop_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_systemd", lambda: True)
    monkeypatch.setattr(dc, "_systemctl", lambda action: (0, ""))
    assert dc.cmd_stop(None) == 0
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    monkeypatch.setattr(dc, "_dashboard_pidfile", lambda: tmp_path / "nope.pid")
    assert dc.cmd_stop(None) == 0  # not running -> yellow, rc 0
    pidf = tmp_path / "dashboard.pid"
    pidf.write_text("99999999")
    monkeypatch.setattr(dc, "_dashboard_pidfile", lambda: pidf)
    assert dc.cmd_stop(None) == 0 and not pidf.exists()


def test_dc_restart_and_status(tmp_path, monkeypatch):
    monkeypatch.setattr(dc, "_systemd", lambda: True)
    monkeypatch.setattr(dc, "_systemctl", lambda action: (0, "ActiveState=active"))
    assert dc.cmd_restart(None) == 0
    monkeypatch.setattr(dc, "_running", lambda: True)
    assert dc.cmd_status(None) == 0
    monkeypatch.setattr(dc, "_running", lambda: False)
    assert dc.cmd_status(None) == 1


def test_dc_logs(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    monkeypatch.setattr(dc, "_data_dir", lambda: tmp_path)
    assert dc.cmd_logs(None) == 1  # no log yet
    (tmp_path / "dashboard.log").write_text("line1\nline2\n")
    assert dc.cmd_logs(None) == 0
    assert "line1" in capsys.readouterr().out


def test_dc_admin_configured_inprocess(_db_env, monkeypatch):
    from dashboard.api import security
    assert dc._admin_configured() is False
    security.create_admin("admin", PW)
    assert dc._admin_configured() is True


def test_dc_change_password_flow(_db_env, monkeypatch):
    from dashboard.api import security
    security.create_admin("admin", PW)
    answers = iter([PW, "New-Pass-Long-9", "New-Pass-Long-9"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdin, "readline", lambda: next(answers) + "\n")
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Confirm, "ask", staticmethod(lambda *a, **k: True))
    assert dc.cmd_change_password(None) == 0
    admin = security.get_admin()
    ok, _ = security.verify_password("New-Pass-Long-9", admin["password_hash"])
    assert ok is True


def test_dc_change_password_mismatch_and_cancel(_db_env, monkeypatch):
    from dashboard.api import security
    security.create_admin("admin", PW)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    answers = iter([PW, "New-Pass-Long-9", "Different-Long-9"])
    monkeypatch.setattr(sys.stdin, "readline", lambda: next(answers) + "\n")
    assert dc.cmd_change_password(None) == 1
    # Cancelled confirm -> 0, password unchanged.
    answers2 = iter([PW, "New-Pass-Long-9", "New-Pass-Long-9"])
    monkeypatch.setattr(sys.stdin, "readline", lambda: next(answers2) + "\n")
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Confirm, "ask", staticmethod(lambda *a, **k: False))
    assert dc.cmd_change_password(None) == 0


def test_dc_dispatch_unknown_and_known(tmp_path, monkeypatch):
    class A:
        dashboard_command = "bogus"
    assert dc.dispatch(A()) == 2
    class B:
        dashboard_command = "status"
    monkeypatch.setattr(dc, "_running", lambda: True)
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    assert dc.dispatch(B()) == 0


# ---------------------------------------------------------------------------
# Thin routers: analytics / monitor / harness / models switch / runtime svc
# ---------------------------------------------------------------------------
def test_analytics_endpoints(dash, monkeypatch):
    import dashboard.api.services.analytics_service as svc
    monkeypatch.setattr(svc, "overview", lambda: {"ok": True})
    monkeypatch.setattr(svc, "series", lambda hours=6: [])
    monkeypatch.setattr(svc, "model_usage", lambda *a, **k: [])
    monkeypatch.setattr(svc, "key_utilisation", lambda *a, **k: [])
    assert dash.get("/api/analytics").json()["ok"] is True
    assert dash.get("/api/analytics/series?hours=999").status_code == 200  # clamped
    assert dash.get("/api/analytics/models").status_code == 200
    assert dash.get("/api/analytics/keys").status_code == 200


def test_monitor_endpoints(dash, monkeypatch):
    import dashboard.api.services.log_service as ls
    monkeypatch.setattr(ls, "poll", lambda: None)
    r = dash.get("/api/live")
    assert r.status_code == 200 and "requests" in r.json()
    assert dash.get("/api/live/errors").status_code == 200
    logs = dash.get("/api/logs?limit=5")
    assert logs.status_code == 200 and "lines" in logs.json()


def test_harness_router(dash, monkeypatch):
    import dashboard.api.services.harness_service as hs
    monkeypatch.setattr(hs, "overview", lambda deep=False: {"harnesses": []})
    monkeypatch.setattr(hs, "list_harnesses", lambda: ["claude"])
    monkeypatch.setattr(hs, "plan", lambda h: {"ok": True})
    assert dash.get("/api/harness").status_code == 200
    assert dash.get("/api/harness/claude/plan").status_code == 200
    assert dash.get("/api/harness/nope/plan").status_code == 404


def test_models_switch_endpoint(dash, monkeypatch):
    import dashboard.api.services.model_service as ms
    monkeypatch.setattr(ms, "switch", lambda p, m: {"ok": True, "provider": p})
    r = dash.post("/api/models/switch", json={"provider": "nvidia", "model": "m1", "password": PW})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_runtime_service_status_and_allowlist(_db_env, monkeypatch):
    from dashboard.api.services import runtime_service as rs
    assert rs.action("explode")["ok"] is False

    class FakeInfo:
        label = "fake"
        session = "sess"

    class FakeRt:
        info = FakeInfo()

        def __init__(self):
            self.calls: list[str] = []

        def status(self):
            return True, "active"

        def start(self):
            self.calls.append("start")
            return True, "started"

        def stop(self):
            self.calls.append("stop")
            return True, "stopped"

    fake = FakeRt()
    monkeypatch.setattr(rs, "_runtime", lambda: fake)
    st = rs.status()
    assert st["running"] is True and st["mode"] == "fake"
    # restart must delegate stop+start (previously asserted `or True` —
    # a tautology that could never fail). The fake has no sleep stub, so
    # action()'s 1s pause runs for real; acceptable once.
    res = rs.action("restart")
    assert res["ok"] is True
    assert fake.calls == ["stop", "start"]


def test_dc_change_port_flow(tmp_path, monkeypatch):
    import ports_cli as pc
    envf = tmp_path / ".env"
    envf.write_text("DASHBOARD_PORT=8080\n")
    monkeypatch.setattr(pc, "_env_file", lambda: envf)
    monkeypatch.setattr(dc, "_systemd", lambda: False)
    monkeypatch.setattr(dc, "_running", lambda: False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdin, "readline", lambda: "18099\n")
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Confirm, "ask", staticmethod(lambda *a, **k: True))
    assert dc.cmd_change_port(None) == 0
    assert "DASHBOARD_PORT=18099" in envf.read_text()
    # Invalid port.
    monkeypatch.setattr(sys.stdin, "readline", lambda: "bogus\n")
    assert dc.cmd_change_port(None) == 1
    # Unchanged.
    monkeypatch.setattr(pc, "get_dashboard_port", lambda: 18099)
    monkeypatch.setattr(sys.stdin, "readline", lambda: "18099\n")
    assert dc.cmd_change_port(None) == 0
