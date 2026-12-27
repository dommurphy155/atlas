"""Local model provider wiring (custom URL, optional key, no pool)."""
from __future__ import annotations
import asyncio, json, os, stat, sys
from pathlib import Path
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas"))
from bin import models as m
from proxy.config import PROVIDERS, provider_requires_key, provider_is_openai_compatible
from proxy.providers import (build_providers, load_local_config,
                             normalize_local_base_url, save_local_config)

def test_normalize_local_base_url():
    assert normalize_local_base_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000/v1"
    assert normalize_local_base_url("http://127.0.0.1:8000/v1/") == "http://127.0.0.1:8000/v1"
    assert normalize_local_base_url("127.0.0.1:11434") == "http://127.0.0.1:11434/v1"
    assert normalize_local_base_url("") == "http://127.0.0.1:8000/v1"

def test_local_registry_entry(tmp_path, monkeypatch):
    for k in ("ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL", "ATLAS_LOCAL_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    save_local_config(str(tmp_path), "http://127.0.0.1:8000", "my-model", "sekret")
    cfg = build_providers(str(tmp_path))["local"]
    assert cfg.base_url == "http://127.0.0.1:8000/v1"
    assert cfg.chat_url == "http://127.0.0.1:8000/v1/chat/completions"
    assert cfg.models_url == "http://127.0.0.1:8000/v1/models"
    assert cfg.default_model == "my-model"
    assert cfg.api_key == "sekret"
    assert cfg.requires_key is False
    assert cfg.auth_mode == "optional_bearer"
    assert cfg.native_messages is False
    assert cfg.strict_param_compat is False
    assert cfg.category == "local"
    assert cfg.behavior_profile == "openrouter"
    assert "local" in PROVIDERS
    assert provider_requires_key("local") is False
    assert provider_is_openai_compatible("local") is True
    mode = stat.S_IMODE(os.stat(tmp_path / "local_data" / "config.json").st_mode)
    assert mode == 0o600

def test_local_env_overrides_file(tmp_path, monkeypatch):
    save_local_config(str(tmp_path), "http://127.0.0.1:8000", "file-model", "")
    monkeypatch.setenv("ATLAS_LOCAL_BASE_URL", "http://localhost:1234")
    monkeypatch.setenv("ATLAS_LOCAL_MODEL", "env-model")
    cfg = load_local_config(str(tmp_path))
    assert cfg["base_url"] == "http://localhost:1234/v1"
    assert cfg["model"] == "env-model"

def test_local_menu_and_wizard_category():
    menu = {p.key: p for p in m.PROVIDER_MENU}
    assert menu["local"].category == "local"
    from setup.wizard import _PROVIDER_CHOICES
    choices = {slug: category for _n, _label, slug, category in _PROVIDER_CHOICES}
    assert choices["local"] == "local"

def test_local_models_discovery(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
    import httpx
    save_local_config(str(tmp_path / "data"), "http://127.0.0.1:8000", "x", "k1")
    seen = {}
    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"data": [
            {"id": "llama-test", "context_length": 8192}, {"id": "qwen-test"}]})
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **kw: real_client(transport=transport, **kw))
    models = asyncio.run(m.local_models(tmp_path))
    assert [x.id for x in models] == ["llama-test", "qwen-test"]
    assert models[0].provider == "local"
    assert models[0].context_length == 8192
    assert seen["url"] == "http://127.0.0.1:8000/v1/models"
    assert seen["auth"] == "Bearer k1"
