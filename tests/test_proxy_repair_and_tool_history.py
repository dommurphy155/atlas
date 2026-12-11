"""Regression tests — repair return contract + tool-call history validation.

Fix 1: _nonstream_repair must ALWAYS return (Response|None, status, resp).
  Previously the repair-succeeds path returned a bare Response, crashing the
  caller at `_repaired, status, resp = await ...` with
  "TypeError: cannot unpack non-iterable Response object".

Fix 2: _trim_messages must never split a tool-call/tool-result pair, and
  _drop_orphaned_tool_results must remove results with no matching call
  (upstream: "No function call found for function call output with call_id").
"""
from __future__ import annotations

import asyncio

from proxy.translation_pkg.messages import (
    anthropic_messages_to_openai,
    openai_messages_to_anthropic,
)
from proxy.translation_pkg.trim import (
    _drop_orphaned_tool_results,
    _enforce_input_limit,
    _message_tool_call_ids,
    _message_tool_result_ids,
    _tool_pair_linked,
    _trim_messages,
)


# ---------------------------------------------------------------------------
# Fix 1 — _nonstream_repair return contract (every path)
# ---------------------------------------------------------------------------
class _FakeResp:
    def __init__(self, status, content=b"{}"):
        self.status_code = status
        self.content = content
        self.headers = {"content-type": "application/json"}


class _FakePool:
    def __init__(self):
        self.marks = []
        self._n = 0

    async def mark_error(self, key_idx, status, count=None, retry_after=None):
        self.marks.append((key_idx, status))

    async def mark_success(self, key_idx, latency=None):
        pass

    async def acquire(self, key_idx):
        pass

    async def release(self, key_idx):
        pass

    def next_key(self):
        self._n += 1
        return ("k", 900 + self._n, True)

    def stats(self):
        return {"healthy": 1, "cooling": 0, "suspended": 0}


def _bare_core(resp_seq, steps):
    from proxy.proxy import ProxyCore

    core = ProxyCore.__new__(ProxyCore)
    core.pool = _FakePool()
    core.provider = "openrouter"
    core._repair_attempts = lambda body, error_body, *, stream: steps

    class FakeClient:
        def __init__(self):
            self._seq = list(resp_seq)

        async def request(self, method, url, headers=None, content=None):
            return self._seq.pop(0)

    core.client = FakeClient()
    core._headers = lambda key, extra: {}
    return core


def test_repair_success_returns_3tuple_with_response():
    async def _run():
        """Repair step succeeds (<400): returns (Response, status_r, resp_r)."""
        from fastapi.responses import Response as _Resp

        core = _bare_core(
            [_FakeResp(200, b'{"ok":true}')],
            [(1, ("output_config",), b'{"model":"m"}')],
        )
        resp0 = _FakeResp(400, b'{"error":{"message":"bad field"}}')
        out = await core._nonstream_repair(
            "POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 400, "rid", 0.0
        )
        # The contract: always a 3-tuple, never a bare Response.
        assert isinstance(out, tuple) and len(out) == 3, type(out)
        repaired, status, resp = out
        assert isinstance(repaired, _Resp)
        assert repaired.status_code == 200
        assert repaired.body == b'{"ok":true}'
        assert status == 200
        assert resp.status_code == 200


    asyncio.run(_run())
def test_repair_success_caller_unpack_does_not_crash():
    async def _run():
        """Regression for the exact reported crash at the caller unpack."""
        core = _bare_core(
            [_FakeResp(200, b'{"ok":true}')],
            [(1, ("output_config",), b'{"model":"m"}')],
        )
        resp0 = _FakeResp(400, b'{"error":{"message":"bad field"}}')
        _repaired, status, resp = await core._nonstream_repair(
            "POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 400, "rid", 0.0
        )
        assert _repaired is not None
        assert _repaired.status_code == 200


    asyncio.run(_run())
def test_repair_exhaustion_returns_none_last_status():
    async def _run():
        """All repair steps fail: (None, last_status, last_resp)."""
        core = _bare_core(
            [_FakeResp(429, b'{"error":{"message":"slow down"}}')],
            [(1, ("output_config",), b'{"model":"m"}')],
        )
        resp0 = _FakeResp(400, b'{"error":{"message":"bad field"}}')
        out = await core._nonstream_repair(
            "POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 400, "rid", 0.0
        )
        assert isinstance(out, tuple) and len(out) == 3
        repaired, status, resp = out
        assert repaired is None
        assert status == 429
        assert resp.status_code == 429


    asyncio.run(_run())
def test_repair_second_step_success_returns_3tuple():
    async def _run():
        """First repair fails (400), second succeeds: still (Response, 200, resp)."""
        core = _bare_core(
            [_FakeResp(400, b'{"error":{"message":"still bad"}}'),
             _FakeResp(200, b'{"ok":2}')],
            [(1, ("output_config",), b'{"a":1}'), (2, ("output_config", "reasoning"), b'{"a":2}')],
        )
        resp0 = _FakeResp(400, b'{"error":{"message":"bad"}}')
        out = await core._nonstream_repair(
            "POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 400, "rid", 0.0
        )
        repaired, status, resp = out
        assert repaired is not None and repaired.status_code == 200
        assert status == 200


    asyncio.run(_run())
