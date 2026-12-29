"""Agent-native free lanes: parse, catalogue shape, adapter argv/env."""
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dashboard.api.services.chat import native_models, providers


def test_parse_native():
    assert native_models.parse_native("native:opencode/big-pickle") == (
        "opencode", "big-pickle")
    assert native_models.parse_native(
        "native:nous/upstage/solar-mini-4-5:free") == (
        "nous", "upstage/solar-mini-4-5:free")
    assert native_models.parse_native("kilo-auto/free") is None
    assert native_models.parse_native("") is None
    assert native_models.is_native_for("opencode", "native:opencode/x")
    assert not native_models.is_native_for("claude", "native:opencode/x")
    assert not native_models.is_native_for("pi", "native:opencode/x")


def test_catalogue_lanes():
    for agent in ("opencode", "pi", "hermes"):
        with patch.object(native_models, "_opencode_live", return_value=None):
            native_models._CACHE.pop(agent, None)
            cat = native_models.catalogue(agent)
        assert cat["models"], agent
        for m in cat["models"]:
            assert native_models.is_native_for(agent, m["lane"])
            assert "native free" in m["badges"]
    assert native_models.catalogue("claude")["models"] == []
    pi = native_models.catalogue("pi")["models"][0]
    assert "trains on data" in pi["badges"]


def _argv(adapter, model):
    with patch.object(adapter, "available", return_value="/bin/" + adapter.name), \
            patch.object(providers, "permission_mode",
                         return_value="approve_for_me"):
        return adapter.argv(providers.Turn(prompt="hi", model=model))


def test_opencode_native_argv():
    argv = _argv(providers.OpenCodeAdapter(), "native:opencode/big-pickle")
    assert argv[argv.index("-m") + 1] == "opencode/big-pickle"
    argv = _argv(providers.OpenCodeAdapter(), "kilo-auto/free")
    assert argv[argv.index("-m") + 1] == "atlas/kilo-auto/free"


def test_pi_native_argv_drops_offline():
    argv = _argv(providers.PiAdapter(), "native:radius/recursive/flint")
    assert "--offline" not in argv
    assert argv[argv.index("--model") + 1] == "radius/recursive/flint"
    argv = _argv(providers.PiAdapter(), "")
    assert "--offline" in argv
    assert argv[argv.index("--model") + 1] == "atlas/atlas"


def test_hermes_native_argv_bare_model():
    argv = _argv(providers.HermesAdapter(),
                 "native:nous/upstage/solar-mini-4-5:free")
    assert argv[argv.index("-m") + 1] == "upstage/solar-mini-4-5:free"


def test_child_env_opencode_native_keeps_free_enabled():
    with patch.dict(os.environ, {"OPENCODE_DISABLE_FREE_MODELS": "1"}):
        env = providers.child_env("opencode", "approve_for_me", "",
                                  "native:opencode/big-pickle")
    assert "OPENCODE_DISABLE_FREE_MODELS" not in env
    assert "native:" not in env["OPENCODE_CONFIG_CONTENT"]


def test_which_finds_hermes_venv_binary(tmp_path, monkeypatch):
    # gibliz: Hermes venv binary existed, ~/.local/bin shim missing,
    # dashboard said "binary not found".
    import stat
    d = tmp_path / ".hermes" / "hermes-agent" / "venv" / "bin"
    d.mkdir(parents=True)
    f = d / "hermes"; f.write_text("#!/bin/sh\n"); f.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert providers.which("hermes") == str(f)


def test_pi_plain_text_error_surfaces():
    evs = providers.PiAdapter().parse("Error: No models matching \"radius/recursive/flint\"\n")
    assert evs and evs[0].kind == "error"
    assert "No models" in evs[0].text
