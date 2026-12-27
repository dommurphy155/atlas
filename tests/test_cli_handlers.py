"""Coverage: atlas/bin/atlas handlers + atlas/bin/switch.py pure paths.

Runtime/supervisor/installer seams are monkeypatched — no real service
is started, stopped, or restarted. The CLI module is loaded by path
(extensionless) exactly as test_packaging does.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))
sys.path.insert(0, str(REPO / "atlas"))


@pytest.fixture(scope="module")
def cli():
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader("_atlas_cli_cov", str(REPO / "atlas" / "bin" / "atlas"))
    spec = importlib.util.spec_from_loader("_atlas_cli_cov", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_cli_cov"] = mod
    loader.exec_module(mod)
    return mod


class FakeInfo:
    label = "fake-runtime"
    session = "fake-session"


class FakeRuntime:
    def __init__(self, stop_ok=True, start_ok=True, running=True, msg="active"):
        self.info = FakeInfo()
        self._stop_ok, self._start_ok = stop_ok, start_ok
        self._running, self._msg = running, msg
        self.calls = []

    def status(self):
        return self._running, self._msg

    def start(self):
        self.calls.append("start")
        return self._start_ok, "started" if self._start_ok else "start failed"

    def stop(self):
        self.calls.append("stop")
        return self._stop_ok, "stopped" if self._stop_ok else "stop failed"

    def logs(self, follow=True):
        self.calls.append("logs")
        return 0


def _args(**kw):
    return SimpleNamespace(**kw)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def test_cli_colour_and_run_helpers(cli, monkeypatch):
    assert cli.green("x") == "[green]x[/green]"
    assert cli.checkmark(True) == "[green]✔[/green]"
    assert cli.warn("w").startswith("[yellow]")
    import shutil as _sh
    assert cli.has_systemctl() is (_sh.which("systemctl") is not None)
    assert cli.get_proxy_url().startswith("http://")
    # _run with a missing binary exits 1 (no traceback).
    with pytest.raises(SystemExit) as ei:
        cli._run(["definitely-not-a-real-binary-xyz"])
    assert ei.value.code == 1


def test_cli_resolve_listen_and_health(cli, monkeypatch):
    host, port = cli._resolve_listen()
    assert host and int(port) > 0
    ok, msg = cli.http_health("http://127.0.0.1:59997/health")
    assert ok is False and msg


# ---------------------------------------------------------------------------
# lifecycle handlers
# ---------------------------------------------------------------------------
def test_cli_start_stop_restart(cli, monkeypatch):
    rt = FakeRuntime()
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt)
    assert cli.cmd_start(_args()) == 0
    assert cli.cmd_stop(_args()) == 0
    assert cli.service_action("bogus") is False
    monkeypatch.setattr(cli.time, "sleep", lambda *_a: None)
    assert cli.cmd_restart(_args(provider=None, model=None)) == 0
    rt2 = FakeRuntime(stop_ok=False)
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt2)
    assert cli.cmd_stop(_args()) == 1


def test_cli_restart_with_provider_writes_file(cli, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path)
    rt = FakeRuntime()
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt)
    monkeypatch.setattr(cli.time, "sleep", lambda *_a: None)
    assert cli.cmd_restart(_args(provider="nvidia", model="m1")) == 0
    data = json.loads((tmp_path / "proxy_data" / "runtime_provider.json").read_text())
    assert data["provider"] == "nvidia" and data["model"] == "m1"


def test_cli_status_and_logs(cli, monkeypatch):
    rt = FakeRuntime(running=True)
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt)
    monkeypatch.setattr(cli, "http_health", lambda url: (True, "200 OK"))
    assert cli.cmd_status(_args()) == 0
    assert cli.cmd_logs(_args()) == 0
    rt2 = FakeRuntime(running=False)
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt2)
    monkeypatch.setattr(cli, "http_health", lambda url: (False, "down"))
    assert cli.cmd_status(_args()) == 1


def test_cli_doctor(cli, monkeypatch):
    rt = FakeRuntime(running=True)
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt)
    monkeypatch.setattr(cli, "http_health", lambda url: (True, "200 OK"))
    assert cli.cmd_doctor(_args()) in (0, 1)  # layout-dependent; must not raise


def test_cli_install_uninstall_paths(cli, monkeypatch):
    monkeypatch.setattr(cli, "_install_precheck", lambda: (False, "everything already installed"))
    assert cli.cmd_install(_args(dry_run=False)) == 0
    monkeypatch.setattr(cli, "_install_precheck", lambda: (True, "missing"))
    monkeypatch.setattr(cli, "_installer_cmd", lambda action, dry=False: [])
    assert cli.cmd_install(_args(dry_run=False)) == 1
    assert cli.cmd_uninstall(_args(dry_run=False)) == 1
    monkeypatch.setattr(cli.subprocess, "call", lambda cmd: 0)
    monkeypatch.setattr(cli, "_installer_cmd", lambda action, dry=False: ["true"])
    assert cli.cmd_uninstall(_args(dry_run=True)) == 0
    assert cli.cmd_check(_args(dry_run=False)) == 0


def test_cli_installer_cmd_linux(cli, monkeypatch):
    cmd = cli._installer_cmd("check")
    assert cmd and "install.sh" in cmd[-1] or cmd
    cmd2 = cli._installer_cmd("install", dry_run=True)
    assert "--dry-run" in cmd2
    cmd3 = cli._installer_cmd("uninstall")
    assert "--uninstall" in cmd3


def test_cli_precheck(cli, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cli, "_current_runtime", lambda: FakeRuntime(running=False))
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    needs, summary = cli._install_precheck()
    assert needs is True and "proxy not running" in summary


def test_cli_config_and_version(cli, capsys):
    assert cli.cmd_config(_args()) == 0
    assert cli.cmd_version(_args()) == 0
    assert cli.VERSION in capsys.readouterr().out


def test_cli_lazy_dispatch_failure(cli, monkeypatch):
    monkeypatch.delenv("ATLAS_DEBUG", raising=False)
    assert cli._lazy_dispatch("definitely_missing_module_xyz", _args()) == 1
    assert cli.cmd_tokens(_args()) in (0, 1, 2)  # real module: dispatch w/ bare args


def test_cli_import_keys(cli, monkeypatch, tmp_path):
    kf = tmp_path / "keys.txt"
    kf.write_text("# comment\nsk-existing\n")
    monkeypatch.setattr(cli, "_resolve_key_file", lambda: kf)
    assert cli.cmd_import_key(_args(key="sk-new1, sk-existing", dry_run=False)) == 0
    text = kf.read_text()
    assert "sk-new1" in text and "# comment" in text
    assert oct(kf.stat().st_mode)[-3:] == "600"
    # Dry run adds nothing.
    assert cli.cmd_import_key(_args(key="sk-dry", dry_run=True)) == 0
    assert "sk-dry" not in kf.read_text()
    # Empty candidates -> 1.
    assert cli.cmd_import_key(_args(key="   ", dry_run=False)) == 1
    # File import: missing -> 1; present -> 0.
    assert cli.cmd_import_key_file(_args(path=str(tmp_path / "nope.txt"), dry_run=False)) == 1
    src = tmp_path / "incoming.txt"
    src.write_text("sk-fromfile\n# hi\n")
    assert cli.cmd_import_key_file(_args(path=str(src), dry_run=False)) == 0
    assert "sk-fromfile" in kf.read_text()


def test_cli_switch_delegates(cli, monkeypatch):
    monkeypatch.setattr(cli, "_lazy_dispatch", lambda *a, **k: 0)
    # cmd_switch imports bin.switch directly (not lazy); stub the import target.
    import bin.switch as sw
    monkeypatch.setattr(sw, "cmd_switch", lambda args: 0)
    assert cli.cmd_switch(_args()) == 0


# ---------------------------------------------------------------------------
# switch.py pure paths
# ---------------------------------------------------------------------------
def test_switch_pure_helpers(tmp_path, monkeypatch):
    import bin.switch as sw
    from bin.models import Model

    monkeypatch.setattr(sw, "PREFS_FILE", tmp_path / "prefs.json")
    monkeypatch.setattr(sw, "RUNTIME_PROVIDER_FILE", tmp_path / "rp.json")
    assert sw._load_favourites() == set()
    sw._save_favourites({"b", "a"})
    assert sw._load_favourites() == {"a", "b"}
    sw._save_selected("nvidia", "m1")
    data = json.loads((tmp_path / "rp.json").read_text())
    assert data["provider"] == "nvidia" and data["model"] == "m1" and "selected_at" in data
    # Merge preserves CLI-owned fields.
    sw._save_selected("openrouter", "m2")
    assert json.loads((tmp_path / "rp.json").read_text())["model"] == "m2"

    assert sw._short_name("z-ai/glm-5.2:free") == "glm-5.2:free"
    assert sw._short_name("plain") == "plain"
    assert sw._ctx_str(Model(id="x", name="x", provider="o", context_length=0)) == "—"
    assert sw._ctx_str(Model(id="x", name="x", provider="o", context_length=500)) == "500"
    assert sw._ctx_str(Model(id="x", name="x", provider="o", context_length=2000)) == "2k"
    assert sw._ctx_str(Model(id="x", name="x", provider="o", context_length=2_000_000)) == "2M"
    assert sw._slug("OpenRouter") == "openrouter" and sw._slug("NVIDIA") == "nvidia"
    assert sw._cache_slug_for_provider("OpenRouter") == "openrouter"

    models = [
        Model(id="a/coder-x", name="Coder", provider="openrouter", tasks=["coding"]),
        Model(id="b/chat-y", name="Chat", provider="openrouter", tasks=["conversational"]),
    ]
    assert len(sw._filter_models(models, "")) == 2
    assert [m.id for m in sw._filter_models(models, "coder")] == ["a/coder-x"]
    assert [m.id for m in sw._filter_models(models, "CONV")] == ["b/chat-y"]


def test_switch_pick_provider_and_restart(tmp_path, monkeypatch, capsys):
    import bin.switch as sw
    # Piped fallback: stable numbering, "2" is NVIDIA.
    monkeypatch.setattr(sw, "RUNTIME_PROVIDER_FILE",
                        tmp_path / "runtime_provider.json")
    monkeypatch.setattr("builtins.input", lambda prompt="": "2")
    label = sw._pick_provider()
    assert label == "NVIDIA"

    calls = []

    class R:
        returncode = 0
        stdout = "OK: stopped atlas-proxy.service"
        stderr = ""

    import subprocess as _sp
    monkeypatch.setattr(_sp, "run", lambda cmd, **kw: calls.append(cmd) or R())
    capsys.readouterr()  # drain provider menu
    assert sw._do_restart() is True
    assert [c[1] for c in calls] == ["stop", "start"]
    # Success is silent — only the caller's "✓ Proxy restarted" shows.
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# switch interactive picker (Prompt mocked; no TTY)
# ---------------------------------------------------------------------------
def _answer_seq(values):
    it = iter(values)
    return staticmethod(lambda *a, **k: next(it, "q"))


def test_switch_picker_pick_blank_and_number(tmp_path, monkeypatch):
    import bin.switch as sw
    from bin.models import Model
    monkeypatch.setattr(sw, "PREFS_FILE", tmp_path / "prefs.json")
    models = [Model(id=f"p/m{i}", name=f"M{i}", provider="openrouter") for i in range(3)]
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["", ""]))
    assert sw._pick_model_interactive(models, "OpenRouter") == "p/m0"
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["3"]))
    assert sw._pick_model_interactive(models, "OpenRouter") == "p/m2"
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["99", "q"]))
    assert sw._pick_model_interactive(models, "OpenRouter") is None


def test_switch_picker_quit_refresh_search_favourite(tmp_path, monkeypatch):
    import bin.switch as sw
    from bin.models import Model
    monkeypatch.setattr(sw, "PREFS_FILE", tmp_path / "prefs.json")
    models = [Model(id=f"p/m{i}", name=f"M{i}", provider="openrouter") for i in range(25)]
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["q"]))
    assert sw._pick_model_interactive(models, "OpenRouter") is None
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["r"]))
    assert sw._pick_model_interactive(models, "OpenRouter") == ("__refresh__",)
    # Search narrows, then pick first match; favourite toggles row 1 then picks.
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["/m24", ""]))
    assert sw._pick_model_interactive(models, "OpenRouter") == "p/m24"
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["f1", "q"]))
    assert sw._pick_model_interactive(models, "OpenRouter") is None
    assert sw._load_favourites() >= {"p/m0"}


def test_switch_picker_paging(tmp_path, monkeypatch):
    import bin.switch as sw
    from bin.models import Model
    monkeypatch.setattr(sw, "PREFS_FILE", tmp_path / "prefs.json")
    models = [Model(id=f"p/m{i}", name=f"M{i}", provider="openrouter") for i in range(45)]
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["n", "n", "p", ""]))
    # page1 -> n(page2) -> n(page3) -> p(page2) -> blank picks first of page2 (m20)
    assert sw._pick_model_interactive(models, "OpenRouter") == "p/m20"


def test_switch_cmd_flow_happy_and_back(tmp_path, monkeypatch, capsys):
    import bin.switch as sw
    from bin.models import Model
    monkeypatch.setattr(sw, "RUNTIME_PROVIDER_FILE", tmp_path / "rp.json")
    monkeypatch.setattr(sw, "_pick_provider", lambda: "OpenRouter")

    async def fake_fetch(slug):
        return [Model(id="p/m1", name="M1", provider="openrouter")]

    monkeypatch.setattr(sw, "_fetch_for_provider", fake_fetch)
    monkeypatch.setattr(sw, "_pick_model_interactive", lambda models, label: "p/m1")
    monkeypatch.setattr(sw, "_do_restart", lambda: True)
    assert sw.cmd_switch(_args()) == 0
    assert (tmp_path / "rp.json").exists()
    out = capsys.readouterr().out
    # Selection summary + single restart line; no saved-path, no prompt,
    # no stopped/started service chatter.
    assert "p/m1" in out and "Proxy restarted" in out
    assert "saved to" not in out and "Restart proxy now" not in out
    assert "stopped atlas" not in out and "started atlas" not in out
    # Back out at picker -> 0, nothing saved anew.
    monkeypatch.setattr(sw, "_pick_model_interactive", lambda models, label: None)
    assert sw.cmd_switch(_args()) == 0
    # No models -> 1.
    async def empty(slug):
        return []
    monkeypatch.setattr(sw, "_fetch_for_provider", empty)
    assert sw.cmd_switch(_args()) == 1


def test_switch_picker_page2_displayed_number(tmp_path, monkeypatch):
    """Row numbers shown on page 2 (21…) are the numbers you type."""
    import bin.switch as sw
    from bin.models import Model
    monkeypatch.setattr(sw, "PREFS_FILE", tmp_path / "prefs.json")
    models = [Model(id=f"p/m{i}", name=f"M{i}", provider="openrouter") for i in range(45)]
    import rich.prompt
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["n", "21"]))
    assert sw._pick_model_interactive(models, "OpenRouter") == "p/m20"
    monkeypatch.setattr(rich.prompt.Prompt, "ask", _answer_seq(["n", "f21", "q"]))
    assert sw._pick_model_interactive(models, "OpenRouter") is None
    assert sw._load_favourites() >= {"p/m20"}


def test_no_system_prompt_override_line_in_cli_output(tmp_path):
    """Importing proxy.config / running the CLI must not print the
    'Loaded system prompt override' line (only `atlas logs` shows it)."""
    import os
    import subprocess
    override = tmp_path / "override.txt"
    override.write_text("x" * 29351)
    env = {**os.environ, "SYSTEM_PROMPT_OVERRIDE_FILE": str(override),
           "SYSTEM_PROMPT_OVERRIDE_ENABLED": "true"}
    for cmd in ([sys.executable, "-c", "import proxy.config"],
                [sys.executable, str(REPO / "atlas" / "bin" / "atlas"), "--version"]):
        r = subprocess.run(cmd, cwd=REPO, env=env, capture_output=True,
                           text=True, timeout=60)
        assert "Loaded system prompt override" not in r.stdout + r.stderr, cmd


def test_cmd_logs_shows_override_once(cli, monkeypatch, capsys):
    rt = FakeRuntime(running=True)
    monkeypatch.setattr(cli, "_current_runtime", lambda: rt)
    monkeypatch.setattr(cli, "_quiet_proxy_config_import",
                        lambda: SimpleNamespace(SYSTEM_PROMPT_OVERRIDE="x" * 123))
    assert cli.cmd_logs(_args()) == 0
    out = capsys.readouterr().out
    assert out.count("Loaded system prompt override (123 chars)") == 1
