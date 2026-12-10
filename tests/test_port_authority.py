"""Regression tests for the single-authority port system.

Pins the acceptance criteria: a custom selection (9000/9001) persists
across reinstall/setup invocations, every resolver agrees on it, harness
setup targets it, launchers inject it, occupied/invalid input is explicit
(never a silent fallback), and unrelated .env settings survive.
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from harness import core as hc  # noqa: E402

import setup.core as core  # noqa: E402
import setup.wizard as wizard  # noqa: E402


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Isolate .env + ports_state.json under tmp_path."""
    monkeypatch.delenv("ATLAS_ENV_FILE", raising=False)
    monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
    monkeypatch.delenv("LISTEN_PORT", raising=False)
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)
    monkeypatch.delenv("ATLAS_PROXY_URL", raising=False)
    return tmp_path


def _bind(port: int = 0) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


def _free_port() -> int:
    s = _bind(0)
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------
# 9000/9001 persistence + agreement across resolvers
# ---------------------------------------------------------------------------
def test_custom_ports_persist_across_reinstall(isolated):
    repo = isolated
    core.persist_port(repo, "LISTEN_PORT", 9000)
    core.persist_port(repo, "DASHBOARD_PORT", 9001)

    env_text = (repo / ".env").read_text()
    assert "LISTEN_PORT=9000" in env_text
    assert "DASHBOARD_PORT=9001" in env_text
    assert core.proxy_port(repo) == 9000
    assert core.dashboard_port(repo) == 9001

    state = json.loads((repo / "data" / "ports_state.json").read_text())
    assert state["proxy"]["active_port"] == 9000
    assert state["dashboard"]["active_port"] == 9001

    # Re-running the ensure step (the reinstall path) keeps the selection.
    assert core.ensure_proxy_port(repo) == (9000, False) or core.proxy_port(repo) == 9000
    assert core.ensure_dashboard_port(repo) == (9001, False) or core.dashboard_port(repo) == 9001
    assert "LISTEN_PORT=9000" in (repo / ".env").read_text()
    assert "DASHBOARD_PORT=9001" in (repo / ".env").read_text()


def test_ensure_never_silently_scans_off_a_custom_port(isolated):
    repo = isolated
    held = _bind(_free_port())
    held_port = held.getsockname()[1]
    try:
        core.persist_port(repo, "LISTEN_PORT", held_port)
        # Occupied right now (e.g. the running Atlas itself): the choice is
        # kept verbatim — never scanned to held_port+1, never reverted.
        chosen, _changed = core.ensure_proxy_port(repo)
        assert chosen == held_port
        assert held_port not in (chosen + 1,)
        assert core.proxy_port(repo) == held_port
    finally:
        held.close()


def test_harness_base_url_uses_selected_port(isolated, monkeypatch):
    repo = isolated
    core.persist_port(repo, "LISTEN_PORT", 9000)
    # An ambient stale shell var must not override the persisted selection.
    monkeypatch.setenv("LISTEN_PORT", "8788")
    assert hc.get_atlas_base_url(repo) == "http://127.0.0.1:9000"
    # All three adapters derive from this one resolver. The no-arg form
    # resolves the repo from the harness package location, so point it at
    # the install under test via ATLAS_ENV_FILE (the npm-install shape).
    monkeypatch.setenv("ATLAS_ENV_FILE", str(repo / ".env"))
    from harness.claude import ClaudeAdapter  # noqa: F401  (import sanity)
    from harness.codex import _provider_base_url
    from harness.hermes import _openai_base
    assert _provider_base_url() == "http://127.0.0.1:9000/v1"
    assert _openai_base() == "http://127.0.0.1:9000/v1"


def test_dotenv_priority_over_ambient_env(isolated, monkeypatch):
    repo = isolated
    (repo / ".env").write_text("LISTEN_PORT=9000\n")
    monkeypatch.setenv("LISTEN_PORT", "8788")
    assert core.proxy_port(repo) == 9000
    assert hc.get_atlas_base_url(repo) == "http://127.0.0.1:9000"


