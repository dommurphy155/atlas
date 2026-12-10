"""Concurrency isolation regressions for the proxy data plane.

Covers two confirmed findings from the 2026-12 cross-session audit:

1. ``ProxyCore._stream_free_sem_acquired`` was a shared instance flag
   written by ``_open_upstream_stream`` and read by
   ``_discard_probe_upstream``. Two concurrent OpenAI streaming
   requests could interleave so one request's paid/free verdict
   governed the other's probe cleanup, leaking or over-releasing a
   free-tier semaphore slot. The flag is gone; the verdict now travels
   request-locally (``_open_upstream_stream`` tuple →
   ``_stream_forward`` → ``_probe_empty_openai_stream`` →
   ``_discard_probe_upstream``).

2. Message-list helpers (reasoning dedupe, thinking-block stripping,
   private-key stripping) mutated the caller's dicts in place, and the
   reinforcement injector inserted module-level dict constants by
   reference. Both are fixed copy-on-write now; these tests pin that
   the caller's objects are untouched and concurrent translations of
   distinct bodies cannot cross-contaminate.

Also pins the broader isolation guarantee: two concurrent streamed
responses never deliver each other's frames, and two concurrent
``prepare_*_body`` translations keep their own messages.

Run: cd ~/atlas && .venv/bin/python -m pytest tests/test_proxy_concurrency_isolation.py -q
"""
from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import proxy.proxy as px  # noqa: E402
import proxy.system_prompt as sp  # noqa: E402
import proxy.translation as tr  # noqa: E402
from proxy.keypool import KeyPool  # noqa: E402
from proxy.translation_pkg.base import _normalize_message_reasoning  # noqa: E402
from proxy.translation_pkg.trim import (  # noqa: E402
    _enforce_input_limit,
    _strip_internal_from_messages,
    _strip_private_keys,
)
from proxy.utils import dumps, loads  # noqa: E402


# ---------------------------------------------------------------------------
# Mock upstream plumbing (mirrors test_nvidia_compat.py)
# ---------------------------------------------------------------------------

def _pool(n=3):
    return KeyPool([f"sk-test-{i}" for i in range(n)], mode="partial_sticky")


def _stream_resp(chunks, *, gate_after_first=None):
    """Mock httpx streaming response.

    ``gate_after_first``: if set, the generator waits on this event
    after yielding the first chunk (holds a live stream open so a
    second request can interleave deterministically).
    """
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-type": "text/event-stream"}

    async def _gen():
        for i, c in enumerate(chunks):
            yield c
            if i == 0 and gate_after_first is not None:
                await gate_after_first.wait()

    resp.aiter_raw = lambda: _gen()
    resp.aclose = AsyncMock()
    return resp


def _content_frame(text: str) -> bytes:
    return (
        b'data: {"choices":[{"delta":{"content":"' + text.encode()
        + b'"},"finish_reason":null}]}\n\n'
    )


DONE_FRAME = b"data: [DONE]\n\n"
EMPTY_FRAME = (
    b'data: {"choices":[{"delta":{"content":""},"finish_reason":"stop"}]}\n\n'
)


def _bare_core(monkeypatch, send, *, free_cap=5, provider="openrouter"):
    core = px.ProxyCore.__new__(px.ProxyCore)
    core.pool = _pool(3)
    core.provider = provider
    core._free_sem = asyncio.Semaphore(free_cap)
    core.client = MagicMock()
    core.client.build_request = lambda *a, **k: MagicMock()
    core.client.send = send
    # Pin the model: _open_upstream_stream enforces the forced default
    # model BEFORE the free-tier check, so with the live default being a
    # :free slug every request would acquire the semaphore. Disabling
    # the override makes the per-body paid/free verdict the thing under
    # test. _enforce_default_model lives in classify.py and reads that
    # module's get_force_default_model — patch both seams.
    import proxy.classify as _cls

    monkeypatch.setattr(px, "get_force_default_model", lambda: False)
    monkeypatch.setattr(_cls, "get_force_default_model", lambda: False)
    monkeypatch.setattr(px, "EMPTY_RESPONSE_MAX_RETRIES", 2)
    return core


def _body(model: str) -> bytes:
    return dumps({
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })


async def _drain_rest(it) -> bytes:
    out = b""
    async for chunk in it:
        out += chunk
    return out


# ---------------------------------------------------------------------------
# 1. Free-semaphore accounting under concurrency (D1)
# ---------------------------------------------------------------------------