def test_non400_passthrough_returns_3tuple_unchanged():
    async def _run():
        """status != 400: no repair attempted, returns (None, status, resp)."""
        core = _bare_core([], [(1, ("x",), b"{}")])
        resp0 = _FakeResp(500, b'{"error":{}}')
        out = await core._nonstream_repair(
            "POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 500, "rid", 0.0
        )
        repaired, status, resp = out
        assert repaired is None and status == 500 and resp is resp0


    asyncio.run(_run())
def test_no_repair_steps_returns_3tuple_unchanged():
    async def _run():
        """400 but no repair steps available: (None, 400, original resp)."""
        core = _bare_core([], [])
        resp0 = _FakeResp(400, b'{"error":{"message":"bad"}}')
        out = await core._nonstream_repair(
            "POST", "http://x/v1/chat", b'{"model":"m"}', None, resp0, 400, "rid", 0.0
        )
        repaired, status, resp = out
        assert repaired is None and status == 400 and resp is resp0


    asyncio.run(_run())
# ---------------------------------------------------------------------------
# Fix 2 — tool-call ID extraction / linkage helpers
# ---------------------------------------------------------------------------
def test_tool_call_ids_openai_shape():
    msg = {"role": "assistant", "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
        {"id": "call_2", "type": "function", "function": {"name": "g", "arguments": "{}"}},
    ]}
    assert _message_tool_call_ids(msg) == {"call_1", "call_2"}
    assert _message_tool_result_ids(msg) == set()


def test_tool_call_ids_anthropic_shape():
    msg = {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_1", "name": "f", "input": {}},
        {"type": "text", "text": "hi"},
    ]}
    assert _message_tool_call_ids(msg) == {"toolu_1"}


def test_tool_result_ids_openai_and_anthropic():
    assert _message_tool_result_ids({"role": "tool", "tool_call_id": "call_9", "content": "x"}) == {"call_9"}
    m = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_9", "content": "x"}]}
    assert _message_tool_result_ids(m) == {"toolu_9"}
    assert _message_tool_result_ids({"role": "tool", "content": "x"}) == set()


def test_tool_pair_linked_call_to_result_and_parallel_chain():
    call = {"role": "assistant", "tool_calls": [{"id": "call_1"}, {"id": "call_2"}]}
    r1 = {"role": "tool", "tool_call_id": "call_1", "content": "a"}
    r2 = {"role": "tool", "tool_call_id": "call_2", "content": "b"}
    user = {"role": "user", "content": "next"}
    assert _tool_pair_linked(call, r1)
    assert _tool_pair_linked(r1, r2)  # parallel run chain
    assert not _tool_pair_linked(call, user)
    assert not _tool_pair_linked(user, r1)


# ---------------------------------------------------------------------------
# Fix 2 — orphaned tool results are dropped; valid pairs survive
# ---------------------------------------------------------------------------
def _valid_openai_history():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        {"role": "assistant", "content": "done"},
    ]


def test_valid_history_unchanged_by_orphan_drop():
    msgs = _valid_openai_history()
    out = _drop_orphaned_tool_results(msgs)
    assert out == msgs


def test_orphaned_openai_tool_result_dropped():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "call_missing", "content": "orphan"},
        {"role": "assistant", "content": "done"},
    ]
    out = _drop_orphaned_tool_results(msgs)
    assert [m.get("role") for m in out] == ["user", "assistant"]


def test_tool_result_without_call_id_dropped():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "content": "no id"},
        {"role": "tool", "tool_call_id": "", "content": "empty id"},
        {"role": "assistant", "content": "done"},
    ]
    out = _drop_orphaned_tool_results(msgs)
    assert [m.get("role") for m in out] == ["user", "assistant"]


def test_mismatched_call_id_dropped_matching_kept():
    msgs = [
        {"role": "assistant", "tool_calls": [
            {"id": "call_real", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_wrong", "content": "bad"},
        {"role": "tool", "tool_call_id": "call_real", "content": "good"},
    ]
    out = _drop_orphaned_tool_results(msgs)
    assert [m.get("tool_call_id") for m in out if m.get("role") == "tool"] == ["call_real"]


def test_parallel_valid_results_all_kept():
    msgs = [
        {"role": "assistant", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "g", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "a"},
        {"role": "tool", "tool_call_id": "call_2", "content": "b"},
        {"role": "assistant", "content": "done"},
    ]
    assert _drop_orphaned_tool_results(msgs) == msgs


def test_orphaned_anthropic_tool_result_block_dropped_message_kept_if_text_remains():
    msgs = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "f", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_missing", "content": "orphan"},
            {"type": "text", "text": "and also this"},
        ]},
    ]
    out = _drop_orphaned_tool_results(msgs)
    assert len(out) == 2
    assert out[1]["content"] == [{"type": "text", "text": "and also this"}]