# ---------------------------------------------------------------------------
# Installer PORTS section
# ---------------------------------------------------------------------------
def test_wizard_ports_section_persists_and_reports(isolated, monkeypatch):
    repo = isolated
    answers = iter(["9000", "9001"])
    monkeypatch.setattr(wizard.Prompt, "ask",
                        staticmethod(lambda *a, **k: next(answers)))
    proxy_p, dash_p = wizard._ports_section(repo)
    assert (proxy_p, dash_p) == (9000, 9001)
    env_text = (repo / ".env").read_text()
    assert "LISTEN_PORT=9000" in env_text
    assert "DASHBOARD_PORT=9001" in env_text
    state = json.loads((repo / "data" / "ports_state.json").read_text())
    assert state["proxy"]["active_port"] == 9000
    assert state["dashboard"]["active_port"] == 9001


def test_wizard_ports_section_keeps_existing_custom_ports(isolated, monkeypatch):
    repo = isolated
    core.persist_port(repo, "LISTEN_PORT", 9000)
    core.persist_port(repo, "DASHBOARD_PORT", 9001)
    # Pressing Enter (defaults = current values) must keep 9000/9001.
    monkeypatch.setattr(wizard.Prompt, "ask",
                        staticmethod(lambda *a, **k: k.get("default", "")))
    proxy_p, dash_p = wizard._ports_section(repo)
    assert (proxy_p, dash_p) == (9000, 9001)


def test_wizard_prompt_port_rejects_invalid_and_occupied(isolated, monkeypatch):
    held = _bind(_free_port())
    held_port = held.getsockname()[1]
    free = _free_port()
    answers = iter(["nope", "70000", str(held_port), str(free)])
    monkeypatch.setattr(wizard.Prompt, "ask",
                        staticmethod(lambda *a, **k: next(answers)))
    try:
        assert wizard._prompt_port("Proxy", 8788, 8788) == free
    finally:
        held.close()


# ---------------------------------------------------------------------------
# atlas ports change: .env + state + preservation
# ---------------------------------------------------------------------------
def _load_ports_cli():
    loader = SourceFileLoader("ports_cli_reg", str(REPO / "atlas" / "bin" / "ports_cli.py"))
    spec = importlib.util.spec_from_loader("ports_cli_reg", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ports_cli_reg"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_atlas_ports_change_preserves_env_and_syncs_state(isolated, monkeypatch):
    repo = isolated
    (repo / "proxy").mkdir()
    (repo / "proxy" / "main.py").write_text("# stub\n")
    env_path = repo / ".env"
    env_path.write_text(
        "# keep this comment\nLISTEN_PORT=8788\nDASHBOARD_PORT=8080\n"
        "OPENROUTER_API_KEY=sk-secret-keepme\nCUSTOM_SETTING=keepme\n")
    pc = _load_ports_cli()
    monkeypatch.setattr(pc, "REPO_ROOT", repo)
    monkeypatch.setattr(pc, "_env_file", lambda: env_path)
    monkeypatch.setattr(pc, "_data_dir", lambda: repo / "data")
    monkeypatch.setattr(pc, "_restart_proxy", lambda: True)
    monkeypatch.setattr(pc, "_restart_dashboard", lambda: True)
    monkeypatch.setattr(pc, "_proxy_running", lambda: True)
    monkeypatch.setattr(pc, "_dashboard_running", lambda: True)
    monkeypatch.setattr(pc, "_sync_harnesses", lambda old, new: {})

    assert pc._apply_proxy_port(9000, interactive=False) == 0
    assert pc._apply_dashboard_port(9001, interactive=False) == 0

    text = env_path.read_text()
    assert "LISTEN_PORT=9000" in text
    assert "DASHBOARD_PORT=9001" in text
    assert "OPENROUTER_API_KEY=sk-secret-keepme" in text
    assert "CUSTOM_SETTING=keepme" in text
    assert "# keep this comment" in text
    # setup.core (the installer resolver) reads the same file.
    assert core.proxy_port(repo) == 9000
    assert core.dashboard_port(repo) == 9001
    # State moved with .env (persist-first ordering).
    state = json.loads((repo / "data" / "ports_state.json").read_text())
    assert state["proxy"]["active_port"] == 9000
    assert state["dashboard"]["active_port"] == 9001
    # And harness setup now targets the new port.
    assert hc.get_atlas_base_url(repo) == "http://127.0.0.1:9000"


def test_atlas_ports_occupied_and_invalid_are_explicit(isolated, monkeypatch):
    repo = isolated
    (repo / "proxy").mkdir()
    (repo / "proxy" / "main.py").write_text("# stub\n")
    env_path = repo / ".env"
    env_path.write_text("LISTEN_PORT=8788\nDASHBOARD_PORT=8080\n")
    pc = _load_ports_cli()
    monkeypatch.setattr(pc, "REPO_ROOT", repo)
    monkeypatch.setattr(pc, "_env_file", lambda: env_path)
    monkeypatch.setattr(pc, "_data_dir", lambda: repo / "data")
    monkeypatch.setattr(pc, "_restart_proxy", lambda: True)

    held = _bind(_free_port())
    held_port = held.getsockname()[1]
    try:
        assert pc._apply_proxy_port(held_port, interactive=False) == 1
        assert "9000" not in env_path.read_text()
        assert "LISTEN_PORT=8788" in env_path.read_text()
    finally:
        held.close()
    with pytest.raises(ValueError):
        pc.validate_port(70000)
    with pytest.raises(ValueError):
        pc.validate_port(0)


# ---------------------------------------------------------------------------
# Launchers + health URL + status resolver
# ---------------------------------------------------------------------------
def test_launchers_inject_selected_port(isolated, monkeypatch):
    repo = isolated
    (repo / ".env").write_text("LISTEN_PORT=9000\n")
    monkeypatch.delenv("LISTEN_PORT", raising=False)
    from runtime_pkg.base import proxy_launch_env
    assert proxy_launch_env(repo)["LISTEN_PORT"] == "9000"


def test_health_url_prefers_dotenv_over_stale_bound_port(isolated, monkeypatch):
    repo = isolated
    (repo / ".env").write_text("LISTEN_PORT=9000\n")
    data = repo / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "bound_port").write_text("8788")
    from runtime_pkg.factory import _health_url
    assert _health_url(repo) == "http://127.0.0.1:9000/health"


