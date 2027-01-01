"""Paid-tier model makers: registry, tiers, auth, CLI, wizard, dashboard."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas"))
sys.path.insert(0, str(REPO))

from bin import models as m
from proxy.keypool import load_keys
from proxy.providers import PAID_PROVIDER_NAMES, auth_headers, build_providers

PAID = ["openai", "anthropic", "google", "xai", "deepseek", "zai",
        "moonshot", "minimax", "alibaba", "mistral", "cohere"]


def test_all_eleven_paid_providers_registered(tmp_path):
    providers = build_providers(str(tmp_path))
    assert list(PAID_PROVIDER_NAMES) == PAID
    for slug in PAID:
        cfg = providers[slug]
        assert cfg.tier == cfg.category == "paid"
        assert cfg.requires_key is True
        assert cfg.free_tier_always is False
        assert cfg.free_tier_models == ()
        assert cfg.key_file == str(tmp_path / f"{slug}_data" / "keys.txt")
        assert cfg.default_model
        assert cfg.base_url.startswith("https://")


def test_tier_separation_and_order(tmp_path):
    providers = build_providers(str(tmp_path))
    assert [providers[s].tier for s in
            ("openrouter", "nvidia", "groq")] == ["free"] * 3
    assert [providers[s].tier for s in ("dahl", "inferaft")] == ["paid"] * 2
    assert providers["kilo"].tier == "no_api_key"
    menu = m.PROVIDER_MENU
    assert [p.key for p in menu] == (
        ["openrouter", "nvidia", "groq", "kilo", "dahl", "inferaft"]
        + PAID + ["local"])
    assert [p.tier for p in menu] == (
        ["free"] * 3 + ["no_api_key"] + ["paid"] * 13 + ["local"])
    assert [p.requires_key for p in menu] == (
        [True] * 3 + [False] + [True] * 13 + [False])


def test_paid_endpoints_and_native_messages(tmp_path):
    p = build_providers(str(tmp_path))
    assert p["openai"].chat_url == "https://api.openai.com/v1/chat/completions"
    assert p["anthropic"].messages_url == "https://api.anthropic.com/v1/messages"
    assert p["google"].base_url.endswith("/v1beta/openai")
    assert p["cohere"].base_url == "https://api.cohere.ai/compatibility/v1"
    assert "dashscope-intl" in p["alibaba"].base_url
    for slug in ("anthropic", "deepseek", "zai", "moonshot", "minimax", "alibaba"):
        assert p[slug].native_messages is True, slug
        assert p[slug].messages_url.endswith("/messages"), slug
    for slug in ("openai", "google", "xai", "mistral", "cohere"):
        assert p[slug].native_messages is False, slug


def test_auth_headers(tmp_path):
    p = build_providers(str(tmp_path))
    assert auth_headers(p["anthropic"], "k") == {
        "x-api-key": "k", "anthropic-version": "2023-06-01"}
    assert auth_headers(p["openai"], "k") == {"Authorization": "Bearer k"}
    assert auth_headers(p["zai"], "k") == {"Authorization": "Bearer k"}
    assert auth_headers(p["kilo"], "k") == {}
    assert auth_headers(p["openai"], None) == {}


def test_env_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_OPENAI_BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("ATLAS_OPENAI_MODEL", "gpt-test")
    monkeypatch.setenv("ATLAS_ZAI_KEYS_FILE", "/tmp/zai-keys.txt")
    p = build_providers(str(tmp_path))
    assert p["openai"].base_url == "https://example.test/v1"
    assert p["openai"].default_model == "gpt-test"
    assert p["zai"].key_file == "/tmp/zai-keys.txt"


def test_unknown_prefix_keys_not_rejected(tmp_path):
    f = tmp_path / "keys.txt"
    f.write_text("# comment\nplainsecretkey123\nshort\ntwo words here\n")
    assert load_keys(str(f), "zai") == ["plainsecretkey123"]
    assert load_keys(str(f), "mistral") == ["plainsecretkey123"]
    f.write_text("xai-abcdef123456\nsk-abcdef123456\n")
    assert load_keys(str(f), "xai") == ["xai-abcdef123456", "sk-abcdef123456"]


def test_paid_catalogue_fallback_is_paid_not_free(tmp_path):
    models = asyncio.run(m.paid_models(tmp_path, "anthropic"))
    assert [x.id for x in models] == ["claude-sonnet-5-6"]
    assert models[0].is_free is False
    assert models[0].raw["paid"] is True


def test_wizard_grouping_and_numbering():
    from setup.wizard import _PROVIDER_CHOICES, _PROVIDER_GROUPS
    assert [g[0] for g in _PROVIDER_GROUPS] == [
        "FREE — API KEY REQUIRED", "FREE — NO API KEY",
        "PAID — BILLED TO YOUR ACCOUNT", "LOCAL MODELS"]
    choices = {slug: (num, cat) for num, _l, slug, cat in _PROVIDER_CHOICES}
    assert choices["local"] == ("18", "local")
    assert choices["kilo"] == ("4", "no_api_key")
    assert choices["groq"] == ("3", "free")
    assert choices["dahl"] == ("5", "paid")
    assert choices["inferaft"] == ("6", "paid")
    assert choices["openai"] == ("7", "paid")
    assert choices["cohere"] == ("17", "paid")


def test_setup_key_files_and_dirs(tmp_path):
    from setup import core
    core.ensure_data_dirs(tmp_path)
    for slug in PAID:
        assert (tmp_path / "data" / f"{slug}_data").is_dir()
        assert core.provider_key_file(tmp_path, slug) == (
            tmp_path / "data" / f"{slug}_data" / "keys.txt")
    assert core.provider_key_file(tmp_path, "gemini").parent.name == "google_data"


def test_dashboard_services_paid_metadata():
    from dashboard.api.services import config_service as cs
    from dashboard.api.services import model_service as ms
    assert cs.providers() == (
        ["openrouter", "nvidia", "groq", "kilo", "dahl", "inferaft"]
        + PAID + ["local"])
    provs = {p["key"]: p for p in ms.providers()}
    assert provs["anthropic"]["tier"] == "paid"
    assert provs["anthropic"]["requires_key"] is True
    assert provs["kilo"]["tier"] == "no_api_key"
    assert provs["kilo"]["requires_key"] is False
    assert provs["dahl"]["tier"] == "paid"
    assert provs["inferaft"]["tier"] == "paid"
    assert provs["groq"]["tier"] == "free"
    assert provs["groq"]["requires_key"] is True
    cat = ms.catalogue("anthropic", free_only=True)
    assert cat["ok"] is True and cat["tier"] == "paid"
    assert cat["models"] and cat["models"][0]["is_free"] is False


def test_cli_flags():
    src = (REPO / "atlas" / "bin" / "atlas").read_text()
    for slug in PAID:
        assert f'("{slug}",' in src
    for alias in ("gemini", "kimi", "qwen"):
        assert f'("{alias}",' in src
    assert "PAID TIER" in src


def test_switch_menu_sections(capsys, monkeypatch, tmp_path):
    sys.path.insert(0, str(REPO / "atlas" / "bin"))
    import switch as switch_mod
    # No configured provider -> default Kilo; paid collapsed behind More.
    monkeypatch.setattr(switch_mod, "RUNTIME_PROVIDER_FILE",
                        tmp_path / "runtime_provider.json")
    answers = iter(["m", ""])   # expand paid, then Enter = default
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert switch_mod._pick_provider() == "Kilo"
    out = capsys.readouterr().out
    assert (out.index("FREE — API KEY REQUIRED")
            < out.index("FREE — NO API KEY")
            < out.index("PAID — BILLED TO YOUR ACCOUNT")
            < out.index("LOCAL MODELS"))
    assert "More providers…" in out
    # After expanding, every paid maker is listed.
    for label in ("Dahl", "Inferaft", "OpenAI", "Anthropic", "Google", "xAI",
                  "DeepSeek", "Z.ai", "Moonshot", "MiniMax", "Alibaba",
                  "Mistral", "Cohere"):
        assert label in out
