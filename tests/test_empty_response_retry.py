"""Empty-200 retry policy: mutate + back off, never penalise the key.

Regression for the live failure where the free upstream returned
HTTP 200 with zero content/reasoning/tool output for minutes: the old
policy resent the identical body on the next key (futile — same body,
same empty turn) and cooled a healthy key 45s per empty attempt.

Run: cd ~/atlas && .venv/bin/python -m pytest tests/test_empty_response_retry.py -q
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import proxy.proxy as px  # noqa: E402
from proxy.keypool import KeyPool, KeyState  # noqa: E402

EMPTY_STREAM = (
    b'data: {"id":"g1","provider":"Meta","choices":[{"index":0,"delta":'
    b'{"content":"","role":"assistant","reasoning":null},'
    b'"finish_reason":null}]}\n\n'
    b'data: {"id":"g1","provider":"Meta","choices":[{"index":0,"delta":'
    b'{"content":"","role":"assistant","reasoning":null},'
    b'"finish_reason":"stop"}],'
    b'"usage":{"prompt_tokens":10,"completion_tokens":0}}\n\n'
    b"data: [DONE]\n\n"
)
GOOD_STREAM = (
    b'data: {"id":"g2","choices":[{"index":0,"delta":{"content":"hi"},'
    b'"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)
EMPTY_BODY = b'{"choices":[{"message":{"content":""}}]}'
GOOD_BODY = b'{"choices":[{"message":{"content":"hi"}}]}'

REQUEST_BODY = json.dumps({
    "model": "m",
    "messages": [{"role": "user", "content": "hi"}],
    "reasoning": {"effort": "high"},
    "reasoning_effort": "high",
    "max_tokens": 64,
    "max_completion_tokens": 64,
}).encode()


def _core(monkeypatch, n_keys=6):
    core = px.ProxyCore.__new__(px.ProxyCore)
    pool = KeyPool([f"sk-test-{i}" for i in range(n_keys)],
                   mode="partial_sticky")
    core.pool = pool
    core.provider = "openrouter"
    core._free_sem = asyncio.Semaphore(5)
    idx = {"i": 0}

    def _next():
        i = idx["i"] % n_keys
        idx["i"] += 1
        return (f"sk-test-{i}", i, True)

    pool.next_key = _next  # type: ignore[method-assign]
    core.client = MagicMock()
    monkeypatch.setattr(px, "get_force_default_model", lambda: False)
    monkeypatch.setattr(px, "EMPTY_RETRY_BACKOFF_BASE_SECONDS", 0.0)
    return core


def _record_mark_error(core):
    errors = []
    orig = core.pool.mark_error

    async def _mark_error(idx, status, **kw):
        errors.append((idx, status))
        return await orig(idx, status, **kw)

    core.pool.mark_error = _mark_error  # type: ignore[method-assign]
    return errors


def _stream_resp(chunks):
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-type": "text/event-stream"}

    async def _gen():
        for c in chunks:
            yield c

    resp.aiter_raw = lambda: _gen()
    resp.aclose = AsyncMock()
    return resp


class TestEmptyRetryBody:
    def test_attempt0_unchanged(self):
        assert px._empty_retry_body(REQUEST_BODY, 0) == REQUEST_BODY

    def test_attempt1_strips_reasoning_only(self):
        out = json.loads(px._empty_retry_body(REQUEST_BODY, 1))
        assert "reasoning" not in out
        assert "reasoning_effort" not in out
        assert out["max_tokens"] == 64
        assert out["max_completion_tokens"] == 64
        assert "temperature" not in out
        # Original messages preserved in order, reinforcement appended.
        assert out["messages"] == [
            {"role": "user", "content": "hi"},
            {"role": "user", "content": px.EMPTY_RETRY_REINFORCEMENT},
        ]

    def test_reinforcement_not_duplicated_on_later_retries(self):
        once = px._empty_retry_body(REQUEST_BODY, 1)
        twice = json.loads(px._empty_retry_body(once, 2))
        thrice = json.loads(px._empty_retry_body(
            px._empty_retry_body(once, 2), 3))
        for out in (twice, thrice):
            notes = [m for m in out["messages"]
                     if px.EMPTY_RETRY_REINFORCEMENT
                     in str(m.get("content", ""))]
            assert len(notes) == 1
            assert out["messages"][0] == {"role": "user", "content": "hi"}
            assert out["messages"][-1]["content"] == \
                px.EMPTY_RETRY_REINFORCEMENT

    def test_reinforcement_skipped_without_messages_list(self):
        for payload in ({"model": "m"},
                        {"model": "m", "messages": "hi"},
                        {"model": "m", "messages": None}):
            out = json.loads(px._empty_retry_body(
                json.dumps(payload).encode(), 1))
            assert out.get("messages") == payload.get("messages")
            assert "reasoning" not in out

    def test_reinforcement_appended_to_empty_messages(self):
        body = json.dumps({"model": "m", "messages": []}).encode()
        out = json.loads(px._empty_retry_body(body, 1))
        assert out["messages"] == [
            {"role": "user", "content": px.EMPTY_RETRY_REINFORCEMENT}]

    def test_attempt2_strips_caps_and_pins_temperature(self):
        out = json.loads(px._empty_retry_body(REQUEST_BODY, 2))
        assert "reasoning" not in out
        assert "max_tokens" not in out
        assert "max_completion_tokens" not in out
        assert out["temperature"] == 0.7

    def test_attempt2_keeps_client_temperature(self):
        body = json.dumps({"model": "m", "temperature": 0.1,
                           "max_tokens": 5}).encode()
        out = json.loads(px._empty_retry_body(body, 3))
        assert out["temperature"] == 0.1
        assert "max_tokens" not in out

    def test_non_json_passthrough(self):
        assert px._empty_retry_body(b"not json", 2) == b"not json"
        assert px._empty_retry_body(b"[1,2]", 2) == b"[1,2]"
        assert px._empty_retry_body(None, 2) is None
        assert px._empty_retry_body(b"", 2) == b""


class TestEmptyRetryDelay:
    def test_backoff_schedule_and_cap(self, monkeypatch):
        monkeypatch.setattr(px, "EMPTY_RETRY_BACKOFF_BASE_SECONDS", 1.0)
        assert [px._empty_retry_delay(i) for i in range(6)] == \
            [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]

    def test_backoff_disabled_at_zero(self, monkeypatch):
        monkeypatch.setattr(px, "EMPTY_RETRY_BACKOFF_BASE_SECONDS", 0.0)
        assert px._empty_retry_delay(3) == 0.0


class TestEmptyStreamRetry:
    def test_empty_empty_good_mutates_bodies_no_key_penalty(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 5)
            core = _core(monkeypatch)
            errors = _record_mark_error(core)
            sent = []
            streams = [_stream_resp([EMPTY_STREAM]),
                       _stream_resp([EMPTY_STREAM]),
                       _stream_resp([GOOD_STREAM])]

            def _build(method, url, headers=None, content=None):
                sent.append(content)
                return MagicMock()

            async def _send(req, stream=True):
                return streams.pop(0)

            core.client.build_request = _build
            core.client.send = _send
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=REQUEST_BODY, stream=True, request_id="t-empty-mutate",
            )
            assert resp.status_code == 200
            body = b"".join([c async for c in resp.body_iterator])
            assert b'"hi"' in body
            # Bodies: original, reasoning stripped, caps stripped+temp.
            assert len(sent) == 3
            first, second, third = (json.loads(b) for b in sent)
            assert first["reasoning"] == {"effort": "high"}
            assert "reasoning" not in second
            assert "reasoning_effort" not in second
            assert second["max_tokens"] == 64
            assert "max_tokens" not in third
            assert "max_completion_tokens" not in third
            assert third["temperature"] == 0.7
            # Reinforcement: absent originally, exactly one copy on
            # each retry (never duplicated), originals preserved.
            assert first["messages"] == [{"role": "user", "content": "hi"}]
            for retry in (second, third):
                notes = [m for m in retry["messages"]
                         if px.EMPTY_RETRY_REINFORCEMENT
                         in str(m.get("content", ""))]
                assert len(notes) == 1
                assert retry["messages"][0] == \
                    {"role": "user", "content": "hi"}
                assert retry["messages"][-1] == {
                    "role": "user",
                    "content": px.EMPTY_RETRY_REINFORCEMENT,
                }
            # Healthy keys never penalised for empty turns.
            assert errors == []
            assert all(k.consecutive_errors == 0
                       and k.state == KeyState.HEALTHY
                       for k in core.pool._keys)
        asyncio.run(run())

    def test_empty_budget_spendable_beyond_max_retries(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "MAX_RETRIES", 1)
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 3)
            core = _core(monkeypatch)
            streams = [_stream_resp([EMPTY_STREAM]) for _ in range(3)]
            streams.append(_stream_resp([GOOD_STREAM]))
            core.client.build_request = lambda *a, **k: MagicMock()

            async def _send(req, stream=True):
                return streams.pop(0)

            core.client.send = _send
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=REQUEST_BODY, stream=True, request_id="t-empty-budget",
            )
            assert resp.status_code == 200
            body = b"".join([c async for c in resp.body_iterator])
            assert b'"hi"' in body
            assert streams == []
        asyncio.run(run())

    def test_empty_exhausted_502_no_key_penalty(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 2)
            core = _core(monkeypatch)
            errors = _record_mark_error(core)
            streams = [_stream_resp([EMPTY_STREAM]) for _ in range(3)]
            core.client.build_request = lambda *a, **k: MagicMock()

            async def _send(req, stream=True):
                return streams.pop(0)

            core.client.send = _send
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=REQUEST_BODY, stream=True, request_id="t-empty-502",
            )
            assert resp.status_code == 502
            assert streams == []
            assert errors == []
        asyncio.run(run())


class TestEmptyNonstreamRetry:
    def test_empty_then_good_mutated_body_no_key_penalty(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 5)
            core = _core(monkeypatch)
            errors = _record_mark_error(core)
            sent = []
            replies = [EMPTY_BODY, GOOD_BODY]

            async def _request(method, url, headers=None, content=None):
                sent.append(content)
                r = MagicMock()
                r.status_code = 200
                r.content = replies.pop(0)
                r.headers = {"content-type": "application/json"}
                return r

            core.client.request = _request
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=REQUEST_BODY, stream=False, request_id="t-empty-ns",
            )
            assert resp.status_code == 200
            assert b'"hi"' in resp.body
            assert len(sent) == 2
            first, second = (json.loads(b) for b in sent)
            assert first["reasoning"] == {"effort": "high"}
            assert "reasoning" not in second
            assert "reasoning_effort" not in second
            assert first["messages"] == [{"role": "user", "content": "hi"}]
            assert second["messages"] == [
                {"role": "user", "content": "hi"},
                {"role": "user",
                 "content": px.EMPTY_RETRY_REINFORCEMENT},
            ]
            assert errors == []
            assert all(k.consecutive_errors == 0
                       and k.state == KeyState.HEALTHY
                       for k in core.pool._keys)
        asyncio.run(run())

    def test_empty_exhausted_502_no_key_penalty(self, monkeypatch):
        async def run():
            monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 2)
            core = _core(monkeypatch)
            errors = _record_mark_error(core)
            calls = {"n": 0}

            async def _request(method, url, headers=None, content=None):
                calls["n"] += 1
                r = MagicMock()
                r.status_code = 200
                r.content = EMPTY_BODY
                r.headers = {"content-type": "application/json"}
                return r

            core.client.request = _request
            resp = await core.forward(
                "POST", "https://upstream.test/v1/chat/completions",
                body=REQUEST_BODY, stream=False, request_id="t-empty-ns-502",
            )
            assert resp.status_code == 502
            assert calls["n"] == 3
            assert errors == []
        asyncio.run(run())


class TestTerminalSummary:
    def test_summary_extracts_metadata_only(self):
        summary = px._empty_stream_terminal_summary([EMPTY_STREAM])
        assert "finish_reason=stop" in summary
        assert "provider=Meta" in summary
        assert "completion_tokens" in summary
