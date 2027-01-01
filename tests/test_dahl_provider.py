"""Dahl Inference provider wiring (trial/prepaid credits, paid)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas"))

from bin import models as m  # noqa: E402
from proxy.config import PROVIDERS, provider_requires_key  # noqa: E402
from proxy.providers import build_providers  # noqa: E402
from proxy.keypool import load_keys  # noqa: E402


def test_dahl_registry_entry(tmp_path):
    cfg = build_providers(str(tmp_path))["dahl"]
    assert cfg.base_url == "https://inference.dahl.global/v1"
    assert cfg.chat_url == "https://inference.dahl.global/v1/chat/completions"
    assert cfg.models_url == "https://inference.dahl.global/v1/models"
    assert cfg.default_model == "deepseek-ai/DeepSeek-V4-Flash-0731"
    assert cfg.key_prefix == "dahl_"
    assert cfg.key_file == str(tmp_path / "dahl_data" / "keys.txt")
    assert cfg.requires_key is True
    assert cfg.auth_mode == "bearer"
    assert cfg.native_messages is False
    assert cfg.strict_param_compat is False
    assert cfg.free_tier_always is False
    assert cfg.category == cfg.tier == "paid"
    assert cfg.behavior_profile == "openrouter"
    assert cfg.free_tier_models == ()
    assert cfg.default_model in cfg.fallback_models
    assert "$0.02 per 1M" in cfg.description
    assert "100M one-time signup grant" in cfg.description
    assert "expire after 7 days" in cfg.description
    assert "dahl" in PROVIDERS
    assert provider_requires_key("dahl") is True


def test_dahl_models_parse_and_cache(tmp_path, monkeypatch):
    async def fake_fetch():
        return [
            {"id": "MiniMaxAI/MiniMax-M2.7", "object": "model"},
            {"id": "deepseek-ai/DeepSeek-V4-Flash-0731", "object": "model"},
            {"id": "zai-org/GLM-5.3-Flash", "object": "model"},
        ]

    monkeypatch.setattr(m, "_fetch_dahl_raw", fake_fetch)
    # Trial/prepaid credits: free-only surface is empty.
    assert asyncio.run(m.dahl_models(tmp_path, ttl=3600, free_only=True)) == []
    models = asyncio.run(m.dahl_models(tmp_path, ttl=3600, free_only=False))
    assert {x.id for x in models} == {
        "MiniMaxAI/MiniMax-M2.7",
        "deepseek-ai/DeepSeek-V4-Flash-0731",
        "zai-org/GLM-5.3-Flash",
    }
    assert all(x.provider == "dahl" and not x.is_free for x in models)
    assert all(x.raw["paid"] is True for x in models)
    assert all(x.prompt_price == 0.00000002 for x in models)
    by_id = {x.id: x for x in models}
    assert by_id["deepseek-ai/DeepSeek-V4-Flash-0731"].context_length == 380_000
    assert (tmp_path / ".cache" / "dahl_models.json").exists()


def test_dahl_in_provider_menu():
    menu = {p.key: p for p in m.PROVIDER_MENU}
    assert menu["dahl"].category == menu["dahl"].tier == "paid"
    assert menu["openrouter"].category == "free"
    assert "not permanent free" in menu["dahl"].description
    assert menu["dahl"].behavior_profile == "openrouter"
    assert menu["nvidia"].behavior_profile == "nvidia"
    assert menu["kilo"].category == "no_api_key"


def test_dahl_is_not_free_tier():
    from proxy.proxy import _is_free_tier_model

    assert _is_free_tier_model(
        b'{"model":"deepseek-ai/DeepSeek-V4-Flash-0731"}', "dahl") is False
    assert _is_free_tier_model(
        b'{"model":"some/paid-model"}', "dahl") is False
    assert _is_free_tier_model(
        b'{"model":"some/model:free"}', "openrouter") is True


def test_dahl_wizard_category_is_paid():
    from setup.wizard import _PROVIDER_CHOICES

    choices = {slug: category for _n, _label, slug, category in _PROVIDER_CHOICES}
    assert choices["dahl"] == "paid"
    assert choices["openrouter"] == choices["nvidia"] == choices["groq"] == "free"
    assert choices["kilo"] == "no_api_key"


def test_dahl_key_file_loads(tmp_path):
    key_file = tmp_path / "keys.txt"
    key_file.write_text("# comment\ndahl_testkey123\nnot-a-key\n")
    assert load_keys(str(key_file)) == ["dahl_testkey123"]


def test_capacity_429_is_not_a_key_fault():
    from proxy.proxy import ProxyCore, _is_capacity_429
    from proxy.keypool import KeyPool

    body = b'{"error":{"code":"model_concurrency","message":"at concurrency capacity"}}'
    assert _is_capacity_429(429, body) is True
    assert _is_capacity_429(429, b'{"error":{"code":"rate_limit"}}') is False
    assert _is_capacity_429(500, body) is False

    pool = KeyPool(["dahl_testkey123"])
    core = ProxyCore(pool, provider="dahl")
    result = asyncio.run(core._classify_rejected_stream(0, 429, body, "test123"))
    assert result == "capacity"
    assert pool.stats()["healthy"] == 1
    assert pool.stats()["cooling"] == 0

def test_dahl_available_models_parsed_in_dahl_order():
    from proxy.proxy import _dahl_available_models

    body = (
        b'{"error":{"code":"model_concurrency","message":"at concurrency capacity. '
        b'Other models available now: MiniMaxAI/MiniMax-M2.7, '
        b'deepseek-ai/DeepSeek-V4-Flash-0731. You can switch"}}'
    )
    assert _dahl_available_models(body) == [
        "MiniMaxAI/MiniMax-M2.7",
        "deepseek-ai/DeepSeek-V4-Flash-0731",
    ]


def test_dahl_fallback_model_survives_force_default(monkeypatch):
    import json
    from proxy import classify

    monkeypatch.setattr(classify, "get_provider", lambda: "dahl")
    monkeypatch.setattr(classify, "get_force_default_model", lambda *_a: True)
    monkeypatch.setattr(classify, "get_default_model", lambda *_a: "zai-org/GLM-5.3-Flash")
    body = classify._enforce_default_model(
        b'{"model":"MiniMaxAI/MiniMax-M2.7","messages":[]}')
    assert json.loads(body)["model"] == "MiniMaxAI/MiniMax-M2.7"
    body = classify._enforce_default_model(
        b'{"model":"claude-sonnet-5","messages":[]}')
    assert json.loads(body)["model"] == "zai-org/GLM-5.3-Flash"


def test_dahl_capacity_falls_back_to_available_model(monkeypatch):
    import json
    from fastapi.responses import Response
    from proxy.keypool import KeyPool
    from proxy.proxy import ProxyCore

    core = ProxyCore(KeyPool(["dahl_testkey123"]), provider="dahl")
    core.client = object()
    seen = []

    async def fake_attempt(method, url, body, extra_headers, headers, key_idx, request_id, t0, attempt):
        model = json.loads(body)["model"]
        seen.append(model)
        if model == "zai-org/GLM-5.3-Flash":
            return Response(
                content=(
                    b'{"error":{"code":"model_concurrency","message":"at concurrency capacity. '
                    b'Other models available now: MiniMaxAI/MiniMax-M2.7, '
                    b'deepseek-ai/DeepSeek-V4-Flash-0731."}}'
                ),
                status_code=429,
                media_type="application/json",
            )
        return Response(content=b'{"ok":true}', status_code=200, media_type="application/json")

    monkeypatch.setattr(core, "_forward_streaming_attempt", fake_attempt)
    result = asyncio.run(core.forward(
        "POST", "https://inference.dahl.global/v1/chat/completions",
        body=b'{"model":"zai-org/GLM-5.3-Flash","messages":[],"stream":true}',
        stream=True, request_id="fallback-test",
    ))
    assert result.status_code == 200
    assert seen == ["zai-org/GLM-5.3-Flash", "MiniMaxAI/MiniMax-M2.7"]


def test_dahl_all_capacity_waits_retry_after_then_cycles(monkeypatch):
    import json
    from fastapi.responses import Response
    from proxy import proxy as proxy_mod
    from proxy.keypool import KeyPool
    from proxy.proxy import ProxyCore

    core = ProxyCore(KeyPool(["dahl_testkey123"]), provider="dahl")
    core.client = object()
    seen = []
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    async def fake_attempt(method, url, body, extra_headers, headers, key_idx, request_id, t0, attempt):
        model = json.loads(body)["model"]
        seen.append(model)
        if len(seen) <= 3:
            others = [m for m in (
                "MiniMaxAI/MiniMax-M2.7",
                "deepseek-ai/DeepSeek-V4-Flash-0731",
                "zai-org/GLM-5.3-Flash",
            ) if m != model]
            return Response(
                content=(
                    '{"error":{"code":"model_concurrency","message":"at concurrency capacity. '
                    f'Other models available now: {others[0]}, {others[1]}."}}}}'
                ).encode(),
                status_code=429,
                media_type="application/json",
                headers={"retry-after": "10"},
            )
        return Response(content=b'{"ok":true}', status_code=200, media_type="application/json")

    monkeypatch.setattr(proxy_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(core, "_forward_streaming_attempt", fake_attempt)
    result = asyncio.run(core.forward(
        "POST", "https://inference.dahl.global/v1/chat/completions",
        body=b'{"model":"zai-org/GLM-5.3-Flash","messages":[],"stream":true}',
        stream=True, request_id="cycle-test",
    ))
    assert result.status_code == 200
    assert sleeps == [10.0]
    assert seen[-1] == "zai-org/GLM-5.3-Flash"
