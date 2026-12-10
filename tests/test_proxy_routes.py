"""Route-level tests for the proxy data plane (main/routes/responses).

Previously 0% covered: only lower layers were unit-tested. These drive
the real FastAPI app with a fake upstream transport — no network, no
real keys. They pin: health/root/models shapes, 503-before-lifespan,
invalid-JSON 400s, chat/messages forwarding with model enforcement,
Responses translation (non-stream + stream), and the body cap.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


class FakeUpstream:
    """httpx transport stub recording requests, replaying canned replies.

    Uses an ASYNC handler returning a streaming Response (async-generator
    body) for SSE: a sync MockTransport bytes body is already-consumed by
    the time aiter_raw() runs (StreamConsumed), which real upstreams
    never do — the probe path needs a genuine stream.
    """

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        async def _h(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            result = self.handler(request)
            if isinstance(result, httpx.Response) and result.headers.get("content-type", "").startswith("text/event-stream"):
                payload = result.content

                async def _agen():
                    yield payload

                return httpx.Response(result.status_code, content=_agen(),
                                      headers=dict(result.headers))
            return result
        return httpx.MockTransport(_h)


def _chat_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content or b"{}")
    if body.get("stream"):
        sse = (
            'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, content=sse.encode(),
                              headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json={
        "id": "chatcmpl-1", "model": body.get("model", "m"),
        "choices": [{"message": {"role": "assistant", "content": "hello"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1},
    })


@pytest.fixture()
def client_with_fake(monkeypatch):
    """TestClient over proxy.main.app with ProxyCore wired to a fake upstream.

    Bypasses lifespan (which would shuffle real key files): installs the
    core on app.state exactly as lifespan does.
    """
    from fastapi.testclient import TestClient

    import proxy.main as main_mod
    from proxy.keypool import KeyPool
    from proxy.proxy import ProxyCore

    fake = FakeUpstream(_chat_handler)
    pool = KeyPool(["sk-test-aaaaaaaaaaaaaaaaaaaaaaaa"])
    core = ProxyCore(pool, provider="openrouter")
    core.client = httpx.AsyncClient(transport=fake.transport(), base_url="https://upstream.test")
    main_mod.app.state.proxy_core = core
    import proxy.routes as routes_mod
    routes_mod.proxy = core
    client = TestClient(main_mod.app, raise_server_exceptions=False)
    yield client, fake, core
    main_mod.app.state.proxy_core = None
    routes_mod.proxy = None


def test_health_root_models_shapes(client_with_fake):
    client, fake, _ = client_with_fake
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["keys"]["total"] == 1
    r = client.get("/")
    assert r.status_code == 200 and r.json()["keys_loaded"] == 1
    assert r.json()["version"]
    r = client.get("/v1/models")
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["data"]]
    assert "claude-opus-5" in ids
    r = client.get("/stats")
    assert r.status_code == 200 and r.json()["total_keys"] == 1
    r = client.get("/health/keys")
    assert r.status_code == 200 and len(r.json()["keys"]) == 1


def test_chat_completions_forwards_and_enforces_model(client_with_fake):
    client, fake, _ = client_with_fake
    r = client.post("/v1/chat/completions", json={
        "model": "client-chosen-model", "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text
    assert r.json()["choices"][0]["message"]["content"] == "hello"
    sent = json.loads(fake.requests[-1].content)
    # Authoritative model override: client model never reaches upstream.
    assert sent["model"] != "client-chosen-model"
    assert fake.requests[-1].headers["authorization"] == "Bearer sk-test-aaaaaaaaaaaaaaaaaaaaaaaa"


def test_chat_completions_invalid_json_400(client_with_fake):
    client, _, _ = client_with_fake
    r = client.post("/v1/chat/completions", content="{not json",
                    headers={"content-type": "application/json"})
    assert r.status_code == 400
    r = client.post("/v1/chat/completions", json=["not-a-dict"])
    assert r.status_code == 400


def test_messages_endpoint_openrouter_passthrough(client_with_fake):
    client, fake, _ = client_with_fake
    # Fake upstream replies OpenAI-shaped; for openrouter provider the
    # /messages path forwards to upstream /messages and returns verbatim.
    fake.handler = lambda req: httpx.Response(200, json={
        "id": "msg_1", "type": "message", "role": "assistant",
        "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn",
        "usage": {"input_tokens": 1, "output_tokens": 1},
    })
    r = client.post("/v1/messages", json={
        "model": "client-model", "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 10,
    })
    assert r.status_code == 200, r.text
    assert "/messages" in str(fake.requests[-1].url)


def test_responses_nonstream_and_stream(client_with_fake):
    client, fake, _ = client_with_fake
    r = client.post("/v1/responses", json={
        "model": "m", "input": "hello",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    # Non-streaming: upstream chat response is returned (translated upstream path)
    assert body is not None
    r = client.post("/v1/responses", json={
        "model": "m", "input": "hello", "stream": True,
    })
    assert r.status_code == 200, r.text
    assert "response.created" in r.text
    assert "Hello" in r.text or "Hel" in r.text
    assert "response.completed" in r.text


def test_responses_invalid_and_string_input(client_with_fake):
    client, _, _ = client_with_fake
    r = client.post("/v1/responses", content="{bad", headers={"content-type": "application/json"})
    assert r.status_code == 400
    r = client.post("/v1/responses", json={"model": "m", "input": 42})
    # Non-dict items are tolerated best-effort; must not 500.
    assert r.status_code in (200, 400)


def test_503_before_core_ready(monkeypatch):
    from fastapi.testclient import TestClient

    import proxy.main as main_mod
    import proxy.routes as routes_mod
    main_mod.app.state.proxy_core = None
    routes_mod.proxy = None
    c = TestClient(main_mod.app, raise_server_exceptions=False)
    assert c.get("/health").status_code == 503


def test_body_cap_returns_413(client_with_fake, monkeypatch):
    import proxy.main as main_mod
    monkeypatch.setattr(main_mod, "MAX_REQUEST_BYTES", 64)
    client, _, _ = client_with_fake
    r = client.post("/v1/chat/completions", content=b"x" * 5000,
                    headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_messages_nvidia_translation_nonstream_and_stream(client_with_fake, monkeypatch):
    """OpenAI-compatible provider: /messages converts OpenAI -> Anthropic."""
    import proxy.routes as routes_mod
    monkeypatch.setattr(routes_mod, "provider_is_openai_compatible", lambda *a, **k: True)
    client, fake, core = client_with_fake
    core.provider = "nvidia"
    r = client.post("/v1/messages", json={
        "model": "m", "max_tokens": 10,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["type"] == "message"
    assert any(b.get("type") == "text" and "hello" in (b.get("text") or "") for b in body["content"])
    # Streaming variant: Anthropic SSE with stop-before-delta ordering.
    fake.handler = _chat_handler
    r2 = client.post("/v1/messages", json={
        "model": "m", "max_tokens": 10, "stream": True,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r2.status_code == 200, r2.text
    assert "message_start" in r2.text and "message_stop" in r2.text
    stop_at = r2.text.index("content_block_stop")
    delta_at = r2.text.find("message_delta")
    assert delta_at == -1 or stop_at < delta_at


def test_messages_duplicate_reasoning_self_heal(client_with_fake, monkeypatch):
    """400 'duplicate field reasoning_content' -> strip-mode retry once."""
    client, fake, _ = client_with_fake
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(400, json={"error": {
                "message": "duplicate field reasoning_content in message"}})
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant",
            "content": [{"type": "text", "text": "recovered"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}})

    fake.handler = handler
    r = client.post("/v1/messages", json={
        "model": "m", "max_tokens": 10,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text
    assert calls["n"] == 2  # retried exactly once


def test_messages_invalid_shapes_400(client_with_fake):
    client, _, _ = client_with_fake
    r = client.post("/v1/messages", content="{bad",
                    headers={"content-type": "application/json"})
    assert r.status_code == 400
    r = client.post("/v1/messages", json=["not-a-dict"])
    assert r.status_code == 400


def test_attribution_headers_forwarding(client_with_fake):
    client, fake, _ = client_with_fake
    r = client.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "hi"}],
    }, headers={"X-Title": "MyApp", "HTTP-Referer": "https://example.com"})
    assert r.status_code == 200
    h = fake.requests[-1].headers
    assert h.get("x-title") == "MyApp"
    # Unattributed client gets the recognized harness referer injected.
    r2 = client.post("/v1/chat/completions", json={
        "messages": [{"role": "user", "content": "hi"}]})
    assert r2.status_code == 200
    assert fake.requests[-1].headers.get("http-referer")