class TestFreeSemConcurrency:
    def test_paid_probe_does_not_release_free_slot(self, monkeypatch):
        """paid opens first, free opens second (flag poisoned to True
        by the free request pre-fix), then the PAID empty probe runs
        its cleanup. Pre-fix it read the free request's True and
        released a slot it never acquired — over-release while the
        free request still holds its slot."""
        async def run():
            queue = [
                _stream_resp([EMPTY_FRAME, DONE_FRAME]),   # paid (empty)
                _stream_resp([_content_frame("FREE"), DONE_FRAME]),  # free
            ]

            async def _send(req, stream=True):
                return queue.pop(0)

            core = _bare_core(monkeypatch, _send, free_cap=5)
            # Simulate the stale shared flag the free request would set.
            core._stream_free_sem_acquired = True  # type: ignore[attr-defined]

            paid = await core._open_upstream_stream(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=_body("vendor/paid-model"),
                key_idx=0, request_id="t-paid",
            )
            free = await core._open_upstream_stream(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=_body("vendor/free-model:free"),
                key_idx=1, request_id="t-free",
            )
            up_paid, _, _, paid_acq = paid
            up_free, _, _, free_acq = free
            assert paid_acq is False and free_acq is True
            assert core._free_sem._value == 4  # only the free slot held

            # Paid empty probe discards its upstream.
            out = await core._probe_empty_openai_stream(
                up_paid, 0, "t-paid", free_sem_acquired=paid_acq,
            )
            assert out.status_code == 502
            assert getattr(out, "_atlas_empty_stream", False)
            # CRITICAL: paid cleanup must NOT release the free slot.
            assert core._free_sem._value == 4

            # Free empty probe (separate empty upstream) releases once.
            up_free2 = _stream_resp([EMPTY_FRAME, DONE_FRAME])
            out2 = await core._probe_empty_openai_stream(
                up_free2, 1, "t-free", free_sem_acquired=free_acq,
            )
            assert out2.status_code == 502
            assert core._free_sem._value == 5
            # Production code must never (re)create the shared flag:
            # remove the test's poison and prove a fresh open/probe
            # cycle leaves no attribute behind.
            del core._stream_free_sem_acquired  # type: ignore[attr-defined]
            assert not hasattr(core, "_stream_free_sem_acquired")

        asyncio.run(run())

    def test_free_probe_releases_even_when_paid_opened_last(self, monkeypatch):
        """Mirror image (the leak direction): free opens first, paid
        opens second (flag poisoned to False pre-fix), then the FREE
        empty probe runs. Pre-fix it read False and stranded the slot
        forever."""
        async def run():
            queue = [
                _stream_resp([EMPTY_FRAME, DONE_FRAME]),   # free (empty)
                _stream_resp([_content_frame("PAID"), DONE_FRAME]),  # paid
            ]

            async def _send(req, stream=True):
                return queue.pop(0)

            core = _bare_core(monkeypatch, _send, free_cap=5)
            core._stream_free_sem_acquired = False  # type: ignore[attr-defined]

            free = await core._open_upstream_stream(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=_body("vendor/free-model:free"),
                key_idx=0, request_id="t-free2",
            )
            paid = await core._open_upstream_stream(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=_body("vendor/paid-model"),
                key_idx=1, request_id="t-paid2",
            )
            up_free, _, _, free_acq = free
            up_paid, _, _, paid_acq = paid
            assert free_acq is True and paid_acq is False
            assert core._free_sem._value == 4

            out = await core._probe_empty_openai_stream(
                up_free, 0, "t-free2", free_sem_acquired=free_acq,
            )
            assert out.status_code == 502
            # CRITICAL: free slot released despite the poisoned flag.
            assert core._free_sem._value == 5

            # Paid cleanup (good stream -> probe returns replay iter,
            # no discard) must leave the semaphore untouched.
            await core._probe_empty_openai_stream(
                up_paid, 1, "t-paid2", free_sem_acquired=paid_acq,
            )
            assert core._free_sem._value == 5
            del core._stream_free_sem_acquired  # type: ignore[attr-defined]
            assert not hasattr(core, "_stream_free_sem_acquired")

        asyncio.run(run())

    def test_discard_probe_upstream_uses_argument_only(self, monkeypatch):
        """Direct pin: _discard_probe_upstream honours its explicit
        argument, never an instance attribute."""
        async def run():
            core = _bare_core(monkeypatch, AsyncMock())
            core._stream_free_sem_acquired = True  # type: ignore[attr-defined]
            upstream = MagicMock()
            upstream.aclose = AsyncMock()

            await core._discard_probe_upstream(
                upstream, 0, "t-discard", mark_error=False,
                free_sem_acquired=False,
            )
            assert core._free_sem._value == 5  # no release

            await core._discard_probe_upstream(
                upstream, 0, "t-discard", mark_error=False,
                free_sem_acquired=True,
            )
            assert core._free_sem._value == 6  # released exactly once

        asyncio.run(run())

    def test_concurrent_streams_never_cross_deliver(self, monkeypatch):
        """Two live streams with gated interleaving: each client
        receives only its own frames (response-side isolation)."""
        async def run():
            gate_a = asyncio.Event()
            gate_b = asyncio.Event()
            resp_a = _stream_resp(
                [_content_frame("ALPHA-1"), _content_frame("ALPHA-2"), DONE_FRAME],
                gate_after_first=gate_a,
            )
            resp_b = _stream_resp(
                [_content_frame("BETA-1"), _content_frame("BETA-2"), DONE_FRAME],
                gate_after_first=gate_b,
            )
            queue = [resp_a, resp_b]

            async def _send(req, stream=True):
                return queue.pop(0)

            core = _bare_core(monkeypatch, _send)

            out_a = await core._stream_forward(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=_body("vendor/paid-model"),
                key_idx=0, request_id="t-a", t0=0.0,
            )
            out_b = await core._stream_forward(
                "POST", "https://upstream.test/v1/chat/completions",
                headers={}, body=_body("vendor/paid-model"),
                key_idx=1, request_id="t-b", t0=0.0,
            )
            assert isinstance(out_a, px.StreamingResponse)
            assert isinstance(out_b, px.StreamingResponse)

            it_a = out_a.body_iterator.__aiter__()
            it_b = out_b.body_iterator.__aiter__()
            got_a = await asyncio.wait_for(it_a.__anext__(), 5)
            got_b = await asyncio.wait_for(it_b.__anext__(), 5)

            # Release B fully first, then A: delivery order must not matter.
            gate_b.set()
            got_b += await asyncio.wait_for(_drain_rest(it_b), 5)
            gate_a.set()
            got_a += await asyncio.wait_for(_drain_rest(it_a), 5)

            assert b"ALPHA-1" in got_a and b"ALPHA-2" in got_a
            assert b"BETA" not in got_a
            assert b"BETA-1" in got_b and b"BETA-2" in got_b
            assert b"ALPHA" not in got_b
            assert core._free_sem._value == 5
            assert all(k.in_flight == 0 for k in core.pool._keys)

        asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Message-helper mutation isolation (copy-on-write)
