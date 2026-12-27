"""``atlas local`` CLI dispatch with mocked localmodels modules."""
from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import local_cli  # noqa: E402


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path / "data"))
    for k in ("ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL",
              "ATLAS_LOCAL_API_KEY"):
        monkeypatch.delenv(k, raising=False)


def _install_fakes(monkeypatch, **modules):
    pkg = types.ModuleType("localmodels")
    pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "localmodels", pkg)
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, f"localmodels.{name}", mod)
        setattr(pkg, name, mod)


def _fake_runtime(monkeypatch, calls):
    class FakeManager:
        def __init__(self, data_dir):
            calls.append(("init", data_dir))

        def status(self):
            calls.append(("status",))
            return {"running": True, "port": 9931, "version": "b12345",
                    "loaded": "qwen-preset"}

        def base_url(self):
            return "http://127.0.0.1:9931/v1"

        def installed(self):
            calls.append(("installed",))
            return [{"preset_name": "qwen-preset", "quant": "Q4_K_M",
                     "size_bytes": 5_000_000_000, "context": 32768}]

        def install_model(self, entry, quant, context=32768):
            calls.append(("install_model", entry["id"], quant, context))
            return {"preset_name": f"{entry['id']}-preset"}

        def load(self, preset):
            calls.append(("load", preset))

        def unload(self, preset):
            calls.append(("unload", preset))

        def remove(self, preset):
            calls.append(("remove", preset))

        def install_runtime(self):
            calls.append(("install_runtime",))

        def start(self):
            calls.append(("start",))

        def stop(self):
            calls.append(("stop",))

    mod = types.ModuleType("localmodels.runtime_manager")
    mod.RuntimeManager = FakeManager
    _install_fakes(monkeypatch, runtime_manager=mod)
    return mod


def test_help_and_unknown(capsys):
    assert local_cli.dispatch([]) == 0
    assert "catalogue" in capsys.readouterr().out
    assert local_cli.dispatch(["--help"]) == 0
    assert local_cli.dispatch(["bogus"]) == 2
    assert local_cli.dispatch(["install"]) == 2
    assert local_cli.dispatch(["load"]) == 2
    assert local_cli.dispatch(["runtime"]) == 2


def test_missing_localmodels_clear_error(monkeypatch, capsys):
    def boom(name):
        raise local_cli.LocalModelsUnavailable(
            f"localmodels.{name} is unavailable — not installed")
    monkeypatch.setattr(local_cli, "_import_localmodels", boom)
    assert local_cli.dispatch(["hardware"]) == 1
    err = capsys.readouterr().err
    assert "unavailable" in err
    # Status still shows config sources before failing on runtime.
    assert local_cli.dispatch(["status"]) == 1
    out = capsys.readouterr().out
    assert "active source: custom" in out
    assert "managed: not configured" in out


def test_hardware_dispatch(monkeypatch, capsys):
    mod = types.ModuleType("localmodels.hardware")
    mod.detect_hardware = lambda data_dir=None: {"host": {"hostname": "box"}}
    mod.summarize = lambda profile: ["Host: box", "GPU: RTX 3060 12GB"]
    _install_fakes(monkeypatch, hardware=mod)
    assert local_cli.dispatch(["hardware"]) == 0
    out = capsys.readouterr().out
    assert "RTX 3060" in out


def test_catalogue_filter_and_all(monkeypatch, capsys):
    catalogue = types.ModuleType("localmodels.catalogue")
    catalogue.load_catalogue = lambda: {"entries": [
        {"id": "small", "display_name": "Small"},
        {"id": "huge", "display_name": "Huge"},
        {"id": "mid", "display_name": "Mid"}]}
    catalogue.get_entry = lambda entry_id, catalogue=None: {"id": entry_id}
    hardware = types.ModuleType("localmodels.hardware")
    hardware.detect_hardware = lambda data_dir=None: {}
    estimator = types.ModuleType("localmodels.estimator")
    estimator.rate_catalogue = lambda entries, profile, show_all=False: [
        {"entry": entries[0], "quant": "Q4_K_M",
         "estimate": {"rating": "runs_well",
                      "est_decode_tok_s": {"value": 55},
                      "agent_ready": True}},
        {"entry": entries[1], "estimate": {"rating": "too_big"}},
        {"entry": entries[2],
         "estimate": {"rating": "not_recommended",
                      "warnings": ["slow prefill"]}}]
    _install_fakes(monkeypatch, catalogue=catalogue, hardware=hardware,
                   estimator=estimator)
    assert local_cli.dispatch(["catalogue"]) == 0
    out = capsys.readouterr().out
    assert "small" in out and "runs_well" in out and "~55 tok/s" in out
    assert "huge" not in out and "mid" not in out
    assert "2 model(s) hidden" in out
    assert local_cli.dispatch(["catalogue", "--all"]) == 0
    out = capsys.readouterr().out
    assert "huge" in out and "too_big" in out
    assert "warning: slow prefill" in out