def test_atlas_status_resolver_reads_dotenv(isolated, monkeypatch):
    repo = isolated
    (repo / ".env").write_text("LISTEN_PORT=9000\n")
    loader = SourceFileLoader("_atlas_cli_ports", str(REPO / "atlas" / "bin" / "atlas"))
    spec = importlib.util.spec_from_loader("_atlas_cli_ports", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_cli_ports"] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "REPO_ROOT", repo)
    host, port = mod._resolve_listen()
    assert port == 9000
    assert mod.get_proxy_url() == "http://127.0.0.1:9000"


# ---------------------------------------------------------------------------
# Dashboard resolvers
# ---------------------------------------------------------------------------
def test_dashboard_config_reads_selected_ports(isolated, monkeypatch):
    repo = isolated
    (repo / "data").mkdir(parents=True, exist_ok=True)
    (repo / ".env").write_text("LISTEN_PORT=9000\nDASHBOARD_PORT=9001\n")
    monkeypatch.setenv("ATLAS_ENV_FILE", str(repo / ".env"))
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)
    monkeypatch.delenv("ATLAS_PROXY_URL", raising=False)
    # Fresh import in a subprocess: config is import-time by design.
    import subprocess
    code = (
        f"import os, sys; sys.path.insert(0, {str(REPO)!r})\n"
        "from dashboard.api.config import APP_PORT, PROXY_BASE\n"
        "print(APP_PORT); print(PROXY_BASE)\n")
    env = {k: v for k, v in os.environ.items()
           if k not in ("DASHBOARD_PORT", "ATLAS_PROXY_URL", "LISTEN_PORT")}
    env["ATLAS_ENV_FILE"] = str(repo / ".env")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=60, env=env)
    assert out.returncode == 0, out.stderr
    # proxy.config logs at import; take the last two lines (ours).
    lines = out.stdout.strip().splitlines()[-2:]
    assert lines[0] == "9001"
    assert lines[1] == "http://127.0.0.1:9000"


def test_dashboard_change_port_syncs_state(isolated, monkeypatch):
    repo = isolated
    env_path = repo / ".env"
    env_path.write_text("DASHBOARD_PORT=8080\nOTHER=keep\n")
    monkeypatch.setenv("ATLAS_DATA_DIR", str(repo / "data"))
    import dashboard.api.config as dcfg
    monkeypatch.setattr(dcfg, "ENV_FILE", env_path, raising=False)
    from dashboard.api.services import system_service
    monkeypatch.setattr(system_service, "ENV_FILE", env_path, raising=False)
    res = system_service.change_port(9001)
    assert res["ok"] is True
    assert "DASHBOARD_PORT=9001" in env_path.read_text()
    assert "OTHER=keep" in env_path.read_text()
    state = json.loads((repo / "data" / "ports_state.json").read_text())
    assert state["dashboard"]["active_port"] == 9001