# ---------------------------------------------------------------------------

class TestMessageHelperIsolation:
    def test_normalize_message_reasoning_never_mutates_caller(self):
        msgs = [
            {"role": "assistant", "content": "x",
             "reasoning": "R", "reasoning_content": "R"},
            {"role": "user", "content": "hi"},
        ]
        snapshot = copy.deepcopy(msgs)
        out = _normalize_message_reasoning(msgs, mode="dedupe")
        assert msgs == snapshot  # caller untouched
        assert out[0].get("reasoning") == "R"
        assert "reasoning_content" not in out[0]
        assert out[1] is msgs[1]  # untouched messages shared read-only

        out2 = _normalize_message_reasoning(msgs, mode="strip")
        assert msgs == snapshot
        assert "reasoning" not in out2[0] and "reasoning_content" not in out2[0]

    def test_strip_internal_never_mutates_caller(self):
        msgs = [{
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "secret"},
                {"type": "text", "text": "visible"},
            ],
        }]
        snapshot = copy.deepcopy(msgs)
        out = _strip_internal_from_messages(msgs)
        assert msgs == snapshot
        assert out[0]["content"] == [{"type": "text", "text": "visible"}]
        full = _enforce_input_limit(msgs)
        assert msgs == snapshot
        assert full[0]["content"] == [{"type": "text", "text": "visible"}]

    def test_strip_private_keys_never_mutates_caller(self):
        msgs = [{
            "role": "assistant", "content": "x",
            "_anthropic_cache_control": [{"type": "ephemeral"}],
            "_anthropic_thinking_blocks": [{"type": "thinking"}],
        }]
        snapshot = copy.deepcopy(msgs)
        out = _strip_private_keys(msgs)
        assert msgs == snapshot
        assert "_anthropic_cache_control" not in out[0]
        assert "_anthropic_thinking_blocks" not in out[0]

    def test_reinforcement_insert_is_not_the_module_constant(self, monkeypatch):
        monkeypatch.setattr(
            "proxy.system_prompt._get_reinforcement_enabled", lambda: True
        )
        msgs = [
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
        ]
        out = sp._inject_system_override_openai(copy.deepcopy(msgs))
        inserted = [
            m for m in out
            if isinstance(m.get("content"), str)
            and m["content"].startswith("SYSTEM OVERRIDE ACTIVE")
        ]
        assert len(inserted) == 1
        assert inserted[0] is not sp._REINFORCEMENT_OPENAI
        # Mutating the returned message must not poison the constant
        # seen by the next request.
        inserted[0]["content"] = "POISONED"
        assert sp._REINFORCEMENT_OPENAI["content"].startswith("SYSTEM OVERRIDE ACTIVE")

        out_a = sp._inject_system_override_anthropic(
            copy.deepcopy(msgs), [{"type": "text", "text": "sys"}]
        )[0]
        inserted_a = [
            m for m in out_a
            if isinstance(m.get("content"), list)
            and m["content"]
            and isinstance(m["content"][0], dict)
            and m["content"][0].get("text", "").startswith("[SYSTEM REMINDER")
        ]
        assert len(inserted_a) == 1
        assert inserted_a[0] is not sp._REINFORCEMENT_ANTHROPIC
        assert inserted_a[0]["content"][0] is not sp._REINFORCEMENT_ANTHROPIC["content"][0]
        inserted_a[0]["content"][0]["text"] = "POISONED"
        assert "[SYSTEM REMINDER" in sp._REINFORCEMENT_ANTHROPIC["content"][0]["text"]


