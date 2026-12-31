"""Per-request routing lane (``_atlas_route``) — ARCHITECTURE.md §2.

Pins the contract: internal route field stripped before upstream,
honoured only from loopback or with a valid ATLAS_API_TOKEN, exact
routed model bypassing force-default for that request only,
per-provider lazy/cached KeyPools from each provider's own key file
(keyless kilo/local), translation/compat/headers/URLs following the
routed provider, global provider/pool/runtime file untouched, clean
400s, streaming tool calls passing through, route telemetry headers.
"""
from __future__ import annotations

import asyncio
import inspect
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import proxy.config as cfg
import proxy.main as main_mod
import proxy.routes as routes_mod
from proxy.keypool import KeyPool
from proxy.proxy import ProxyCore

GLOBAL_KEY = "sk-global-aaaaaaaaaaaaaaaaaaaa"
OR_FILE_KEY = "sk-orfile-bbbbbbbbbbbbbbbbbbbb"
NV_KEY = "nvapi-routed-cccccccccccccccc"
ANT_KEY = "sk-ant-routed-dddddddddddddddd"
DAHL_KEY = "dahl_routed-eeeeeeeeeeeeeeeeee"


class FakeUpstream:
    """httpx transport stub recording requests, replaying canned replies."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        async def _h(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            result = self.handler(request)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, httpx.Response) and result.headers.get(
                "content-type", ""
            ).startswith("text/event-stream"):
                payload = result.content

                async def _agen():
                    yield payload

                return httpx.Response(
                    result.status_code, content=_agen(),
                    headers=dict(result.headers),
                )
            return result

        return httpx.MockTransport(_h)

    def sent(self, index=-1) -> dict:
        return json.loads(self.requests[index].content or b"{}")


def _handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content or b"{}")
    if body.get("stream"):
        sse = (
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"id":"call_1","type":"function","function":'
            '{"name":"get_weather","arguments":""}}]}}]}\n\n'
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"{\\"city\\":\\"Wigan\\"}"}}]},'
            '"finish_reason":"tool_calls"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200, content=sse.encode(),
            headers={"content-type": "text/event-stream"},
        )
    return httpx.Response(200, json={
        "id": "chatcmpl-1", "model": body.get("model", "m"),
        "choices": [{"message": {"role": "assistant",
                                 "content": f"hello from {body.get('model')}"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1},
    })


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """Global core = openrouter; every provider pointed at a fake host
    with its own tmp key file. Loopback + remote TestClients."""
    key_files = {}
    for name, key in (
        ("openrouter", OR_FILE_KEY), ("nvidia", NV_KEY),
        ("anthropic", ANT_KEY), ("dahl", DAHL_KEY),
    ):
        path = tmp_path / f"{name}_keys.txt"
        path.write_text(key + "\n", encoding="utf-8")
        key_files[name] = path
    empty_keys = tmp_path / "empty_keys.txt"
    empty_keys.write_text("", encoding="utf-8")

    overrides = {
        "openrouter": dict(base_url="https://openrouter.test/api/v1",
                           key_file=str(key_files["openrouter"])),
        "nvidia": dict(base_url="https://nvidia.test/v1",
                       key_file=str(key_files["nvidia"])),
        "anthropic": dict(base_url="https://anthropic.test/v1",
                          key_file=str(key_files["anthropic"])),
        "dahl": dict(base_url="https://dahl.test/v1",
                     key_file=str(key_files["dahl"])),
        "kilo": dict(base_url="https://kilo.test/v1"),
        "local": dict(base_url="https://local.test/v1",
                      api_key="local-secret-key"),
        "inferaft": dict(base_url="https://inferaft.test/v1",
                         key_file=str(empty_keys)),
    }
    for name, changes in overrides.items():
        monkeypatch.setitem(
            cfg.PROVIDERS, name, replace(cfg.PROVIDERS[name], **changes))

    runtime_file = tmp_path / "runtime_provider.json"
    runtime_file.write_text(
        json.dumps({"provider": "openrouter", "model": "global/model"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "RUNTIME_PROVIDER_FILE", str(runtime_file))
    monkeypatch.setattr(cfg, "PROVIDER", "openrouter")
    monkeypatch.setattr(cfg, "ATLAS_API_TOKEN", "")
    for name in ("openrouter", "nvidia", "kilo", "dahl", "local"):
        monkeypatch.setitem(cfg._FORCE_BY_PROVIDER, name, True)

    fake = FakeUpstream(_handler)
    core = ProxyCore(KeyPool([GLOBAL_KEY]), provider="openrouter")
    core.client = httpx.AsyncClient(transport=fake.transport())
    main_mod.app.state.proxy_core = core
    routes_mod.proxy = core
    loopback = TestClient(
        main_mod.app, raise_server_exceptions=False,
        client=("127.0.0.1", 5000),
    )
    remote = TestClient(
        main_mod.app, raise_server_exceptions=False,
        client=("203.0.113.9", 5000),
    )
    yield SimpleNamespace(
        fake=fake, core=core, loopback=loopback, remote=remote,
        key_files=key_files, runtime_file=runtime_file,
        monkeypatch=monkeypatch,
    )
    main_mod.app.state.proxy_core = None
    routes_mod.proxy = None


def _routed(provider, model, **extra):
    body = {
        "model": "client-chosen-model",
        "messages": [{"role": "user", "content": "hi"}],
        "_atlas_route": {"provider": provider, "model": model},
    }
    body.update(extra)
    return body


# ---------------------------------------------------------------------------
# Core routing: exact model, own pool/key/URL, compat, strip, telemetry
# ---------------------------------------------------------------------------

def test_routed_chat_exact_model_own_key_url_and_strip(env):
    r = env.loopback.post("/v1/chat/completions", json=_routed(
        "nvidia", "vendor/routed-model",
        system="Be terse.", output_config={"effort": "high"},
        tools=[{"type": "function", "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {}}}}],
    ))
    assert r.status_code == 200, r.text
    req = env.fake.requests[-1]
    assert str(req.url) == "https://nvidia.test/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {NV_KEY}"
    sent = env.fake.sent()
    # Exact routed model despite force-default + a different client model.
    assert sent["model"] == "vendor/routed-model"
    # Internal field never reaches upstream.
    assert "_atlas_route" not in sent
    # NVIDIA strict compat followed the routed provider.
    assert "system" not in sent and "output_config" not in sent
    assert sent["messages"][0]["role"] == "system"
    # OpenRouter harness referer is not presented to another upstream.
    assert "hermes-agent" not in req.headers.get("http-referer", "")
    # Route telemetry.
    assert r.headers["x-atlas-provider"] == "nvidia"
    assert r.headers["x-atlas-model"] == "vendor/routed-model"
    # Global state untouched.
    assert env.core.provider == "openrouter"
    assert env.core.routed_model is None
    assert cfg.PROVIDER == "openrouter"
    assert json.loads(env.runtime_file.read_text())["provider"] == "openrouter"


def test_global_request_after_routed_still_force_default(env):
    env.loopback.post(
        "/v1/chat/completions", json=_routed("nvidia", "vendor/routed-model"))
    r = env.loopback.post("/v1/chat/completions", json={
        "model": "client-chosen-model",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text
    req = env.fake.requests[-1]
    assert str(req.url).startswith("https://openrouter.test/")
    assert req.headers["authorization"] == f"Bearer {GLOBAL_KEY}"
    assert env.fake.sent()["model"] == cfg.get_default_model()
    assert "x-atlas-provider" not in r.headers


def test_routed_same_as_global_uses_own_pool_not_global(env):
    r = env.loopback.post(
        "/v1/chat/completions", json=_routed("openrouter", "vendor/or-model"))
    assert r.status_code == 200, r.text
    # Per-provider pool loads openrouter's own key file; the global
    # pool's key is not reused even though the provider matches.
    assert env.fake.requests[-1].headers["authorization"] == \
        f"Bearer {OR_FILE_KEY}"
    assert env.fake.sent()["model"] == "vendor/or-model"


def test_provider_alias_normalised(env):
    r = env.loopback.post(
        "/v1/chat/completions", json=_routed("nv", "vendor/alias-model"))
    assert r.status_code == 200, r.text
    assert r.headers["x-atlas-provider"] == "nvidia"
    assert env.fake.sent()["model"] == "vendor/alias-model"


def test_keyless_kilo_and_local(env):
    r = env.loopback.post(
        "/v1/chat/completions", json=_routed("kilo", "kilo-auto/free"))
    assert r.status_code == 200, r.text
    req = env.fake.requests[-1]
    assert str(req.url) == "https://kilo.test/v1/chat/completions"
    assert "authorization" not in req.headers
    assert env.fake.sent()["model"] == "kilo-auto/free"

    r = env.loopback.post(
        "/v1/chat/completions", json=_routed("local", "my-local-model"))
    assert r.status_code == 200, r.text
    req = env.fake.requests[-1]
    assert str(req.url) == "https://local.test/v1/chat/completions"
    # Local's optional single key rides the provider config.
    assert req.headers["authorization"] == "Bearer local-secret-key"
    assert env.fake.sent()["model"] == "my-local-model"


def test_empty_key_file_provider_clean_503(env):
    r = env.loopback.post(
        "/v1/chat/completions", json=_routed("inferaft", "deepseek-x"))
    assert r.status_code == 503, r.text
    assert "inferaft" in r.json()["error"]["message"]
    assert r.headers["x-atlas-provider"] == "inferaft"
    assert env.fake.requests == []


def test_dahl_routed_model_never_swapped_on_capacity(env):
    def capacity(request):
        return httpx.Response(429, json={"error": {"message": (
            "model_concurrency: at concurrency capacity. "
            "Other models available now: MiniMaxAI/MiniMax-M2.7")}})

    env.fake.handler = capacity
    r = env.loopback.post(
        "/v1/chat/completions",
        json=_routed("dahl", "deepseek-ai/DeepSeek-V4-Flash-0731"))
    assert r.status_code == 429, r.text
    # Exact routed model: no silent sibling fallback, one upstream call.
    assert len(env.fake.requests) == 1
    assert env.fake.sent()["model"] == "deepseek-ai/DeepSeek-V4-Flash-0731"


# ---------------------------------------------------------------------------
# Auth: loopback OR valid token, else secure reject (no silent fallback)
# ---------------------------------------------------------------------------

def test_remote_without_token_rejected(env):
    r = env.remote.post(
        "/v1/chat/completions", json=_routed("nvidia", "vendor/m"))
    assert r.status_code == 403, r.text
    assert env.fake.requests == []


def test_remote_wrong_token_rejected_valid_token_honoured(env):
    env.monkeypatch.setattr(cfg, "ATLAS_API_TOKEN", "route-token-123")
    r = env.remote.post(
        "/v1/chat/completions", json=_routed("nvidia", "vendor/m"),
        headers={"Authorization": "Bearer wrong-token"})
    assert r.status_code == 403, r.text
    assert env.fake.requests == []

    r = env.remote.post(
        "/v1/chat/completions", json=_routed("nvidia", "vendor/m"),
        headers={"Authorization": "Bearer route-token-123"})
    assert r.status_code == 200, r.text
    assert env.fake.sent()["model"] == "vendor/m"

    r = env.remote.post(
        "/v1/chat/completions", json=_routed("kilo", "kilo-auto/free"),
        headers={"X-Atlas-Token": "route-token-123"})
    assert r.status_code == 200, r.text


def test_remote_unknown_provider_is_403_not_registry_probe(env):
    r = env.remote.post(
        "/v1/chat/completions", json=_routed("nope", "vendor/m"))
    assert r.status_code == 403, r.text
    assert env.fake.requests == []


def test_unrouted_remote_request_unaffected(env):
    # No route field: existing behaviour (auth gate is main.py's job).
    r = env.remote.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Validation: unknown provider / empty model / malformed -> clean 400
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", [
    {"provider": "nope", "model": "vendor/m"},
    {"provider": "", "model": "vendor/m"},
    {"model": "vendor/m"},
    {"provider": "nvidia", "model": ""},
    {"provider": "nvidia", "model": "   "},
    {"provider": "nvidia"},
    {"provider": "nvidia", "model": "has space"},
    {"provider": "nvidia", "model": "modèle-ü"},
    {"provider": 42, "model": "vendor/m"},
    {"provider": "nvidia", "model": 42},
    "nvidia/vendor-m",
    ["nvidia", "vendor/m"],
])
def test_invalid_route_clean_400(env, route):
    r = env.loopback.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "hi"}],
        "_atlas_route": route,
    })
    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert env.fake.requests == []


def test_null_route_is_auto(env):
    r = env.loopback.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "hi"}],
        "_atlas_route": None,
    })
    assert r.status_code == 200, r.text
    assert "_atlas_route" not in env.fake.sent()


# ---------------------------------------------------------------------------
# Pools: lazy, cached, per-provider, key-file freshness
# ---------------------------------------------------------------------------

def test_pool_lazy_cached_and_isolated(env):
    assert env.core._route_pools == {}
    nv1 = env.core._pool_for_route("nvidia")
    nv2 = env.core._pool_for_route("nvidia")
    kilo = env.core._pool_for_route("kilo")
    local = env.core._pool_for_route("local")
    assert nv1 is nv2  # cached
    assert nv1 is not env.core.pool
    assert kilo.keyless_mode and local.keyless_mode
    assert kilo is not local
    assert nv1.next_key()[0] == NV_KEY

    clone_a = env.core.for_route("nvidia", "vendor/a")
    clone_b = env.core.for_route("kilo", "kilo-auto/free")
    assert clone_a.pool is nv1 and clone_b.pool is kilo
    assert clone_a.provider == "nvidia" and clone_a.routed_model == "vendor/a"
    assert clone_b.provider == "kilo"
    # Shared transport + free-tier cap; global core untouched.
    assert clone_a.client is env.core.client
    assert clone_a._free_sem is env.core._free_sem
    assert env.core.provider == "openrouter"
    assert env.core.routed_model is None


def test_pool_rebuilt_when_key_file_changes(env):
    pool_before = env.core._pool_for_route("nvidia")
    assert pool_before.next_key()[0] == NV_KEY
    env.key_files["nvidia"].write_text(
        "nvapi-rotated-ffffffffffffffffffff\n", encoding="utf-8")
    pool_after = env.core._pool_for_route("nvidia")
    assert pool_after is not pool_before
    assert pool_after.next_key()[0] == "nvapi-rotated-ffffffffffffffffffff"


# ---------------------------------------------------------------------------
# Concurrency isolation + streaming tool calls
# ---------------------------------------------------------------------------

def test_concurrent_routed_and_global_isolation(env):
    async def slow_handler(request):
        await asyncio.sleep(0.02)
        return _handler(request)

    env.fake.handler = slow_handler

    async def run():
        transport = httpx.ASGITransport(
            app=main_mod.app, client=("127.0.0.1", 5000))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://proxy.test"
        ) as client:
            return await asyncio.gather(
                client.post("/v1/chat/completions",
                            json=_routed("nvidia", "vendor/nv-model")),
                client.post("/v1/chat/completions",
                            json=_routed("kilo", "kilo-auto/free")),
                client.post("/v1/chat/completions", json={
                    "model": "client-chosen-model",
                    "messages": [{"role": "user", "content": "hi"}]}),
            )

    r_nv, r_kilo, r_global = asyncio.run(run())
    assert r_nv.status_code == r_kilo.status_code == r_global.status_code == 200
    assert r_nv.headers["x-atlas-model"] == "vendor/nv-model"
    assert r_kilo.headers["x-atlas-model"] == "kilo-auto/free"
    assert "x-atlas-provider" not in r_global.headers
    by_host = {}
    for req in env.fake.requests:
        by_host.setdefault(req.url.host, []).append(req)
    assert by_host["nvidia.test"][0].headers["authorization"] == \
        f"Bearer {NV_KEY}"
    assert "authorization" not in by_host["kilo.test"][0].headers
    assert by_host["openrouter.test"][0].headers["authorization"] == \
        f"Bearer {GLOBAL_KEY}"
    sent_models = {env.fake.sent(i)["model"]
                   for i in range(len(env.fake.requests))}
    assert "vendor/nv-model" in sent_models
    assert "kilo-auto/free" in sent_models
    assert cfg.get_default_model() in sent_models
    assert env.core.provider == "openrouter"


def test_streaming_tool_calls_pass_through_routed(env):
    r = env.loopback.post("/v1/chat/completions", json=_routed(
        "nvidia", "vendor/stream-model", stream=True))
    assert r.status_code == 200, r.text
    assert "get_weather" in r.text
    assert "Wigan" in r.text
    assert '"finish_reason":"tool_calls"' in r.text.replace(" ", "")
    assert r.headers["x-atlas-provider"] == "nvidia"
    assert r.headers["x-atlas-model"] == "vendor/stream-model"
    assert env.fake.sent()["model"] == "vendor/stream-model"
    assert "_atlas_route" not in env.fake.sent()


# ---------------------------------------------------------------------------
# /v1/messages: native + OpenAI-compatible routed providers
# ---------------------------------------------------------------------------

def test_messages_routed_native_anthropic(env):
    r = env.loopback.post("/v1/messages", json=_routed(
        "anthropic", "claude-routed-1", max_tokens=16))
    assert r.status_code == 200, r.text
    req = env.fake.requests[-1]
    assert str(req.url) == "https://anthropic.test/v1/messages"
    assert req.headers["x-api-key"] == ANT_KEY
    assert req.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in req.headers
    assert env.fake.sent()["model"] == "claude-routed-1"
    assert "_atlas_route" not in env.fake.sent()
    assert r.headers["x-atlas-provider"] == "anthropic"


def test_messages_routed_openai_compatible_converts(env):
    r = env.loopback.post("/v1/messages", json=_routed(
        "nvidia", "vendor/msg-model", max_tokens=16))
    assert r.status_code == 200, r.text
    req = env.fake.requests[-1]
    assert str(req.url) == "https://nvidia.test/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {NV_KEY}"
    assert "anthropic-version" not in req.headers
    body = r.json()
    assert body["type"] == "message"
    assert any("hello from vendor/msg-model" in (b.get("text") or "")
               for b in body["content"])
    assert r.headers["x-atlas-model"] == "vendor/msg-model"


def test_messages_routed_stream_model_in_message_start(env):
    r = env.loopback.post("/v1/messages", json=_routed(
        "nvidia", "vendor/stream-msg", max_tokens=16, stream=True))
    assert r.status_code == 200, r.text
    assert "message_start" in r.text
    assert "vendor/stream-msg" in r.text
    assert "tool_use" in r.text  # streamed tool call converted, not dropped
    assert r.headers["x-atlas-provider"] == "nvidia"


def test_messages_remote_route_rejected(env):
    r = env.remote.post("/v1/messages", json=_routed(
        "nvidia", "vendor/m", max_tokens=16))
    assert r.status_code == 403, r.text
    assert env.fake.requests == []


# ---------------------------------------------------------------------------
# Defence in depth: strip + exact model below the route layer
# ---------------------------------------------------------------------------

def test_strip_and_exact_model_below_route_layer(env):
    from proxy.classify import _enforce_default_model
    from proxy.translation import prepare_chat_body

    out = prepare_chat_body(
        _routed("nvidia", "vendor/x"),
        provider="nvidia", routed_model="vendor/x",
    )
    assert out["model"] == "vendor/x"
    assert "_atlas_route" not in out

    raw = json.dumps(_routed("nvidia", "vendor/x")).encode()
    enforced = json.loads(_enforce_default_model(
        raw, "nvidia", routed_model="vendor/exact"))
    assert enforced["model"] == "vendor/exact"
    assert "_atlas_route" not in enforced

    # Even without a route, a stray field is stripped, never forwarded.
    enforced = json.loads(_enforce_default_model(raw, "openrouter"))
    assert "_atlas_route" not in enforced
    assert enforced["model"] == cfg.get_default_model()


def test_reasoning_cache_keyed_by_routed_provider(env):
    from proxy.translation_pkg.base import (
        _REASONING_MODE_CACHE,
        _resolve_reasoning_mode,
        note_reasoning_rejected,
    )

    note_reasoning_rejected("vendor/shared", provider="nvidia")
    try:
        assert _resolve_reasoning_mode(
            "vendor/shared", provider="nvidia") == "strip"
        assert _resolve_reasoning_mode(
            "vendor/shared", provider="openrouter") != "strip"
    finally:
        _REASONING_MODE_CACHE.pop(("nvidia", "vendor/shared"), None)
