"""Two-source local config (plan §5.4): migration, no-clobber, env
override surfacing, managed key ref, phantom-default filter."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas"))

from bin import models as m  # noqa: E402
from proxy.providers import (build_providers, load_local_config,  # noqa: E402
                             resolve_local_source, save_custom_local_config,
                             save_local_config, save_managed_local_config,
                             set_active_local_source)

ENV_KEYS = ("ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL", "ATLAS_LOCAL_API_KEY")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ENV_KEYS + ("ATLAS_DATA_DIR",):
        monkeypatch.delenv(k, raising=False)


def _write_flat(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "local_data" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_flat_config_migrates_to_custom_on_read(tmp_path):
    path = _write_flat(tmp_path, {"base_url": "http://127.0.0.1:11434",
                                  "model": "llama3", "api_key": "k"})
    before = path.read_text()
    cfg = load_local_config(str(tmp_path))
    assert cfg["schema_version"] == 2
    assert cfg["active_source"] == "custom"
    assert cfg["custom"] == {"base_url": "http://127.0.0.1:11434/v1",
                             "model": "llama3", "api_key": "k"}
    assert cfg["managed"]["base_url"] == ""
    assert cfg["resolved"]["model"] == "llama3"
    # Backward-compat flat mirror.
    assert cfg["base_url"] == "http://127.0.0.1:11434/v1"
    assert cfg["model"] == "llama3" and cfg["api_key"] == "k"
    assert cfg["env_overrides"] == {}
    # Migration is in-memory only until the next save.
    assert path.read_text() == before


def test_save_custom_preserves_managed(tmp_path):
    save_managed_local_config(str(tmp_path), "http://127.0.0.1:9931",
                              "qwen-preset", runtime_version="b12345",
                              activate=True)
    cfg = save_custom_local_config(str(tmp_path), "http://127.0.0.1:8000",
                                   "custom-model", "ck")
    assert cfg["active_source"] == "custom"
    assert cfg["managed"]["base_url"] == "http://127.0.0.1:9931/v1"
    assert cfg["managed"]["model"] == "qwen-preset"
    assert cfg["managed"]["runtime_version"] == "b12345"
    assert cfg["resolved"]["model"] == "custom-model"
    on_disk = json.loads(
        (tmp_path / "local_data" / "config.json").read_text())
    assert on_disk["schema_version"] == 2
    assert on_disk["managed"]["model"] == "qwen-preset"
    mode = stat.S_IMODE(os.stat(
        tmp_path / "local_data" / "config.json").st_mode)
    assert mode == 0o600


def test_save_managed_preserves_custom_and_does_not_activate(tmp_path):
    save_custom_local_config(str(tmp_path), "http://127.0.0.1:8000",
                             "custom-model", "ck")
    cfg = save_managed_local_config(str(tmp_path), "http://127.0.0.1:9931",
                                    "qwen-preset")
    # Registration only on explicit select.
    assert cfg["active_source"] == "custom"
    assert cfg["resolved"]["model"] == "custom-model"
    assert cfg["custom"] == {"base_url": "http://127.0.0.1:8000/v1",
                             "model": "custom-model", "api_key": "ck"}
    cfg = set_active_local_source(str(tmp_path), "managed")
    assert cfg["active_source"] == "managed"
    assert cfg["resolved"]["base_url"] == "http://127.0.0.1:9931/v1"
    assert cfg["resolved"]["model"] == "qwen-preset"
    # Switching back loses nothing.
    cfg = set_active_local_source(str(tmp_path), "custom")
    assert cfg["resolved"]["api_key"] == "ck"
    with pytest.raises(ValueError):
        set_active_local_source(str(tmp_path), "bogus")


def test_managed_key_read_from_api_keys_ref(tmp_path):
    keys = tmp_path / "local_data" / "api_keys.txt"
    keys.parent.mkdir(parents=True, exist_ok=True)
    keys.write_text("\n  managed-secret  \nsecond\n", encoding="utf-8")
    save_managed_local_config(str(tmp_path), "http://127.0.0.1:9931",
                              "qwen-preset", activate=True)
    cfg = load_local_config(str(tmp_path))
    assert cfg["resolved"]["api_key"] == "managed-secret"
    # Config stores only the reference, never the key.
    raw = (tmp_path / "local_data" / "config.json").read_text()
    assert "managed-secret" not in raw
    assert json.loads(raw)["managed"]["api_key_ref"] == "api_keys.txt"
    # Provider registry resolves the managed slot.
    provider = build_providers(str(tmp_path))["local"]
    assert provider.base_url == "http://127.0.0.1:9931/v1"
    assert provider.default_model == "qwen-preset"
    assert provider.api_key == "managed-secret"
    assert resolve_local_source(str(tmp_path), "managed")["api_key"] \
        == "managed-secret"


def test_env_overrides_surfaced_and_win(tmp_path, monkeypatch):
    save_managed_local_config(str(tmp_path), "http://127.0.0.1:9931",
                              "qwen-preset", activate=True)
    monkeypatch.setenv("ATLAS_LOCAL_BASE_URL", "http://localhost:1234")
    monkeypatch.setenv("ATLAS_LOCAL_API_KEY", "env-secret")
    cfg = load_local_config(str(tmp_path))
    assert cfg["resolved"]["base_url"] == "http://localhost:1234/v1"
    assert cfg["resolved"]["api_key"] == "env-secret"
    assert cfg["resolved"]["model"] == "qwen-preset"  # not overridden
    assert cfg["env_overrides"]["ATLAS_LOCAL_BASE_URL"] \
        == "http://localhost:1234"
    # Key var is named but never echoed.
    assert cfg["env_overrides"]["ATLAS_LOCAL_API_KEY"] == "********"
    assert "ATLAS_LOCAL_MODEL" not in cfg["env_overrides"]
    # Stored slots are untouched by env.
    assert cfg["managed"]["base_url"] == "http://127.0.0.1:9931/v1"
    # Saving under an override stores but does not take effect.
    cfg = save_custom_local_config(str(tmp_path), "http://127.0.0.1:8000",
                                   "custom-model", "")
    assert cfg["custom"]["model"] == "custom-model"
    assert cfg["resolved"]["base_url"] == "http://localhost:1234/v1"
    assert cfg["env_overrides"]


def test_flat_wrapper_compat(tmp_path):
    save_managed_local_config(str(tmp_path), "http://127.0.0.1:9931",
                              "qwen-preset", activate=True)
    saved = save_local_config(str(tmp_path), "http://127.0.0.1:8000",
                              "my-model", "sekret")
    assert saved == {"base_url": "http://127.0.0.1:8000/v1",
                     "model": "my-model", "api_key": "sekret"}
    cfg = load_local_config(str(tmp_path))
    assert cfg["active_source"] == "custom"
    assert cfg["managed"]["model"] == "qwen-preset"  # not clobbered


def test_models_wrappers(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path / "data"))
    m.save_managed_local_settings(tmp_path, "http://127.0.0.1:9931",
                                  "qwen-preset", activate=True)
    settings = m.local_settings(tmp_path)
    assert settings["model"] == "qwen-preset"
    assert settings["active_source"] == "managed"
    assert settings["env_overrides"] == {}
    saved = m.save_local_settings(tmp_path, "http://127.0.0.1:8000",
                                  "custom-model", "ck")
    assert saved["model"] == "custom-model"
    cfg = m.local_config(tmp_path)
    assert cfg["active_source"] == "custom"
    assert cfg["managed"]["model"] == "qwen-preset"
    assert m.local_source_settings(tmp_path, "custom")["api_key"] == "ck"


def test_save_warns_on_env_override(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ATLAS_LOCAL_MODEL", "env-model")
    m.save_local_settings(tmp_path, "http://127.0.0.1:8000", "x", "")
    err = capsys.readouterr().err
    assert "ATLAS_LOCAL_MODEL" in err
    assert "will not take effect" in err


def test_phantom_default_filtered(tmp_path, monkeypatch):
    import httpx
    save_local_config(str(tmp_path / "data"), "http://127.0.0.1:9931",
                      "qwen-preset", "k1")

    def handler(request):
        return httpx.Response(200, json={"data": [
            {"id": "default", "status": {"value": "unloaded", "args": []}},
            {"id": "ghost", "path": ""},
            {"id": "noargs", "status": {"args": ["--ctx-size", "32768"]}},
            {"id": "qwen-preset", "context_length": 32768,
             "status": {"args": ["--model", "/data/qwen.gguf"]}},
            {"id": "plain-ollama-model"},
        ]})

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real_client(transport=transport, **kw))
    models = asyncio.run(m.local_models(tmp_path))
    assert [x.id for x in models] == ["qwen-preset", "plain-ollama-model"]
    assert m._is_phantom_local_model({"id": "default"})
    assert not m._is_phantom_local_model({"id": "llama3"})


def test_save_managed_payload_dict_shape(tmp_path):
    """localmodels.runtime_manager.register_managed passes one dict."""
    cfg = save_managed_local_config(
        str(tmp_path),
        {"base_url": "http://127.0.0.1:9931/v1", "model": "qwen-preset",
         "api_key_ref": "api_keys.txt", "runtime_version": "b12345"})
    assert cfg["managed"] == {"base_url": "http://127.0.0.1:9931/v1",
                              "model": "qwen-preset",
                              "api_key_ref": "api_keys.txt",
                              "runtime_version": "b12345"}
    assert cfg["active_source"] == "custom"
