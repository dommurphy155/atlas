"""Inline <think> blocks must become Anthropic thinking, not visible text."""
from proxy.translation_pkg.messages import openai_messages_to_anthropic
from proxy.translation_pkg.responses import (
    openai_response_to_anthropic,
    openai_sse_to_anthropic_sse,
)


def _chunk(content=None, finish=None, tool_calls=None):
    delta = {}
    if content is not None:
        delta["content"] = content
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def _texts(events, kind):
    return "".join(
        data["delta"][kind]
        for _name, data in events
        if data and data.get("delta", {}).get("type") == f"{kind}_delta"
    )


def test_nonstreaming_leading_think_becomes_thinking_block():
    out = openai_response_to_anthropic({
        "model": "MiniMaxAI/MiniMax-M2.7",
        "choices": [{"finish_reason": "stop", "message": {
            "role": "assistant",
            "content": "<think>plan</think>\n\nvisible answer",
        }}],
    })
    assert out["content"] == [
        {"type": "thinking", "thinking": "plan"},
        {"type": "text", "text": "visible answer"},
    ]


def test_streaming_think_tags_fragmented_across_chunks():
    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = []
    for part in ["<thi", "nk>pla", "n</thi", "nk>\n\nvis", "ible"]:
        events += openai_sse_to_anthropic_sse(_chunk(part), state=state)
    events += openai_sse_to_anthropic_sse(_chunk(finish="stop"), state=state)
    assert _texts(events, "thinking") == "plan"
    assert _texts(events, "text") == "visible"
    assert "<think>" not in _texts(events, "text")
    assert "</think>" not in _texts(events, "text")


def test_streaming_unclosed_think_before_tool_call():
    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = openai_sse_to_anthropic_sse(
        _chunk("<think>read the directory"), state=state)
    events += openai_sse_to_anthropic_sse(_chunk(tool_calls=[{
        "index": 0, "id": "call_1",
        "function": {"name": "Read", "arguments": "{}"},
    }]), state=state)
    events += openai_sse_to_anthropic_sse(
        _chunk(finish="tool_calls"), state=state)
    assert _texts(events, "thinking") == "read the directory"
    assert _texts(events, "text") == ""
    assert any(
        data and data.get("content_block", {}).get("type") == "tool_use"
        for _name, data in events
    )


def test_literal_think_tag_after_visible_text_is_preserved():
    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = openai_sse_to_anthropic_sse(
        _chunk("Example: <think>not reasoning</think>"), state=state)
    events += openai_sse_to_anthropic_sse(_chunk(finish="stop"), state=state)
    assert _texts(events, "text") == "Example: <think>not reasoning</think>"
    assert _texts(events, "thinking") == ""


def test_history_assistant_think_becomes_thinking_block():
    out, _system = openai_messages_to_anthropic([{
        "role": "assistant",
        "content": "<think>plan</think>\n\nanswer",
    }])
    assert out[0]["content"] == [
        {"type": "thinking", "thinking": "plan"},
        {"type": "text", "text": "answer"},
    ]


def test_unclosed_think_final_section_becomes_visible_text_streaming():
    state = {"thinking_started": False, "tool_blocks": {}, "next_index": 1}
    events = openai_sse_to_anthropic_sse(
        _chunk("<think>Let me summarise.\n\n\nThe directory contains proxy/ and tests/."),
        state=state)
    events += openai_sse_to_anthropic_sse(_chunk(finish="stop"), state=state)
    assert _texts(events, "text") == "The directory contains proxy/ and tests/."


def test_unclosed_think_final_section_becomes_visible_text_nonstreaming():
    out = openai_response_to_anthropic({
        "model": "MiniMaxAI/MiniMax-M2.7",
        "choices": [{"finish_reason": "stop", "message": {
            "role": "assistant",
            "content": "<think>Let me summarise.\n\n\nThe directory contains proxy/.",
        }}],
    })
    assert {"type": "text", "text": "The directory contains proxy/."} in out["content"]
