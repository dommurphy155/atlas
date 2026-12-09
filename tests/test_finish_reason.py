"""Finish-reason translation must only ever emit valid Anthropic values.

Regression: the live OpenAI->Anthropic mapper emitted `tool_calls` and
`stop` (neither is a valid Anthropic stop_reason) on the
OpenAI-compatible-provider /v1/messages path, while the correct table
sat dead. Both the non-streaming and streaming translators now route
through one implementation.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_finish_reason.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import pytest  # noqa: E402

from proxy.translation import (  # noqa: E402
    _anthropic_stop_reason,
    map_finish_reason_openai_to_anthropic,
    openai_response_to_anthropic,
    openai_sse_to_anthropic_sse,
)

VALID_ANTHROPIC_STOP_REASONS = {"end_turn", "max_tokens", "tool_use", "stop_sequence", "pause_turn", "refusal"}

TABLE = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "content_filter": "end_turn",
    "function_call": "tool_use",
    "abort": "end_turn",
    None: "end_turn",
    "": "end_turn",
    "some_future_reason": "end_turn",
}


@pytest.mark.parametrize("openai_reason,expected", TABLE.items())
def test_stop_reason_table(openai_reason, expected):
    assert _anthropic_stop_reason(openai_reason) == expected
    assert _anthropic_stop_reason(openai_reason) in VALID_ANTHROPIC_STOP_REASONS


def test_response_translator_emits_valid_stop_reason():
    for reason, expected in TABLE.items():
        out = openai_response_to_anthropic({
            "id": "chatcmpl-1",
            "model": "m1",
            "choices": [{
                "message": {"role": "assistant", "content": "hi"},
                "finish_reason": reason,
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        })
        assert out["stop_reason"] == expected, f"{reason!r} -> {out['stop_reason']!r}"


def test_stream_translator_never_emits_invalid_stop_reason():
    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = openai_sse_to_anthropic_sse(
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}, state)
    deltas = [payload for kind, payload in events if kind == "message_delta"]
    assert deltas and deltas[-1]["delta"]["stop_reason"] == "tool_use"


def test_base_mapper_contract_unchanged_for_known_values():
    # The shared table itself: known values map correctly; None stays None
    # for callers that distinguish "absent" (the _anthropic_stop_reason
    # wrapper is what defaults None -> end_turn).
    assert map_finish_reason_openai_to_anthropic(None) is None
    assert map_finish_reason_openai_to_anthropic("stop") == "end_turn"
    assert map_finish_reason_openai_to_anthropic("tool_calls") == "tool_use"