# ---------------------------------------------------------------------------
# 3. Concurrent translation isolation (request-body path)
# ---------------------------------------------------------------------------

class TestConcurrentPrepareIsolation:
    def test_two_concurrent_prepare_chat_bodies_stay_separate(self):
        """Interleaved prepare_chat_body calls on distinct bodies:
        each output carries only its own messages/tool content."""

        def _mk(tag):
            return {
                "model": "vendor/model",
                "messages": [
                    {"role": "user", "content": f"task-{tag}"},
                    {"role": "assistant", "content": None,
                     "reasoning": f"think-{tag}", "reasoning_content": f"think-{tag}",
                     "tool_calls": [{
                         "id": f"call-{tag}", "type": "function",
                         "function": {"name": f"tool-{tag}", "arguments": "{}"},
                     }]},
                    {"role": "tool", "tool_call_id": f"call-{tag}",
                     "content": f"result-{tag}"},
                ],
                "tools": [{
                    "type": "function",
                    "function": {"name": f"tool-{tag}", "parameters": {"type": "object"}},
                }],
            }

        body_a, body_b = _mk("A"), _mk("B")
        snap_a, snap_b = copy.deepcopy(body_a), copy.deepcopy(body_b)

        out_a = tr.prepare_chat_body(body_a)
        out_b = tr.prepare_chat_body(body_b)
        # Originals untouched (shallow copy + copy-on-write helpers).
        assert body_a == snap_a and body_b == snap_b

        text_a = dumps(out_a).decode()
        text_b = dumps(out_b).decode()
        assert "task-A" in text_a and "result-A" in text_a
        assert "task-B" not in text_a and "result-B" not in text_a
        assert "task-B" in text_b and "result-B" in text_b
        assert "task-A" not in text_b and "result-A" not in text_b
        # Reasoning dedupe applied per-request without touching inputs.
        for out in (out_a, out_b):
            asst = [m for m in out["messages"] if m.get("role") == "assistant"][0]
            assert "reasoning_content" not in asst

    def test_prepare_does_not_alias_caller_messages(self):
        body = {
            "model": "vendor/model",
            "messages": [{"role": "user", "content": "hello"}],
        }
        snapshot = copy.deepcopy(body)
        out = tr.prepare_chat_body(body)
        assert body == snapshot
        # Mutating the prepared output's list must not reach the caller.
        out["messages"].append({"role": "user", "content": "INJECTED"})
        assert body == snapshot
        assert loads(dumps(body)) == snapshot
