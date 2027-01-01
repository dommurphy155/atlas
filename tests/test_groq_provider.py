"""Groq free provider wiring (mocked upstream, no real key)."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas"))
sys.path.insert(0, str(REPO))

from bin import models as m  # noqa: E402
from proxy.config import PROVIDERS, provider_is_openai_compatible  # noqa: E402
from proxy.config import provider_requires_key  # noqa: E402
from proxy.keypool import KeyPool, load_keys  # noqa: E402
from proxy.providers import auth_headers, build_providers  # noqa: E402

GROQ_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b",
               "qwen/qwen3.8-27b"]


def test_groq_registry_entry(tmp_path):
    cfg = build_providers(str(tmp_path))["groq"]
    assert cfg.base_url == "https://api.groq.com/openai/v1"
    assert cfg.chat_url == "https://api.groq.com/openai/v1/chat/completions"
    assert cfg.models_url == "https://api.groq.com/openai/v1/models"
    assert cfg.default_model == "openai/gpt-oss-120b"
    assert cfg.key_prefix == "gsk_"
    assert cfg.key_file == str(tmp_path / "groq_data" / "keys.txt")
    assert cfg.requires_key is True
    assert cfg.auth_mode == "bearer"
    # OpenAI-compatible only: Anthropic bodies are translated.
    assert cfg.native_messages is False
    assert cfg.strict_param_compat is False
    assert cfg.category == cfg.tier == "free"
    assert cfg.behavior_profile == "openrouter"
    assert cfg.free_tier_always is True
    assert list(cfg.free_tier_models) == GROQ_MODELS
    assert "console.groq.com/keys" in cfg.description
    assert "not for huge contexts" in cfg.description
    assert "groq" in PROVIDERS
    assert provider_requires_key("groq") is True
    assert provider_is_openai_compatible("groq") is True
    assert auth_headers(cfg, "gsk_test") == {
        "Authorization": "Bearer gsk_test"}


def test_groq_free_catalogue_needs_no_key_or_network(tmp_path):
    models = asyncio.run(m.groq_models(tmp_path, free_only=True))
    assert [x.id for x in models] == GROQ_MODELS
    assert all(x.provider == "groq" and x.is_free for x in models)
    assert all(x.raw["rate_limits"] == {
        "rpm": 10, "rpd": 100, "tpm": 8_000, "tpd": 200_000}
        for x in models)
    assert all("tools" in x.raw["supported_parameters"] for x in models)


def test_groq_menu_wizard_selector_and_cli():
    menu = {p.key: p for p in m.PROVIDER_MENU}
    assert menu["groq"].category == menu["groq"].tier == "free"
    assert menu["groq"].requires_key is True
    assert "console.groq.com/keys" in menu["groq"].description
    # Dahl/Inferaft are paid credits lanes, never free menu rows.
    assert menu["dahl"].tier == menu["inferaft"].tier == "paid"

    from setup.wizard import _PROVIDER_CHOICES
    choices = {slug: (num, cat)
               for num, _l, slug, cat in _PROVIDER_CHOICES}
    assert choices["groq"] == ("3", "free")
    assert choices["dahl"] == ("5", "paid")
    assert choices["inferaft"] == ("6", "paid")

    sys.path.insert(0, str(REPO / "atlas" / "bin"))
    import selector as sel
    assert "small limits" in sel.SHORT_DESCRIPTIONS["groq"]
    assert "credits" in sel.SHORT_DESCRIPTIONS["dahl"]
    assert "credits" in sel.SHORT_DESCRIPTIONS["inferaft"]

    src = (REPO / "atlas" / "bin" / "atlas").read_text()
    assert '"--groq"' in src and "console.groq.com/keys" in src
    assert "switch --groq" in src


def test_groq_setup_key_file_and_prefix(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
    from setup import core
    core.ensure_data_dirs(tmp_path)
    assert (tmp_path / "data" / "groq_data").is_dir()
    assert core.groq_key_file(tmp_path) == (
        tmp_path / "data" / "groq_data" / "keys.txt")
    assert core.provider_key_file(tmp_path, "groq") == core.groq_key_file(
        tmp_path)
    assert core.key_prefix_ok("gsk_testkey123") is True

    key_file = tmp_path / "keys.txt"
    key_file.write_text("# comment\ngsk_testkey123\nnot-a-key\n")
    assert load_keys(str(key_file), "groq") == ["gsk_testkey123"]


def test_groq_wizard_collect_and_save_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_DATA_DIR", raising=False)
    from setup import wizard
    answers = iter(["gsk_wizardkey123"])
    monkeypatch.setattr(wizard.Prompt, "ask",
                        staticmethod(lambda *a, **k: next(answers)))
    monkeypatch.setattr(wizard.Confirm, "ask",
                        staticmethod(lambda *a, **k: False))
    keys = wizard._collect_groq_keys(tmp_path)
    assert keys == ["gsk_wizardkey123"]
    added, total = wizard._save_groq_keys(tmp_path, keys)
    assert (added, total) == (1, 1)
    assert wizard.core.read_keys(wizard.core.groq_key_file(tmp_path)) == keys


def test_brain_classifies_groq_free_and_credits_paid():
    from dashboard.api.services.atlas import brain

    def item(mid, prompt, completion, paid=False):
        return {"id": mid, "pricing_known": prompt is not None,
                "prompt_price": prompt or 0.0,
                "completion_price": completion or 0.0,
                "paid": paid, "context_length": 131072,
                "modalities": ["text"], "tool_calling": True}

    groq = brain.candidate_from_catalogue(
        "groq", "free", item("openai/gpt-oss-20b", 0.0, 0.0), 0)
    assert groq.cost_class == "free"
    dahl = brain.candidate_from_catalogue(
        "dahl", "paid",
        item("deepseek-ai/DeepSeek-V4-Flash-0731",
             0.00000002, 0.00000002, paid=True), 0)
    assert dahl.cost_class == "paid"
    inferaft = brain.candidate_from_catalogue(
        "inferaft", "paid", item("deepseek-v4.1-flash", None, None,
                                 paid=True), 0)
    assert inferaft.cost_class == "paid"
    # Auto-Free preference order contains Groq, never the credits lanes.
    for lane in ("voice", "planner"):
        assert "groq" in brain._PROVIDER_ORDER[lane]
        assert "dahl" not in brain._PROVIDER_ORDER[lane]
        assert "inferaft" not in brain._PROVIDER_ORDER[lane]


def test_dashboard_catalogue_groq_free_dahl_inferaft_paid(monkeypatch):
    from dashboard.api.services import model_service as ms
    # Mocked Dahl catalogue: no network, no cache writes in the repo.
    async def fake_dahl():
        return [{"id": "deepseek-ai/DeepSeek-V4-Flash-0731"}]
    monkeypatch.setattr(m, "_fetch_dahl_raw", fake_dahl)
    monkeypatch.setattr(m, "save_cache", lambda *a, **k: None)
    monkeypatch.setattr(m, "load_cached", lambda *a, **k: None)
    groq = ms.catalogue("groq", free_only=True)
    assert groq["ok"] is True and groq["tier"] == "free"
    assert [x["id"] for x in groq["models"]] == GROQ_MODELS
    assert all(x["is_free"] and x["pricing_known"] for x in groq["models"])
    for slug in ("dahl", "inferaft"):
        cat = ms.catalogue(slug, free_only=True)
        assert cat["ok"] is True and cat["tier"] == "paid", slug
        assert cat["models"], slug
        assert all(x["is_free"] is False and x["paid"] is True
                   for x in cat["models"]), slug
    provs = {p["key"]: p for p in ms.providers()}
    assert provs["groq"]["category"] == "free"
    assert provs["dahl"]["category"] == "paid"
    assert provs["inferaft"]["category"] == "paid"


class _CapturingTransport(httpx.AsyncBaseTransport):
    def __init__(self, body: bytes, content_type: str):
        self.last_request = None
        self._body = body
        self._content_type = content_type

    async def handle_async_request(self, request):
        self.last_request = request
        if self._content_type == "text/event-stream":
            payload = self._body

            async def _agen():
                yield payload

            return httpx.Response(
                200, content=_agen(),
                headers={"content-type": self._content_type},
                request=request)
        return httpx.Response(
            200, content=self._body,
            headers={"content-type": self._content_type}, request=request)


def test_groq_forward_tool_calls_bearer_mocked():
    asyncio.run(_groq_forward())


async def _groq_forward():
    from proxy.proxy import ProxyCore
    payload = {
        "id": "chatcmpl-1", "object": "chat.completion",
        "model": "openai/gpt-oss-120b",
        "choices": [{"message": {"role": "assistant", "content": None,
                                 "tool_calls": [{
                                     "id": "call_1", "type": "function",
                                     "function": {
                                         "name": "search",
                                         "arguments": '{"q": "x"}'}}]},
                     "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    transport = _CapturingTransport(
        json.dumps(payload).encode(), "application/json")
    core = ProxyCore(KeyPool(["gsk_testkey123"]), provider="groq")
    core.client = httpx.AsyncClient(transport=transport)
    try:
        resp = await core.forward(
            "POST", PROVIDERS["groq"].chat_url,
            body=json.dumps({
                "model": "openai/gpt-oss-120b",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {
                    "name": "search", "parameters": {"type": "object"}}}],
            }).encode(),
            request_id="rid-groq",
        )
        assert resp.status_code == 200
        req = transport.last_request
        assert str(req.url) == "https://api.groq.com/openai/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer gsk_testkey123"
        sent = json.loads(req.content)
        assert sent["tools"][0]["function"]["name"] == "search"
        body = json.loads(resp.body)
        call = body["choices"][0]["message"]["tool_calls"][0]
        assert call["function"]["name"] == "search"
    finally:
        await core.client.aclose()
        await core.stop()


def test_groq_streaming_sse_mocked():
    asyncio.run(_groq_stream())


async def _groq_stream():
    from proxy.proxy import ProxyCore
    sse = (
        b'data: {"choices":[{"delta":{"content":"hi"},'
        b'"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{},'
        b'"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    transport = _CapturingTransport(sse, "text/event-stream")
    core = ProxyCore(KeyPool(["gsk_testkey123"]), provider="groq")
    core.client = httpx.AsyncClient(transport=transport)
    try:
        resp = await core.forward(
            "POST", PROVIDERS["groq"].chat_url,
            body=b'{"model":"openai/gpt-oss-20b","messages":[],'
                 b'"stream":true}',
            stream=True, request_id="rid-groq-stream",
        )
        assert resp.status_code == 200
        chunks = [chunk async for chunk in resp.body_iterator]
        text = b"".join(
            c if isinstance(c, bytes) else c.encode() for c in chunks)
        assert b'"content":"hi"' in text
        assert b"[DONE]" in text
    finally:
        await core.client.aclose()
        await core.stop()


def test_groq_anthropic_translation_tool_calls():
    """Groq has no native /messages: the shared OpenAI-compatible
    translation must carry Anthropic tools in and tool calls out."""
    from proxy.translation import (
        anthropic_messages_to_openai,
        anthropic_tools_to_openai,
        openai_response_to_anthropic,
        openai_sse_to_anthropic_sse,
    )
    tools = anthropic_tools_to_openai([{
        "name": "search", "description": "Find",
        "input_schema": {"type": "object",
                         "properties": {"q": {"type": "string"}}}}])
    assert tools[0]["type"] == "function"
    assert tools[0]["function"]["name"] == "search"
    msgs = anthropic_messages_to_openai(
        [{"role": "user", "content": "hi"}], system="Be terse")
    assert msgs[0] == {"role": "system", "content": "Be terse"}

    out = openai_response_to_anthropic({
        "id": "chatcmpl-1", "model": "openai/gpt-oss-120b",
        "choices": [{"message": {"role": "assistant", "content": None,
                                 "tool_calls": [{
                                     "id": "call_1", "type": "function",
                                     "function": {
                                         "name": "search",
                                         "arguments": '{"q": "x"}'}}]},
                     "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    })
    assert out["stop_reason"] == "tool_use"
    assert any(b["type"] == "tool_use" and b["name"] == "search"
               for b in out["content"])

    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = openai_sse_to_anthropic_sse(
        {"choices": [{"delta": {"tool_calls": [{
            "index": 0, "id": "call_1", "type": "function",
            "function": {"name": "search", "arguments": '{"q": "x"}'}}]},
            "finish_reason": "tool_calls"}]}, state)
    kinds = [kind for kind, _payload in events]
    assert "content_block_start" in kinds
    deltas = [p for kind, p in events if kind == "message_delta"]
    assert deltas and deltas[-1]["delta"]["stop_reason"] == "tool_use"