def test_orphaned_anthropic_only_tool_result_message_dropped():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_missing", "content": "x"}]},
        {"role": "assistant", "content": "ok"},
    ]
    out = _drop_orphaned_tool_results(msgs)
    assert [m.get("role") for m in out] == ["user", "assistant"]


def test_valid_anthropic_tool_pair_preserved():
    msgs = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "f", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}]},
    ]
    assert _drop_orphaned_tool_results(msgs) == msgs


# ---------------------------------------------------------------------------
# Fix 2 — trimming must never split a pair (the original mechanism)
# ---------------------------------------------------------------------------
def test_trim_never_splits_tool_pair():
    """Front-trimming a long history must drop call+result together.

    Regression: _trim_messages popped oldest-first with no pairing, so it
    could drop the assistant tool_calls message and leave its role=tool
    reply orphaned → upstream "No function call found ...".
    """
    pad = "x" * 4000  # ~1111 tokens each
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": pad},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": pad}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": pad},
        {"role": "user", "content": pad},
        {"role": "assistant", "content": "final"},
    ]
    out = _trim_messages(list(msgs), max_tokens=2500)
    # No surviving tool result may lack its call.
    surviving_calls: set[str] = set()
    for m in out:
        surviving_calls |= _message_tool_call_ids(m)
        for rid in _message_tool_result_ids(m):
            assert rid in surviving_calls, f"orphaned result {rid} after trim: {out}"
    assert out[-1]["content"] == "final"
    assert out[0]["role"] == "system"


def test_trim_drops_whole_early_exchange_before_later_ones():
    pad = "x" * 4000
    msgs = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_a", "type": "function", "function": {"name": "f", "arguments": pad}}]},
        {"role": "tool", "tool_call_id": "call_a", "content": pad},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_b", "type": "function", "function": {"name": "f", "arguments": pad}}]},
        {"role": "tool", "tool_call_id": "call_b", "content": pad},
        {"role": "assistant", "content": "end"},
    ]
    out = _trim_messages(list(msgs), max_tokens=2600)
    ids = [m.get("tool_call_id") or (m.get("tool_calls") or [{}])[0].get("id") for m in out]
    # Either the early exchange is gone entirely or fully present — never split.
    if "call_a" in ids:
        assert "call_a" in [((m.get("tool_calls") or [{}])[0].get("id")) for m in out]
    surviving: set[str] = set()
    for m in out:
        surviving |= _message_tool_call_ids(m)
    for m in out:
        for rid in _message_tool_result_ids(m):
            assert rid in surviving


def test_enforce_input_limit_drops_orphans_end_to_end():
    """The gate both prepare paths call must remove orphans before upstream."""
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "tool", "tool_call_id": "call_gone", "content": "orphan"},
        {"role": "assistant", "content": "ok"},
    ]
    out = _enforce_input_limit(list(msgs))
    assert all(m.get("tool_call_id") != "call_gone" for m in out)
    assert [m.get("role") for m in out] == ["user", "assistant"]


# ---------------------------------------------------------------------------
# Fix 2 — conversion round-trips preserve IDs (valid sequences untouched)
# ---------------------------------------------------------------------------
def test_anthropic_to_openai_preserves_tool_ids_and_pairing():
    msgs = [
        {"role": "assistant", "content": [
            {"type": "text", "text": "working"},
            {"type": "tool_use", "id": "toolu_42", "name": "read", "input": {"path": "/x"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_42", "content": "file contents"},
        ]},
    ]
    out = anthropic_messages_to_openai(msgs)
    assert out[0]["tool_calls"][0]["id"] == "toolu_42"
    assert out[1]["role"] == "tool"
    assert out[1]["tool_call_id"] == "toolu_42"
    # And the converted history passes the orphan guard unchanged.
    assert _drop_orphaned_tool_results(out) == out


def test_openai_to_anthropic_preserves_tool_ids_and_pairing():
    msgs = [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_7", "type": "function",
             "function": {"name": "read", "arguments": '{"path": "/x"}'}}]},
        {"role": "tool", "tool_call_id": "call_7", "content": "file contents"},
    ]
    out, _system = openai_messages_to_anthropic(msgs)
    assert out[0]["content"][-1]["type"] == "tool_use"
    assert out[0]["content"][-1]["id"] == "call_7"
    assert out[1]["content"][0]["type"] == "tool_result"
    assert out[1]["content"][0]["tool_use_id"] == "call_7"
    assert _drop_orphaned_tool_results(out) == out


def test_anthropic_assistant_without_id_gets_fresh_call_id():
    """Missing id on tool_use: a fresh call id is minted (existing contract)."""
    msgs = [
        {"role": "assistant", "content": [
            {"type": "tool_use", "name": "f", "input": {}},
        ]},
    ]
    out = anthropic_messages_to_openai(msgs)
    tc_id = out[0]["tool_calls"][0]["id"]
    assert tc_id.startswith("call_") and len(tc_id) > 5
