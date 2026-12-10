"""Coverage for setup/dashboard_setup.py + atlas/bin/ports_cli.py pure paths.

Subprocess/supervisor seams are monkeypatched; no real processes are
started and no service is touched (env/ports are redirected to tmp).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import ports_cli as pc  # noqa: E402

from setup import dashboard_setup as ds  # noqa: E402

PY = REPO / ".venv" / "bin" / "python"


# ---------------------------------------------------------------------------
# dashboard_setup
# ---------------------------------------------------------------------------
def test_ds_paths_and_config(tmp_path, monkeypatch):
    assert ds.dashboard_pid_file(tmp_path) == tmp_path / "data/dashboard.pid"
    assert ds.dashboard_log_file(tmp_path) == tmp_path / "data/dashboard.log"
    cfg = ds._base_url({"host": "127.0.0.1", "port": 8080})
    assert cfg == "http://127.0.0.1:8080"
    assert ds._base_url({"host": "0.0.0.0", "port": 9}) == "http://127.0.0.1:9"
    assert ds._base_url({"host": "", "port": 9}) == "http://127.0.0.1:9"
    # dashboard_config without .env -> defaults (import may succeed on repo).
    c = ds.dashboard_config(REPO, PY)
    assert c["host"] and int(c["port"]) > 0


def test_ds_port_in_use_free_port():
    assert ds.port_in_use("127.0.0.1", 59998, timeout=0.3) is False


def test_ds_health_check_unreachable(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "dashboard_config", lambda repo, py: {"host": "127.0.0.1", "port": 59997})
    ok, msg = ds.health_check(tmp_path, timeout=0.8)
    assert ok is False and "unhealthy" in msg


def test_ds_ensure_admin_existing_short_circuit(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "admin_exists", lambda repo, py: True)

    def boom(_label):
        raise AssertionError("must not prompt when admin exists")

    assert ds.ensure_admin(tmp_path, PY, boom) == (True, "already exists")


def test_ds_ensure_admin_no_password_and_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "admin_exists", lambda repo, py: False)
    assert ds.ensure_admin(tmp_path, PY, lambda _l: "") == (False, "no password entered")
    answers = iter(["pw-one-long", "pw-two-long"])
    ok, msg = ds.ensure_admin(tmp_path, PY, lambda _l: next(answers))
    assert ok is False and "match" in msg


def test_ds_ensure_admin_weak_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "admin_exists", lambda repo, py: False)
    answers = iter(["short", "short"])
    ok, msg = ds.ensure_admin(tmp_path, PY, lambda _l: next(answers))
    assert ok is False and msg


def test_ds_create_admin_subprocess_failure(tmp_path):
    ok, msg = ds._create_admin(tmp_path, Path("/nonexistent/python-bin"), "pw")
    assert ok is False and "could not run" in msg


def test_ds_already_running_stale_pid(tmp_path):
    pidf = ds.dashboard_pid_file(tmp_path)
    pidf.parent.mkdir(parents=True, exist_ok=True)
    pidf.write_text("99999999")
    assert ds._already_running(tmp_path) is False
    assert not pidf.exists()
    assert ds._already_running(tmp_path) is False  # missing file


def test_ds_ensure_frontend_built_noop_when_present(tmp_path):
    web = tmp_path / "dashboard" / "web" / "dist"
    web.mkdir(parents=True)
    (web / "index.html").write_text("<html></html>")
    ds._ensure_frontend_built(tmp_path)  # must not raise / shell out


def test_ds_start_detached_already_running(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_already_running", lambda repo: True)
    assert ds.start_detached(tmp_path, PY) == (True, "dashboard already running", None)


def test_ds_start_detached_port_conflict_unhealthy(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "_already_running", lambda repo: False)
    monkeypatch.setattr(ds, "_ensure_frontend_built", lambda repo: None)
    monkeypatch.setattr(ds, "dashboard_config", lambda repo, py: {"host": "127.0.0.1", "port": 59996})
    monkeypatch.setattr(ds, "port_in_use", lambda h, p, timeout=1.0: True)
    monkeypatch.setattr(ds, "health_check", lambda repo, timeout=20.0: (False, "down"))
    ok, msg, pid = ds.start_detached(tmp_path, PY)
    assert ok is False and "in use" in msg and pid is None


def test_ds_launch_detached_missing_binary(tmp_path):
    with pytest.raises((FileNotFoundError, OSError)):
        ds.launch_detached(["/nonexistent/atlas-bin-xyz"], cwd=str(tmp_path),
                           log_file=tmp_path / "out.log")


# ---------------------------------------------------------------------------
# ports_cli
# ---------------------------------------------------------------------------
@pytest.fixture()
def ports_env(tmp_path, monkeypatch):
    envf = tmp_path / ".env"
    envf.write_text("LISTEN_PORT=9001\nDASHBOARD_PORT=9002\nOTHER=keep\n")
    monkeypatch.setattr(pc, "_env_file", lambda: envf)
    monkeypatch.setattr(pc, "_data_dir", lambda: tmp_path)
    monkeypatch.delenv("LISTEN_PORT", raising=False)
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)
    return tmp_path, envf


def test_pc_port_resolution(ports_env):
    assert pc.get_proxy_port() == 9001
    assert pc.get_dashboard_port() == 9002
    assert pc.proxy_base_url(9001) == "http://127.0.0.1:9001/v1"
    assert pc.dashboard_url(9002) == "http://127.0.0.1:9002"


def test_pc_validate_port():
    pc.validate_port(1)
    pc.validate_port(65535)
    with pytest.raises(ValueError):
        pc.validate_port(0)
    with pytest.raises(ValueError):
        pc.validate_port(70000)


def test_pc_is_port_occupied_free():
    assert pc.is_port_occupied(59995) is False


def test_pc_write_env_port_preserves_others(ports_env):
    _tmp, envf = ports_env
    pc._write_env_port("LISTEN_PORT", 9100)
    text = envf.read_text()
    assert "LISTEN_PORT=9100" in text
    assert "DASHBOARD_PORT=9002" in text and "OTHER=keep" in text
    assert oct(envf.stat().st_mode)[-3:] == "600"
    # New key appended.
    pc._write_env_port("NEW_KEY", 1234)
    assert "NEW_KEY=1234" in envf.read_text()


def test_pc_update_state(ports_env):
    pc._update_state(new_proxy_port=9100, new_dashboard_port=9101)
    state = json.loads((ports_env[0] / "ports_state.json").read_text())
    assert state["proxy"]["active_port"] == 9100
    assert state["dashboard"]["active_port"] == 9101
    assert "codex" in state["harnesses"]


def test_pc_colour_helpers():
    assert pc.dim("x").startswith("[dim]")
    assert "x" in pc.green("x") and "x" in pc.red("x") and "x" in pc.yellow("x")


def test_pc_show_config(ports_env, capsys):
    assert pc.show_config() == 0
    out = capsys.readouterr().out
    assert "9001" in out and "9002" in out


def test_pc_prompt_port_validation(monkeypatch):
    monkeypatch.setattr(pc.Prompt, "ask", staticmethod(lambda *a, **k: "notaport"))
    assert pc._prompt_port(9001, "Proxy") is None
    monkeypatch.setattr(pc.Prompt, "ask", staticmethod(lambda *a, **k: "9001"))
    assert pc._prompt_port(9001, "Proxy") is None  # unchanged


def test_pc_apply_proxy_port_occupied(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "is_port_occupied", lambda port, host=pc.HOST: True)
    assert pc._apply_proxy_port(12345, interactive=False) == 1


def test_pc_apply_dashboard_port_same(ports_env, capsys):
    assert pc._apply_dashboard_port(9002, interactive=False) == 0


# ---------------------------------------------------------------------------
# ports_cli apply / restart paths (supervisor seams mocked — no real restarts)
# ---------------------------------------------------------------------------
class _FakeRuntime:
    def __init__(self, stop_ok=True, start_ok=True):
        self.stop_ok, self.start_ok = stop_ok, start_ok
        self.calls = []

    def stop(self):
        self.calls.append("stop")
        return self.stop_ok, "stopped" if self.stop_ok else "stop failed"

    def start(self):
        self.calls.append("start")
        return self.start_ok, "started" if self.start_ok else "start failed"


def test_pc_restart_proxy_paths(ports_env, monkeypatch):
    rt = _FakeRuntime()
    monkeypatch.setattr(pc, "_get_runtime", lambda: rt)
    monkeypatch.setattr(pc, "_proxy_running", lambda: True)
    monkeypatch.setattr(pc.time, "sleep", lambda *_a: None)
    assert pc._restart_proxy() is True and rt.calls == ["stop", "start"]

    rt2 = _FakeRuntime(stop_ok=False)
    monkeypatch.setattr(pc, "_get_runtime", lambda: rt2)
    assert pc._restart_proxy() is False

    def boom():
        raise RuntimeError("no runtime")
    monkeypatch.setattr(pc, "_get_runtime", boom)
    assert pc._restart_proxy() is False


def test_pc_apply_proxy_port_happy_path(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "is_port_occupied", lambda port, host=pc.HOST: False)
    monkeypatch.setattr(pc, "_restart_proxy", lambda: True)
    monkeypatch.setattr(pc, "_proxy_running", lambda: True)
    monkeypatch.setattr(pc, "_sync_harnesses", lambda old, new: {"claude": "updated"})
    assert pc._apply_proxy_port(9100, interactive=False) == 0
    assert "LISTEN_PORT=9100" in ports_env[1].read_text()


def test_pc_apply_proxy_port_restart_failure(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "is_port_occupied", lambda port, host=pc.HOST: False)
    monkeypatch.setattr(pc, "_restart_proxy", lambda: False)
    assert pc._apply_proxy_port(9101, interactive=False) == 1


def test_pc_apply_dashboard_port_happy_and_failure(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "is_port_occupied", lambda port, host=pc.HOST: False)
    monkeypatch.setattr(pc, "_restart_dashboard", lambda: True)
    monkeypatch.setattr(pc, "_dashboard_running", lambda: True)
    assert pc._apply_dashboard_port(9102, interactive=False) == 0
    assert "DASHBOARD_PORT=9102" in ports_env[1].read_text()
    monkeypatch.setattr(pc, "_restart_dashboard", lambda: False)
    assert pc._apply_dashboard_port(9103, interactive=False) == 1


def test_pc_apply_both_ports(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "is_port_occupied", lambda port, host=pc.HOST: False)
    monkeypatch.setattr(pc, "_restart_proxy", lambda: True)
    monkeypatch.setattr(pc, "_restart_dashboard", lambda: True)
    monkeypatch.setattr(pc, "_proxy_running", lambda: True)
    monkeypatch.setattr(pc, "_dashboard_running", lambda: True)
    monkeypatch.setattr(pc, "_sync_harnesses", lambda old, new: {})
    assert pc._apply_both_ports(9200, 9201, interactive=False) == 0
    text = ports_env[1].read_text()
    assert "LISTEN_PORT=9200" in text and "DASHBOARD_PORT=9201" in text
    # No-op when already at requested values.
    assert pc._apply_both_ports(9200, 9201, interactive=False) == 0


def test_pc_reset_ports(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "is_port_occupied", lambda port, host=pc.HOST: False)
    monkeypatch.setattr(pc, "_restart_proxy", lambda: True)
    monkeypatch.setattr(pc, "_restart_dashboard", lambda: True)
    monkeypatch.setattr(pc, "_proxy_running", lambda: True)
    monkeypatch.setattr(pc, "_dashboard_running", lambda: True)
    monkeypatch.setattr(pc, "_sync_harnesses", lambda old, new: {})
    assert pc._reset_ports(interactive=False) == 0
    text = ports_env[1].read_text()
    assert "LISTEN_PORT=8788" in text and "DASHBOARD_PORT=8080" in text


def test_pc_restart_dashboard_cli_fallback(ports_env, monkeypatch):
    """Non-systemd host: restart via `atlas dashboard stop/start`."""
    monkeypatch.setattr(pc.shutil, "which", lambda name: None)
    monkeypatch.setattr(pc, "_dashboard_running", lambda: True)
    done = []

    class R:
        returncode = 0
        stderr = ""

    def fake_run(cmd, timeout=60):
        done.append(cmd)
        return R()

    monkeypatch.setattr(pc, "_run", fake_run)
    assert pc._restart_dashboard() is True
    assert len(done) == 2


# ---------------------------------------------------------------------------
# ports_cli dispatch + interactive menu + harness sync (seams mocked)
# ---------------------------------------------------------------------------
class _Args:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def test_pc_dispatch_show_and_unknown(ports_env, monkeypatch, capsys):
    monkeypatch.setattr(pc, "show_config", lambda: 0)
    assert pc.dispatch(_Args(ports_command="show")) == 0
    assert pc.dispatch(_Args(ports_command="bogus")) == 2


def test_pc_dispatch_proxy_and_dashboard_direct(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "_apply_proxy_port", lambda port, interactive=True: 7)
    monkeypatch.setattr(pc, "_apply_dashboard_port", lambda port, interactive=True: 8)
    assert pc.dispatch(_Args(ports_command="proxy", port=9100)) == 7
    assert pc.dispatch(_Args(ports_command="dashboard", port=9101)) == 8
    # set without both ports -> usage error 2
    assert pc.dispatch(_Args(ports_command="set", proxy_port=9100, dashboard_port=None)) == 2
    monkeypatch.setattr(pc, "_apply_both_ports", lambda p, d, interactive=True: 9)
    assert pc.dispatch(_Args(ports_command="set", proxy_port=9100, dashboard_port=9101)) == 9


def test_pc_dispatch_interactive_entries(ports_env, monkeypatch):
    monkeypatch.setattr(pc, "_prompt_port", lambda cur, label: 9350)
    monkeypatch.setattr(pc, "_apply_proxy_port", lambda port, interactive=True: 5)
    assert pc.dispatch(_Args(ports_command="proxy", port=None)) == 5
    monkeypatch.setattr(pc, "_prompt_port", lambda cur, label: None)
    assert pc.dispatch(_Args(ports_command="proxy", port=None)) == 0


def test_pc_interactive_menu_exit_and_view(ports_env, monkeypatch):
    choices = iter(["4", "5"])
    monkeypatch.setattr(pc.Prompt, "ask", staticmethod(lambda *a, **k: next(choices)))
    monkeypatch.setattr(pc, "show_config", lambda: 0)
    assert pc._interactive_menu() == 0
    # EOF exits cleanly.
    def eof(*a, **k):
        raise EOFError
    monkeypatch.setattr(pc.Prompt, "ask", staticmethod(eof))
    assert pc._interactive_menu() == 0


def test_pc_interactive_menu_change_proxy(ports_env, monkeypatch):
    monkeypatch.setattr(pc.Prompt, "ask", staticmethod(lambda *a, **k: "1"))
    monkeypatch.setattr(pc, "_prompt_port", lambda cur, label: 9400)
    monkeypatch.setattr(pc, "_apply_proxy_port", lambda port, interactive=True: 3)
    assert pc._interactive_menu() == 3


def test_pc_sync_harnesses_skip_and_update(ports_env, monkeypatch, tmp_path):
    """Fake harness.core module: one already on the new port (skip), one updated.

    The middle harness sits on neither the old nor the new port (a partial
    earlier change stranded it) — it must be repaired onto the new port,
    not skipped forever.
    """
    import types as _types

    change = _types.SimpleNamespace(path=tmp_path / "cfg.toml", new_content="x", mode=0o600)
    plan = _types.SimpleNamespace(changes=[change])

    class Adapter:
        def __init__(self, hid):
            self.hid = hid

        def config_state(self):
            if self.hid == "skipme":
                return {"endpoint": "http://127.0.0.1:9100/v1", "points_at_proxy": True}
            if self.hid == "stranded":
                return {"endpoint": "http://127.0.0.1:1111/v1", "points_at_proxy": True}
            return {"endpoint": "http://127.0.0.1:9001/v1", "points_at_proxy": True}

        def inspect_and_plan(self):
            return plan

        def verify(self):
            return True, "ok"

    fake_core = _types.ModuleType("harness.core")
    fake_core._load_adapter = lambda hid: Adapter(hid)
    fake_core.get_configured_harnesses = lambda: ["skipme", "stranded", "upd"]
    fake_core.record_harness_configured = lambda hid, port: None
    fake_core._backup = lambda changes: None
    fake_core._atomic_write = lambda path, content, mode: path.write_text(content)
    class _Journal:
        def record(self, change):
            pass
    fake_core._RollbackJournal = _Journal
    fake_core._rollback = lambda msg, journal=None: None
    fake_core._set_ctx_journal = lambda journal, harness="": None
    pkg = _types.ModuleType("harness")
    pkg.core = fake_core
    monkeypatch.setitem(sys.modules, "harness", pkg)
    monkeypatch.setitem(sys.modules, "harness.core", fake_core)

    out = pc._sync_harnesses(9001, 9100)
    assert "skipping" in out["skipme"]
    assert "updated" in out["stranded"]
    assert "updated" in out["upd"]


def test_pc_sync_harnesses_no_module(ports_env, monkeypatch):
    monkeypatch.setitem(sys.modules, "harness.core", None)  # forces ImportError path? (may import None)
    out = pc._sync_harnesses(9001, 9100)
    assert isinstance(out, dict)