def test_install_list_load_unload_remove_runtime(monkeypatch, capsys):
    calls = []
    _fake_runtime(monkeypatch, calls)
    catalogue = types.ModuleType("localmodels.catalogue")
    catalogue.load_catalogue = lambda: {"entries": [{"id": "qwen"}]}
    catalogue.get_entry = lambda entry_id, catalogue=None: (
        {"id": entry_id, "quants": [{"name": "Q4_K_M"}],
         "licence": {"gated": True,
                     "commercial_threshold": {"warning_text": "rev cap"}}}
        if entry_id == "qwen" else None)
    pkg = sys.modules["localmodels"]
    monkeypatch.setitem(sys.modules, "localmodels.catalogue", catalogue)
    pkg.catalogue = catalogue

    assert local_cli.dispatch(
        ["install", "qwen", "--quant", "Q5_K_M", "--context", "32768"]) == 0
    err = capsys.readouterr().err
    assert "gated" in err and "rev cap" in err
    assert ("install_model", "qwen", "Q5_K_M", 32768) in calls
    from proxy.providers import load_local_config
    import os
    cfg = load_local_config(os.environ["ATLAS_DATA_DIR"])
    assert cfg["managed"]["model"] == "qwen-preset"
    assert cfg["active_source"] == "custom"  # install != select

    assert local_cli.dispatch(["install", "nope"]) == 1
    assert "unknown catalogue model" in capsys.readouterr().err

    assert local_cli.dispatch(["list"]) == 0
    out = capsys.readouterr().out
    assert "qwen-preset" in out and "Q4_K_M" in out and "ctx 32768" in out

    assert local_cli.dispatch(["load", "qwen-preset"]) == 0
    assert local_cli.dispatch(["unload"]) == 0
    assert local_cli.dispatch(["remove", "qwen-preset"]) == 0
    assert local_cli.dispatch(["runtime", "install"]) == 0
    assert local_cli.dispatch(["runtime", "start"]) == 0
    assert local_cli.dispatch(["runtime", "stop"]) == 0
    assert local_cli.dispatch(["runtime", "bogus"]) == 2
    for expected in [("load", "qwen-preset"), ("unload", "qwen-preset"),
                     ("remove", "qwen-preset"), ("install_runtime",),
                     ("start",), ("stop",)]:
        assert expected in calls


def test_status_shows_sources_and_env_override(monkeypatch, capsys, tmp_path):
    calls = []
    _fake_runtime(monkeypatch, calls)
    from proxy.providers import save_managed_local_config
    save_managed_local_config(str(tmp_path / "data"),
                              "http://127.0.0.1:9931", "qwen-preset",
                              runtime_version="b12345", activate=True)
    monkeypatch.setenv("ATLAS_LOCAL_BASE_URL", "http://localhost:1234")
    monkeypatch.setenv("ATLAS_LOCAL_API_KEY", "env-secret")
    assert local_cli.dispatch(["status"]) == 0
    captured = capsys.readouterr()
    assert "active source: managed" in captured.out
    assert "managed: http://127.0.0.1:9931/v1 · qwen-preset" in captured.out
    assert "runtime b12345" in captured.out
    assert "running: True" in captured.out
    assert "ATLAS_LOCAL_BASE_URL=http://localhost:1234" in captured.err
    assert "env-secret" not in captured.err
    assert "env-secret" not in captured.out


def test_atlas_entry_dispatches_local(monkeypatch, capsys):
    """atlas/bin/atlas parser + SUBCOMMANDS + HELP_TEXT stay in sync."""
    import importlib.util
    from importlib.machinery import SourceFileLoader
    loader = SourceFileLoader("_atlas_cli_local_test",
                              str(REPO / "atlas" / "bin" / "atlas"))
    spec = importlib.util.spec_from_loader("_atlas_cli_local_test", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_atlas_cli_local_test"] = mod
    loader.exec_module(mod)
    assert mod.SUBCOMMANDS["local"] is mod.cmd_local
    assert "atlas[/cyan] local" in mod.HELP_TEXT
    args = mod.build_parser().parse_args(["local", "catalogue", "--all"])
    assert args.local_args == ["catalogue", "--all"]
    monkeypatch.setattr(sys, "argv", ["atlas", "local", "help"])
    assert mod.main() == 0
    assert "usage: atlas local" in capsys.readouterr().out
