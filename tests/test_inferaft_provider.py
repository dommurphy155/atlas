"""Inferaft provider wiring (credits/plan, paid)."""
from __future__ import annotations
import asyncio, sys
from pathlib import Path
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas"))
from bin import models as m
from proxy.config import PROVIDERS, provider_requires_key
from proxy.providers import build_providers
from proxy.keypool import load_keys

def test_inferaft_registry_entry(tmp_path):
    cfg = build_providers(str(tmp_path))["inferaft"]
    assert cfg.base_url == "https://inferaft.com/v1"
    assert cfg.chat_url == "https://inferaft.com/v1/chat/completions"
    assert cfg.messages_url == "https://inferaft.com/v1/messages"
    assert cfg.default_model == "deepseek-v4.1-flash"
    assert cfg.key_prefix == "rl_"
    assert cfg.key_file == str(tmp_path / "inferaft_data" / "keys.txt")
    assert cfg.requires_key is True
    assert cfg.native_messages is True
    assert cfg.strict_param_compat is False
    assert cfg.category == cfg.tier == "paid"
    assert cfg.behavior_profile == "openrouter"
    assert cfg.free_tier_always is False
    assert cfg.free_tier_models == ()
    assert "Credits or plan required" in cfg.description
    assert "2026-12-30" in cfg.description
    assert "inferaft" in PROVIDERS
    assert provider_requires_key("inferaft") is True

def test_inferaft_paid_model_catalogue_not_free_only(tmp_path):
    # Credits/plan required: never on a free-only surface.
    assert asyncio.run(m.inferaft_models(tmp_path, free_only=True)) == []
    models = asyncio.run(m.inferaft_models(tmp_path, free_only=False))
    assert [x.id for x in models] == ["deepseek-v4.1-flash"]
    assert models[0].provider == "inferaft"
    assert models[0].is_free is False
    assert models[0].raw["paid"] is True
    assert models[0].pricing == {}  # unknown, never fake $0
    assert models[0].context_length == 1_000_000

def test_inferaft_menu_and_wizard_category():
    menu = {p.key: p for p in m.PROVIDER_MENU}
    assert menu["inferaft"].category == menu["inferaft"].tier == "paid"
    assert "Credits or plan required" in menu["inferaft"].description
    assert menu["inferaft"].behavior_profile == "openrouter"
    from setup.wizard import _PROVIDER_CHOICES
    choices = {slug: category for _n, _label, slug, category in _PROVIDER_CHOICES}
    assert choices["inferaft"] == "paid"
    assert choices["kilo"] == "no_api_key"

def test_inferaft_key_file_loads(tmp_path):
    key_file = tmp_path / "keys.txt"
    key_file.write_text("# comment\nrl_testkey123\nnot-a-key\n")
    assert load_keys(str(key_file)) == ["rl_testkey123"]
