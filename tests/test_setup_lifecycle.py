"""Setup/wizard lifecycle coverage: setup/core.py + setup/wizard.py sections.

Pins the wizard's never-crash contract (dashboard section failures never
fail a proxy install), key collection/save semantics, and core path/port
resolution. No subprocesses, no real supervisor: seams are monkeypatched.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from setup import core, wizard  # noqa: E402


# ---------------------------------------------------------------------------
# core: paths, keys, ports, runtime provider
# ---------------------------------------------------------------------------
def test_core_paths(tmp_path):
    assert core.data_dir(tmp_path) == tmp_path / "data"
    assert core.key_file(tmp_path).name == "openroute_keys.txt"
    assert core.runtime_provider_file(tmp_path).name == "runtime_provider.json"
    assert core.log_file(tmp_path).name == "run.log"
    assert core.pid_file(tmp_path).name == "run.pid"
    assert core.venv_python(tmp_path).name.startswith("python")
    assert core.repo_root() == REPO


def test_core_read_append_keys_dedupe_and_perms(tmp_path):
    p = tmp_path / "sub" / "keys.txt"
    assert core.read_keys(p) == []
    assert core.append_keys(p, ["sk-a", "sk-b", "sk-a"]) == 3  # dup within batch kept (dedup is vs file)
    p.write_text("sk-a\nsk-b\n")
    assert core.append_keys(p, ["sk-a"]) == 0
    assert core.read_keys(p) == ["sk-a", "sk-b"]
    assert oct(p.stat().st_mode)[-3:] == "600"
    # Comments/blanks skipped on read.
    p.write_text("sk-a\n# comment\n\nsk-b\n")
    assert core.read_keys(p) == ["sk-a", "sk-b"]


def test_core_key_prefix_ok():
    assert core.key_prefix_ok("sk-or-v1-x") is True
    assert core.key_prefix_ok("nvapi-x") is True
    assert core.key_prefix_ok("bogus") is False


def test_core_proxy_port_priority(tmp_path, monkeypatch):
    # .env is authoritative (it is what every launcher injects); the
    # ambient shell LISTEN_PORT only wins when .env has no opinion.
    monkeypatch.setenv("LISTEN_PORT", "9999")
    envf = core.env_file(tmp_path)
    envf.parent.mkdir(parents=True, exist_ok=True)
    envf.write_text("LISTEN_PORT=7777\n")
    assert core.proxy_port(tmp_path) == 7777
    monkeypatch.delenv("LISTEN_PORT")
    assert core.proxy_port(tmp_path) == 7777
    assert core.health_url(tmp_path).endswith("/health")


def test_core_write_runtime_provider(tmp_path):
    core.write_runtime_provider(tmp_path, "nvidia", "model-x")
    import json
    data = json.loads(core.runtime_provider_file(tmp_path).read_text())
    assert data["provider"] == "nvidia" and data["model"] == "model-x" and "timestamp" in data


def test_core_ensure_data_dirs_and_port(tmp_path, monkeypatch):
    core.ensure_data_dirs(tmp_path)
    assert (tmp_path / "data" / "openrouter_data").is_dir()
    assert (tmp_path / "data" / "proxy_data").is_dir()
    port, changed = core.ensure_proxy_port(tmp_path, 8788)
    assert port >= 8788


def test_core_health_check_unreachable_fast(tmp_path, monkeypatch):
    monkeypatch.setenv("LISTEN_PORT", "59999")
    ok, msg = core.health_check(tmp_path, timeout=0.7)
    assert ok is False and "unhealthy" in msg


def test_core_detect_os_in_set():
    assert core.detect_os() in ("linux", "windows", "darwin", "unknown")


# ---------------------------------------------------------------------------
# wizard: console helpers (no TTY needed)
# ---------------------------------------------------------------------------
def test_wizard_console_and_panels(capsys):
    assert wizard._make_console() is not None
    wizard._panel("[bold]hi[/bold]")
    wizard._section("Keys")
    wizard._intro()
    out = capsys.readouterr().out
    assert "hi" in out and "Keys" in out
    # Brand is exactly ATLAS + tagline (no extra wording).
    assert "ATLAS PROXY" not in out
    assert "Connect your tools" not in out


def test_wizard_save_and_collect_keys(tmp_path, monkeypatch):
    target = core.key_file(tmp_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("sk-existing\n")
    # Existing keys + decline to add more -> returns existing untouched.
    monkeypatch.setattr(wizard.Confirm, "ask", staticmethod(lambda *a, **k: False))
    assert wizard._collect_keys(tmp_path) == ["sk-existing"]
    # Fresh: prompt one good key, decline another.
    target.write_text("")
    answers = iter(["sk-or-newkey"])
    monkeypatch.setattr(wizard.Prompt, "ask", staticmethod(lambda *a, **k: next(answers, "")))
    monkeypatch.setattr(wizard.Confirm, "ask", staticmethod(lambda *a, **k: False))
    keys = wizard._collect_keys(tmp_path)
    assert keys == ["sk-or-newkey"]
    added, total = wizard._save_keys(tmp_path, keys)
    assert (added, total) == (1, 1)


def test_wizard_start_with_supervisor_never_raises(tmp_path):
    class Boom:
        def start_proxy(self, repo):
            raise RuntimeError("nope")
    ok, msg = wizard._start_with_supervisor(tmp_path, Boom())
    assert ok is False and "supervisor start failed" in msg

    class Fine:
        def start_proxy(self, repo):
            return True, "started"
    assert wizard._start_with_supervisor(tmp_path, Fine()) == (True, "started")


def test_wizard_verify_paths(tmp_path, monkeypatch):
    kf = core.key_file(tmp_path)
    kf.parent.mkdir(parents=True, exist_ok=True)
    kf.write_text("sk-a\nsk-b\n")
    monkeypatch.setattr(core, "health_check", lambda repo, timeout=15.0: (True, "ok"))
    ok, msg = wizard._verify(tmp_path, 2)
    assert ok is True and "2 key(s)" in msg
    ok2, msg2 = wizard._verify(tmp_path, 5)
    assert ok2 is False and "expected 5" in msg2
    monkeypatch.setattr(core, "health_check", lambda repo, timeout=15.0: (False, "down"))
    ok3, msg3 = wizard._verify(tmp_path, 1)
    assert ok3 is False and "not healthy" in msg3


def test_wizard_dashboard_section_declined(tmp_path, monkeypatch):
    monkeypatch.setattr(wizard.Confirm, "ask", staticmethod(lambda *a, **k: False))
    res = wizard._dashboard_section(tmp_path, REPO / ".venv/bin/python")
    assert res == {"wanted": False, "ok": False, "detail": "declined"}


def test_wizard_dashboard_section_admin_failure_never_raises(tmp_path, monkeypatch):
    # Confirm=True on the initial "Configure the dashboard now?" — the
    # retry loop asks again only for recoverable password errors; a
    # generic failure message loops through the same retry/skip offer.
    # First call fails recoverably, second (after retry) also fails, and
    # the test ends by declining the retry via Confirm sequence below.
    import setup.dashboard_setup as dash
    monkeypatch.setattr(dash, "ensure_admin", lambda *a, **k: (False, "pw mismatch"))
    answers = iter([True, False])  # configure? yes -> try again? no (skip)
    monkeypatch.setattr(wizard.Confirm, "ask",
                        staticmethod(lambda *a, **k: next(answers, False)))
    res = wizard._dashboard_section(tmp_path, REPO / ".venv/bin/python")
    assert res["wanted"] is True and res["ok"] is False
    assert res["detail"] == "skipped by user"


def test_wizard_dashboard_password_mismatch_retries(capsys, tmp_path, monkeypatch):
    """Mismatch shows the exact short line, then re-prompts (never abandons)."""
    import setup.dashboard_setup as dash
    calls = {"n": 0}

    def flaky_ensure(repo, py, prompt_fn):
        calls["n"] += 1
        if calls["n"] == 1:
            return False, "passwords did not match"
        return True, "admin created"

    monkeypatch.setattr(dash, "ensure_admin", flaky_ensure)
    monkeypatch.setattr(dash, "start_detached", lambda repo, py: (False, "nope", None))
    answers = iter([True,   # configure dashboard?
                    True,   # try again after mismatch?
                    False])  # start dashboard now? no
    monkeypatch.setattr(wizard.Confirm, "ask",
                        staticmethod(lambda *a, **k: next(answers, False)))
    res = wizard._dashboard_section(tmp_path, REPO / ".venv/bin/python")
    out = capsys.readouterr().out
    assert "Passwords don't match." in out
    assert "Could not set up the dashboard admin" not in out
    assert calls["n"] == 2
    assert res["detail"] == "configured, not started"


# ---------------------------------------------------------------------------
# wizard CLI picker (regression: single pick passed a bare string to
# harness dispatch, which only accepted list/namespace -> usage + exit 2,
# so picking Claude/Codex/Hermes individually configured nothing)
# ---------------------------------------------------------------------------
def test_wizard_cli_picker_single_pick_dispatches_list(tmp_path, monkeypatch):
    calls = []

    def fake_dispatch(args, auto=False):
        calls.append((args, auto))
        return 0

    import types as _types
    fake_pkg = _types.ModuleType("harness")
    fake_pkg.dispatch = fake_dispatch
    monkeypatch.setitem(sys.modules, "harness", fake_pkg)
    monkeypatch.setattr(wizard.Prompt, "ask", staticmethod(lambda *a, **k: "1"))

    wizard._cli_picker_section(tmp_path, REPO / ".venv/bin/python")

    assert calls == [(["claude"], False)]


def test_wizard_cli_picker_all_dispatches_each_with_auto(tmp_path, monkeypatch):
    calls = []

    def fake_dispatch(args, auto=False):
        calls.append((args, auto))
        return 0

    import types as _types
    fake_pkg = _types.ModuleType("harness")
    fake_pkg.dispatch = fake_dispatch
    monkeypatch.setitem(sys.modules, "harness", fake_pkg)
    monkeypatch.setattr(wizard.Prompt, "ask", staticmethod(lambda *a, **k: "4"))

    wizard._cli_picker_section(tmp_path, REPO / ".venv/bin/python")

    assert calls == [(["claude"], True), (["codex"], True), (["hermes"], True)]


def test_harness_dispatch_accepts_bare_string(monkeypatch):
    """dispatch("claude") must configure claude’s adapter, not print usage."""
    from harness import core as harness_core

    seen = []

    class FakeAdapter:
        name = "claude"
        display = "Claude Code"
        verify_cmd = ""

        def detect(self):
            return True, "ok"

        def inspect_and_plan(self):
            return type("R", (), {"changes": [], "summary": [],
                                  "env_notes": []})()

    def fake_load(harness):
        seen.append(harness)
        return FakeAdapter()

    # detect() reports installed, then the not-auto branch asks
    # "Reconfigure it now?" — answer no so dispatch exits 0 having loaded
    # the right adapter, without touching any real config.
    monkeypatch.setattr(harness_core, "_load_adapter", fake_load)
    monkeypatch.setattr(harness_core, "_install_signal_handlers", lambda: None)
    monkeypatch.setattr(harness_core, "_confirm", lambda prompt: False)
    rc = harness_core.dispatch("claude")
    assert seen == ["claude"]
    assert rc == 0  # was 2 (usage exit) when a bare string resolved to None


def test_wizard_dashboard_section_configured_not_started(tmp_path, monkeypatch):
    answers = iter([True, False])  # configure yes, start no
    monkeypatch.setattr(wizard.Confirm, "ask", staticmethod(lambda *a, **k: next(answers, True)))
    import setup.dashboard_setup as dash
    monkeypatch.setattr(dash, "ensure_admin", lambda *a, **k: (True, "created"))
    monkeypatch.setattr(dash, "dashboard_config", lambda repo, py: {"host": "127.0.0.1", "port": 8080})
    res = wizard._dashboard_section(tmp_path, REPO / ".venv/bin/python")
    assert res["detail"] == "configured, not started"


# ---------------------------------------------------------------------------
# wizard run loop (supervisor/keys/dashboard seams mocked)
# ---------------------------------------------------------------------------
def test_wizard_run_no_keys_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(wizard, "_ports_section", lambda repo: (8788, 8080))
    monkeypatch.setattr(wizard, "_pick_provider", lambda repo=None: "openrouter")
    monkeypatch.setattr(wizard, "_collect_keys", lambda repo: [])
    assert wizard.run_wizard(tmp_path, REPO / ".venv/bin/python") == 1


def test_wizard_run_start_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(wizard, "_ports_section", lambda repo: (8788, 8080))
    monkeypatch.setattr(wizard, "_pick_provider", lambda repo=None: "openrouter")
    monkeypatch.setattr(wizard, "_collect_keys", lambda repo: ["sk-x"])
    monkeypatch.setattr(wizard, "_save_keys", lambda repo, keys: (1, 1))
    monkeypatch.setattr(core, "write_runtime_provider", lambda *a, **k: None)
    monkeypatch.setattr(wizard, "_start_and_verify_selected",
                        lambda repo, py, provider, n, key_path: (False, "boom"))
    assert wizard.run_wizard(tmp_path, REPO / ".venv/bin/python") == 1


def test_wizard_run_happy_path(tmp_path, monkeypatch):
    monkeypatch.setattr(wizard, "_ports_section", lambda repo: (8788, 8080))
    monkeypatch.setattr(wizard, "_pick_provider", lambda repo=None: "openrouter")
    monkeypatch.setattr(wizard, "_collect_keys", lambda repo: ["sk-x"])
    monkeypatch.setattr(wizard, "_save_keys", lambda repo, keys: (1, 1))
    monkeypatch.setattr(core, "write_runtime_provider", lambda *a, **k: None)
    monkeypatch.setattr(wizard, "_start_and_verify_selected",
                        lambda repo, py, provider, n, key_path: (True, "ok"))
    monkeypatch.setattr(wizard, "_os_module", lambda: object())
    monkeypatch.setattr(wizard, "_dashboard_section", lambda repo, py: {"wanted": False, "ok": False})
    monkeypatch.setattr(wizard, "_cli_picker_section", lambda repo, py: [])
    monkeypatch.setattr(wizard, "_install_cli_shim", lambda repo, osmod: (True, "Installed CLI wrapper: x"))
    monkeypatch.delenv("ATLAS_NPM_INSTALL", raising=False)
    monkeypatch.setattr(wizard.Confirm, "ask", staticmethod(lambda *a, **k: False))
    assert wizard.run_wizard(tmp_path, REPO / ".venv/bin/python") == 0


def test_wizard_main_help_and_bootstrap_failure(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["wizard", "--help"])
    assert wizard.main() == 0

    def boom(repo):
        raise RuntimeError("no venv")
    monkeypatch.setattr(core, "bootstrap", boom)
    monkeypatch.setattr(sys, "argv", ["wizard"])
    assert wizard.main() == 1


# ---------------------------------------------------------------------------
# core bootstrap subprocess seams + port helpers
# ---------------------------------------------------------------------------
def test_core_bootstrap_paths(tmp_path, monkeypatch):
    # venv already exists + deps importable -> returns venv python, no subprocess.
    venv_py = core.venv_python(tmp_path)
    venv_py.parent.mkdir(parents=True, exist_ok=True)
    venv_py.write_text("#!/bin/sh\n")
    monkeypatch.setattr(core, "deps_importable", lambda repo, py: True)
    assert core.bootstrap(tmp_path) == venv_py
    # deps not importable -> install_requirements path.
    monkeypatch.setattr(core, "deps_importable", lambda repo, py: False)
    monkeypatch.setattr(core, "install_requirements", lambda repo, py, quiet=True: True)
    assert core.bootstrap(tmp_path) == venv_py
    monkeypatch.setattr(core, "install_requirements", lambda repo, py, quiet=True: False)
    with pytest.raises(RuntimeError):
        core.bootstrap(tmp_path)


def test_core_create_venv_and_install_requirements(tmp_path, monkeypatch):

    class R:
        returncode = 0

    calls = []
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: calls.append(a) or R())
    # venv python missing -> create_venv shells out (mocked run, still missing -> False)
    assert core.create_venv(tmp_path) is False
    # requirements missing -> False without shelling.
    assert core.install_requirements(tmp_path, core.venv_python(tmp_path)) is False
    (tmp_path / "requirements.txt").write_text("fastapi\n")
    assert core.install_requirements(tmp_path, core.venv_python(tmp_path)) is True
    # deps_importable False on nonzero rc / exception.
    monkeypatch.setattr(core.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 1})())
    assert core.deps_importable(tmp_path, core.venv_python(tmp_path)) is False


def test_core_find_available_port_and_env_writes(tmp_path, monkeypatch):
    port, changed = core.find_available_port(59990)
    assert port == 59990 and changed is False
    core.write_env_port(tmp_path, "LISTEN_PORT", 9876)
    assert "LISTEN_PORT=9876" in core.env_file(tmp_path).read_text()
    core.write_env_port(tmp_path, "LISTEN_PORT", 9877)
    text = core.env_file(tmp_path).read_text()
    assert text.count("LISTEN_PORT=") == 1 and "9877" in text
    assert core._can_bind("127.0.0.1", 59991) is True
    assert core.is_port_in_use("127.0.0.1", 59991) is False


def test_core_env_priority(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_ENV_FILE", str(tmp_path / "explicit.env"))
    assert core.env_file(tmp_path) == tmp_path / "explicit.env"
    monkeypatch.delenv("ATLAS_ENV_FILE")
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path / "extdata"))
    assert core.env_file(tmp_path) == tmp_path / "extdata" / ".env"
    assert core.data_dir(tmp_path) == tmp_path / "extdata"
    monkeypatch.delenv("ATLAS_DATA_DIR")
    assert core.env_file(tmp_path) == tmp_path / ".env"
