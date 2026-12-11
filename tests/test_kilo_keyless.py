"""Keyless provider support (Kilo anonymous tier) — Option B architecture.

Contract under test:
  - KeyPool.keyless() never raises, never returns a credential string.
  - ProxyCore with a keyless provider sends NO Authorization header.
  - mark_error(429) applies a cooling window (Retry-After floor honoured);
    forward() fast-fails 503 while cooling instead of storming.
  - Strict NVIDIA param-stripping does NOT apply to kilo; OpenAI-compat
    repair budget DOES (registry flags, not name checks).
  - Provider-scoped runtime model: a model recorded under a different
    provider never leaks into the active provider's resolution.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from proxy.config import (
    PROVIDERS,
    get_provider_config,
    provider_requires_key,
    provider_strict_param_compat,
)
from proxy.keypool import KeyPool


def test_kilo_registry_entry_is_keyless_and_tolerant():
    cfg = PROVIDERS["kilo"]
    assert cfg.requires_key is False
    assert cfg.auth_mode == "none"
    assert cfg.native_messages is False
    assert cfg.strict_param_compat is False
    assert cfg.free_tier_always is True
    assert cfg.base_url == "https://ai-gateway.kilo.ai/api/v1"
    assert cfg.chat_url == "https://ai-gateway.kilo.ai/api/v1/chat/completions"
    assert cfg.models_url == "https://ai-gateway.kilo.ai/api/v1/models"
    assert provider_requires_key("kilo") is False
    assert provider_strict_param_compat("kilo") is False
    assert provider_strict_param_compat("nvidia") is True
    assert provider_requires_key("openrouter") is True


def test_unknown_provider_raises_not_silent_openrouter():
    with pytest.raises(KeyError):
        get_provider_config("no-such-provider")


def test_keyless_pool_next_key_never_raises_or_returns_credential():
    pool = KeyPool.keyless()
    key, idx, healthy = pool.next_key()
    assert key is None
    assert idx == KeyPool.KEYLESS_INDEX == -1
    assert healthy is True
    assert pool.keyless_mode is True
    assert pool.total == 0


def test_keyless_acquire_release_mark_success_cycle():
    asyncio.run(_keyless_cycle())


async def _keyless_cycle():
    pool = KeyPool.keyless()
    _k, idx, _h = pool.next_key()
    await pool.acquire(idx)
    assert pool.stats()["in_flight"] == 1
    await pool.release(idx)
    assert pool.stats()["in_flight"] == 0
    # release clamps at zero — double-release is harmless
    await pool.release(idx)
    assert pool.stats()["in_flight"] == 0
    await pool.mark_success(idx, 12.0)
    assert pool.stats()["healthy"] == 1
    assert pool.stats()["keyless"] is True
    assert pool.detailed_stats()[0]["keyless"] is True


def test_keyless_429_cools_down_and_retry_after_is_a_floor():
    asyncio.run(_keyless_429())


async def _keyless_429():
    pool = KeyPool.keyless()
    _k, idx, healthy = pool.next_key()
    assert healthy is True
    await pool.mark_error(idx, 429, retry_after=120.0)
    _k2, _idx2, healthy2 = pool.next_key()
    assert healthy2 is False  # inside cooldown → callers fast-fail 503
    s = pool.stats()
    assert s["cooling"] == 1
    assert s["healthy"] == 0
    # a short retry_after must never shorten the existing window
    await pool.mark_error(idx, 429, retry_after=1.0)
    d = pool.detailed_stats()[0]
    assert d["cooldown_remaining_s"] > 60.0
    await pool.mark_success(idx, 5.0)
    assert pool.next_key()[2] is True


def test_keyless_request_faults_never_cool():
    asyncio.run(_keyless_faults())


async def _keyless_faults():
    pool = KeyPool.keyless()
    _k, idx, _h = pool.next_key()
    for status in (400, 404, 422, 403, 413):
        await pool.mark_error(idx, status)
        assert pool.next_key()[2] is True, status


def test_keyless_reload_is_noop():
    asyncio.run(_keyless_reload())


async def _keyless_reload():
    pool = KeyPool.keyless()
    added, removed, kept = await pool.reload_keys(["sk-fake"])
    assert (added, removed, kept) == (0, 0, 0)
    assert pool.next_key()[0] is None


def _bare_core(provider: str, pool: KeyPool) -> object:
    from proxy.proxy import ProxyCore

    core = ProxyCore.__new__(ProxyCore)
    core.pool = pool
    core.provider = provider
    return core


def test_headers_keyless_sends_no_authorization():
    core = _bare_core("kilo", KeyPool.keyless())
    h = core._headers(None)
    assert "Authorization" not in h
    assert h["Content-Type"] == "application/json"


def test_headers_bearer_provider_sends_bearer():
    core = _bare_core("openrouter", KeyPool(["sk-test"]))
    h = core._headers("sk-test")
    assert h["Authorization"] == "Bearer sk-test"


def test_is_nvidia_strict_flag_only_nvidia():
    import proxy.config as cfg
    from proxy.translation_pkg.base import _is_nvidia

    orig = cfg.PROVIDER
    try:
        cfg.PROVIDER = "kilo"
        import proxy.translation_pkg.base as base
        base.PROVIDER = "kilo"  # _resolve uses config.PROVIDER via getter
        assert _is_nvidia() is False
        cfg.PROVIDER = "nvidia"
        base.PROVIDER = "nvidia"
        assert _is_nvidia() is True
    finally:
        cfg.PROVIDER = orig


def test_repair_budget_kilo_openai_compat_not_strict():
    import proxy.config as cfg
    from proxy.classify import _repair_fields_for_status

    orig = cfg.PROVIDER
    try:
        cfg.PROVIDER = "kilo"
        fields = _repair_fields_for_status(
            b'{"model":"kilo-auto/free","messages":[]}', b"{}")
        # kilo is OpenAI-compatible → NVIDIA-style fallback field order,
        # capped by NVIDIA_MAX_REPAIR_ATTEMPTS (4)
        assert fields[:1] == ["output_config"]
        assert len(fields) <= 4
    finally:
        cfg.PROVIDER = orig


class _CapturingTransport(httpx.AsyncBaseTransport):
    """Records the last request; replies with a canned chat completion."""

    def __init__(self, status: int = 200, body: dict | None = None,
                 headers: dict | None = None):
        self.last_request: httpx.Request | None = None
        self._status = status
        self._body = body or {
            "id": "x", "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        self._headers = headers or {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.last_request = request
        payload = json.dumps(self._body).encode()
        return httpx.Response(
            self._status, content=payload,
            headers={"content-type": "application/json", **self._headers},
            request=request,
        )


def test_keyless_forward_sends_no_authorization_on_wire():
    """End-to-end (mocked upstream): a kilo request carries no Bearer token."""
    asyncio.run(_keyless_forward_wire())


async def _keyless_forward_wire():
    from proxy.proxy import ProxyCore

    transport = _CapturingTransport()
    core = ProxyCore(KeyPool.keyless(), provider="kilo")
    core.client = httpx.AsyncClient(transport=transport)
    try:
        resp = await core.forward(
            "POST",
            PROVIDERS["kilo"].chat_url,
            body=json.dumps({
                "model": "kilo-auto/free",
                "messages": [{"role": "user", "content": "hi"}],
            }).encode(),
            request_id="rid-keyless",
        )
        assert resp.status_code == 200
        req = transport.last_request
        assert req is not None
        assert "authorization" not in {k.lower() for k in req.headers}
        assert str(req.url) == PROVIDERS["kilo"].chat_url
    finally:
        await core.client.aclose()
        await core.stop()


def test_keyless_forward_429_then_cooldown_fast_fail():
    """429 → bounded attempts; next forward fast-fails 503 while cooling."""
    asyncio.run(_keyless_forward_429())


async def _keyless_forward_429():
    from proxy.proxy import ProxyCore

    transport = _CapturingTransport(
        status=429,
        body={"error": {"message": "Rate limit exceeded", "code": 429}},
        headers={"retry-after": "120"},
    )
    core = ProxyCore(KeyPool.keyless(), provider="kilo")
    core.client = httpx.AsyncClient(transport=transport)
    try:
        cfg_mod = __import__("proxy.config", fromlist=["MAX_RETRIES"])
        orig = cfg_mod.MAX_RETRIES
        cfg_mod.MAX_RETRIES = 1
        import proxy.proxy as pmod
        pmod.MAX_RETRIES = 1
        try:
            resp = await core.forward(
                "POST", PROVIDERS["kilo"].chat_url,
                body=b'{"model":"kilo-auto/free","messages":[]}',
                request_id="rid-429",
            )
        finally:
            pmod.MAX_RETRIES = orig
            cfg_mod.MAX_RETRIES = orig
        assert resp.status_code == 429
        # cooling now: a fresh forward must fast-fail 503 without sending
        before = transport.last_request
        resp2 = await core.forward(
            "POST", PROVIDERS["kilo"].chat_url,
            body=b'{"model":"kilo-auto/free","messages":[]}',
            request_id="rid-429b",
        )
        assert resp2.status_code == 503
        assert transport.last_request is before
    finally:
        await core.client.aclose()
        await core.stop()


def test_runtime_model_scoped_to_provider(tmp_path, monkeypatch):
    """A model recorded under provider X must not resolve under provider Y."""
    import proxy.config as cfg

    rp = tmp_path / "runtime_provider.json"
    rp.write_text(json.dumps(
        {"provider": "openrouter", "model": "some/or-model:free"}))
    monkeypatch.setattr(cfg, "RUNTIME_PROVIDER_FILE", str(rp))
    assert cfg._load_runtime_model_for("openrouter") == "some/or-model:free"
    assert cfg._load_runtime_model_for("kilo") is None
    assert cfg._load_runtime_model_for("nvidia") is None

    rp.write_text(json.dumps(
        {"provider": "kilo", "model": "nvidia/nemotron-3-ultra-550b-a55b:free"}))
    assert cfg._load_runtime_model_for("kilo") == "nvidia/nemotron-3-ultra-550b-a55b:free"
    assert cfg._load_runtime_model_for("openrouter") is None


def test_kilo_data_dir_derives_from_canonical_data_dir(tmp_path):
    """kilo_data lives under the one canonical DATA_DIR (no home hardcode)."""
    from proxy.providers import build_providers

    regs = build_providers(str(tmp_path))
    assert regs["kilo"].key_file == str(tmp_path / "kilo_data" / "keys.txt")
    assert regs["openrouter"].key_file.endswith("openrouter_data/openroute_keys.txt")
    assert regs["nvidia"].key_file.endswith("nvda_data/keys.txt")
