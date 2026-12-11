"""Regression tests for the four-item user list:

1. 400-repair ending in 429 must not penalise the ORIGINAL key.
2. Browser-origin guards: cross-origin / non-JSON / Sec-Fetch-Site
   mutations rejected before handlers; same-origin JSON unaffected.
3. Anthropic SSE order: content_block_stop(s) -> message_delta (with
   usage) -> message_stop.
4. FREE_MODEL_MAX_CONCURRENT caps free-tier streams only.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))


# ---------------------------------------------------------------------------
# 1) 400-repair double-penalty
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, status, content=b"{}"):
        self.status_code = status
        self.content = content
        self.headers = {"content-type": "application/json"}


class _FakePool:
    def __init__(self):
        self.marks = []  # (key_idx, status)

    async def mark_error(self, key_idx, status, count=None, retry_after=None):
        self.marks.append((key_idx, status))

    async def mark_success(self, key_idx, latency=None):
        pass

    async def acquire(self, key_idx):
        pass

    async def release(self, key_idx):
        pass

    def next_key(self):
        self._n = getattr(self, "_n", 0) + 1
        return ("k", 900 + self._n, True)

    def stats(self):
        return {"healthy": 1, "cooling": 0, "suspended": 0}


def test_repair_exhaustion_does_not_penalise_original_key(monkeypatch):
    """Original 400 -> repair attempts end 429 on OTHER keys.

    The original key (idx 0) must never be marked by the verdict path.
    """
    from proxy.proxy import ProxyCore

    core = ProxyCore.__new__(ProxyCore)
    core.pool = _FakePool()
    core.provider = "openrouter"
    core.client = object()
    marks = core.pool.marks

    core._repair_attempts = lambda body, error_body, *, stream: [(1, ("output_config",), b'{"x":1}')]

    calls = {"n": 0}

    class FakeClient:
        async def request(self, method, url, headers=None, content=None):
            calls["n"] += 1
            return _FakeResp(429, b'{"error":{"message":"slow down"}}')

    core.client = FakeClient()
    core._headers = lambda key, extra: {}

    resp0 = _FakeResp(400, b'{"error":{"message":"bad field output_config"}}')
    _out, status, resp = asyncio.run(
        core._nonstream_repair("POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 400, "rid", 0.0)
    )
    assert _out is None and status == 429
    # The repair key (901) was marked once for its own 429.
    assert (901, 429) in marks
    assert all(k != 0 for k, _s in marks), marks

    # Simulate the caller path: verdict must be skipped on exhaustion.
    # (Covered end-to-end in test_forward_repair_429_no_original_penalty.)


def test_forward_repair_429_no_original_penalty(monkeypatch):
    """End-to-end forward(): original key unmarked after repair 429s."""

    import proxy.proxy as proxy_mod

    marks: list[tuple[int, int]] = []

    class Pool:
        def __init__(self):
            self._n = 0

        def next_key(self):
            self._n += 1
            return (f"key-{self._n}", self._n - 1, True)  # first pick idx 0

        def stats(self):
            return {"healthy": 9, "cooling": 0, "suspended": 0}

        async def acquire(self, i):
            pass

        async def release(self, i):
            pass

        async def mark_error(self, i, status, count=None, retry_after=None):
            marks.append((i, status))

        async def mark_success(self, i, latency=None):
            pass

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content or b""
        if b"output_config" in body:
            return httpx.Response(400, json={"error": {"message": "Unsupported parameter(s): output_config"}})
        return httpx.Response(429, json={"error": {"message": "rate limited"}})

    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.AsyncClient

    def client_factory(*a, **kw):
        kw["transport"] = transport
        return real_client_cls(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    # Keep repair payloads containing output_config so the first send 400s,
    # then the repaired send (stripped) hits 429.
    core = proxy_mod.ProxyCore(Pool(), provider="openrouter")
    import asyncio as _a

    async def run():
        await core.start()
        try:
            payload = json.dumps({"model": "m", "output_config": {"effort": "high"},
                                  "messages": [{"role": "user", "content": "hi"}]}).encode()
            r = await core.forward("POST", "http://up/v1/chat/completions", payload, None, False, "rid1")
            return r
        finally:
            await core.stop()

    resp = _a.run(run())
    assert resp.status_code == 429
    # Original key idx 0 must NOT carry the repair-attempt 429 mark.
    assert (0, 429) not in marks, marks


# ---------------------------------------------------------------------------
# 2) Browser-origin guards
# ---------------------------------------------------------------------------
@pytest.fixture()
def dash_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    from _chat_helpers import signed_in_client
    return signed_in_client("pw-Long-Enough-1", step_up=True)


def test_cross_origin_mutation_blocked(dash_client):
    r = dash_client.post(
        "/api/keys/import",
        json={"keys": [], "password": "pw-Long-Enough-1"},
        headers={"Origin": "https://evil.example.com", "Host": "127.0.0.1:8080"},
    )
    assert r.status_code == 403


def test_sec_fetch_cross_site_blocked(dash_client):
    r = dash_client.post(
        "/api/keys/import",
        json={"keys": [], "password": "pw-Long-Enough-1"},
        headers={"Sec-Fetch-Site": "cross-site", "Origin": "http://127.0.0.1:8080"},
    )
    assert r.status_code == 403


def test_non_json_mutation_rejected_415(dash_client):
    r = dash_client.post(
        "/api/chat/sessions",
        content="agent=claude",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.status_code == 415


def test_same_origin_json_mutation_still_works(dash_client):
    r = dash_client.post(
        "/api/keys/import",
        json={"keys": ["sk-or-v1-aaaaaaaaaaaaaaaaaaaaaaaa"], "password": "pw-Long-Enough-1"},
        headers={"Origin": "http://127.0.0.1:8080"},
    )
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# 3) Anthropic SSE order + usage
# ---------------------------------------------------------------------------
def test_openai_sse_finish_order_and_usage():
    from proxy.translation import openai_sse_to_anthropic_sse

    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = openai_sse_to_anthropic_sse(
        {"choices": [{"delta": {"content": "hello"}, "finish_reason": None}]}, state=state)
    events += openai_sse_to_anthropic_sse(
        {"choices": [{"delta": {}, "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 11, "completion_tokens": 7}}, state=state)
    names = [n for n, _ in events]
    # thinking/tool stops (none here) precede message_delta; delta carries usage.
    delta = [d for n, d in events if n == "message_delta"][0]
    assert delta["usage"] == {"input_tokens": 11, "output_tokens": 7}
    assert names.index("message_delta") > names.index("content_block_delta")


def test_translate_stream_buffers_delta_until_after_text_stop():
    """routes tail: final content_block_stop precedes buffered message_delta."""
    import inspect

    from proxy import routes

    src = inspect.getsource(routes._stream_openai_to_anthropic)
    stop_at = src.index('yield _sse_event("content_block_stop"')
    delta_at = src.index('yield _sse_event("message_delta", pending_delta)')
    stop_after = src.index('yield _sse_event("message_stop"')
    assert stop_at < delta_at < stop_after
    # Mid-loop delta is buffered, not yielded.
    assert "pending_delta = evt_data" in src


# ---------------------------------------------------------------------------
# 4) Free-tier semaphore gating
# ---------------------------------------------------------------------------
def test_free_tier_detection():
    from proxy.proxy import _is_free_tier_model

    assert _is_free_tier_model(b'{"model":"x"}', "nvidia") is True
    assert _is_free_tier_model(b'{"model":"acme/m:free"}', "openrouter") is True
    assert _is_free_tier_model(b'{"model":"acme/m"}', "openrouter") is False
    assert _is_free_tier_model(None, "openrouter") is False
    assert _is_free_tier_model(b"not json", "openrouter") is False
