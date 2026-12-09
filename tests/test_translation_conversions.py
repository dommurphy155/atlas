"""Direct conversion coverage for translation_pkg messages/tools/reasoning.

These pin the Anthropic <-> OpenAI shapes the proxy depends on, including
tool-result image promotion and reasoning normalization.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from proxy.translation import (  # noqa: E402
    anthropic_messages_to_openai,
    anthropic_tools_to_openai,
    convert_tool_choice_anthropic_to_openai,
    convert_tool_choice_openai_to_anthropic,
    openai_messages_to_anthropic,
    openai_tools_to_anthropic,
)
from proxy.translation_pkg.reasoning import (  # noqa: E402
    _collect_reasoning_hints,
    _emit_reasoning_for_openai_chat,
    _emit_thinking_for_anthropic,
    _normalize_effort,
    _normalize_message_reasoning,
)


def test_tools_round_trip_and_custom_freeform_adapter():
    anthropic = [{
        "name": "search", "description": "Find", "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "cache_control": {"type": "ephemeral"},
    }]
    openai = anthropic_tools_to_openai(anthropic)
    assert openai[0]["type"] == "function"
    assert openai[0]["function"]["name"] == "search"
    assert openai[0]["function"]["_anthropic_cache_control"] == {"type": "ephemeral"}
    back = openai_tools_to_anthropic(openai)
    assert back[0]["input_schema"]["properties"] == {"q": {"type": "string"}}
    assert back[0]["cache_control"] == {"type": "ephemeral"}

    custom = anthropic_tools_to_openai([{"type": "custom", "name": "apply_patch", "description": "Patch"}])
    fn = custom[0]["function"]
    assert fn["name"] == "apply_patch"
    assert fn["parameters"]["properties"]["input"]["type"] == "string"
    assert "raw tool input" in fn["description"]


def test_tool_choice_both_directions():
    assert convert_tool_choice_anthropic_to_openai("any") == "required"
    assert convert_tool_choice_anthropic_to_openai({"type": "tool", "name": "x"}) == {"type": "function", "function": {"name": "x"}}
    assert convert_tool_choice_openai_to_anthropic("required", parallel_tool_calls=False) == {"type": "any", "disable_parallel_tool_use": True}
    assert convert_tool_choice_openai_to_anthropic({"type": "function", "function": {"name": "x"}}) == {"type": "tool", "name": "x"}


def test_anthropic_messages_to_openai_promotes_tool_images():
    msgs = [
        {"role": "user", "content": [
            {"type": "text", "text": "hi"},
            {"type": "tool_result", "tool_use_id": "t1", "content": [
                {"type": "text", "text": "ok"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}},
            ]},
        ]},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "think"},
            {"type": "text", "text": "done"},
            {"type": "tool_use", "id": "c1", "name": "search", "input": {"q": "x"}},
        ]},
    ]
    out = anthropic_messages_to_openai(msgs, system=[{"type": "text", "text": "Be terse"}])
    assert out[0] == {"role": "system", "content": "Be terse"}
    assert {"role": "tool", "tool_call_id": "t1", "content": "ok"} in out
    image_msgs = [m for m in out if isinstance(m.get("content"), list)]
    assert image_msgs[0]["content"][0]["image_url"]["url"] == "data:image/png;base64,AAA"
    assistant = out[-1]
    assert assistant["content"] == "done"
    assert assistant["reasoning_content"] == "think"
    assert assistant["tool_calls"][0]["function"]["arguments"] == '{"q":"x"}'


def test_openai_messages_to_anthropic_extracts_system_and_tools():
    out, system = openai_messages_to_anthropic([
        {"role": "developer", "content": "Rules"},
        {"role": "system", "content": "Be terse"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "search", "arguments": '{"q": "x"}'}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "found"},
    ])
    assert system == "Rules\nBe terse"
    assert out[1]["content"][0]["type"] == "tool_use"
    assert out[1]["content"][0]["input"] == {"q": "x"}
    assert out[2]["content"][0]["type"] == "tool_result"


def test_reasoning_hints_effort_and_normalization():
    assert _normalize_effort("HIGH") == "high"
    assert _normalize_effort("maximum") == "max"
    hints = _collect_reasoning_hints({"reasoning_effort": "medium", "thinking": {"type": "enabled", "budget_tokens": 512}})
    assert hints["effort"] == "medium"
    effort, _ = _emit_reasoning_for_openai_chat(hints)
    assert effort is None or isinstance(effort, dict)
    body = {"messages": [{"role": "assistant", "content": "x", "reasoning": "a", "reasoning_content": "b"}]}
    normalized = _normalize_message_reasoning(body["messages"], "dedupe")
    assert normalized[0].get("reasoning") == "a"
    assert "reasoning_content" not in normalized[0]
    stripped = _normalize_message_reasoning(body["messages"], "strip")
    assert "reasoning" not in stripped[0] and "reasoning_content" not in stripped[0]
    thinking, effort2 = _emit_thinking_for_anthropic(hints, {})
    assert thinking == {"type": "enabled", "budget_tokens": 1024}
    assert effort2 is None
