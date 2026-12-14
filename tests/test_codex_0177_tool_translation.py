"""Codex 0.177 tool-translation regressions.

Covers the shapes Codex 0.177 actually sends: several developer
messages, additional_tools namespace groups, custom exec tool, and
tool outputs as content-block lists.
"""
from proxy.responses_api import _flatten_tool_output, _message_content
from proxy.responses_tools import (
    _atlas_flatten_namespace_tools,
    _atlas_tool_call_item,
    _repair_exec_input,
)
from proxy.system_prompt import _structural_filter
from proxy.translation_pkg.tools import anthropic_tools_to_openai


def test_all_system_messages_kept_for_non_claude():
    msgs = [
        {"role": "system", "content": "main instructions"},
        {"role": "system", "content": "skills"},
        {"role": "system", "content": "multi-agent mode"},
        {"role": "user", "content": "hi"},
    ]
    out = _structural_filter(msgs, keep_developer=True, is_claude_code=False)
    assert [m["content"] for m in out] == [
        "main instructions", "skills", "multi-agent mode", "hi"]


def test_claude_code_still_drops_mid_system():
    msgs = [
        {"role": "system", "content": "main"},
        {"role": "system", "content": "mid"},
        {"role": "user", "content": "hi"},
    ]
    out = _structural_filter(msgs, is_claude_code=True)
    assert [m["content"] for m in out] == ["main", "hi"]


def test_tool_output_block_list_flattens_to_string():
    out = _flatten_tool_output([
        {"type": "input_text", "text": "Script completed\nOutput:\n"},
        {"type": "input_text", "text": "hello\n"},
    ])
    assert out == "Script completed\nOutput:\n\nhello\n"
    assert _flatten_tool_output("plain") == "plain"
    assert _flatten_tool_output(None) == ""


def test_message_content_preserves_images():
    out = _message_content([
        {"type": "input_text", "text": "look"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAA"},
    ])
    assert out[0] == {"type": "text", "text": "look"}
    assert out[1]["type"] == "image_url"
    assert _message_content([{"type": "input_text", "text": "hi"}]) == "hi"


def test_additional_tools_direct_and_nested():
    items = [{
        "type": "additional_tools",
        "tools": [
            {"type": "function", "name": "direct_tool"},
            {"type": "namespace", "name": "functions", "tools": [
                {"type": "custom", "name": "exec"},
                {"type": "namespace", "name": "clock", "tools": [
                    {"type": "function", "name": "curr_time"},
                ]},
            ]},
        ],
    }]
    tools, meta = _atlas_flatten_namespace_tools(items)
    names = {t["name"] for t in tools}
    assert names == {"direct_tool", "exec", "curr_time"}
    assert meta["exec"]["namespace"] == "functions"
    assert meta["curr_time"]["namespace"] == "clock"


def test_encrypted_schema_key_stripped():
    tools = anthropic_tools_to_openai([{
        "type": "function",
        "name": "spawn_agent",
        "parameters": {
            "type": "object",
            "properties": {
                "message": {"type": "string", "encrypted": True},
            },
        },
    }])
    props = tools[0]["function"]["parameters"]["properties"]
    assert props["message"] == {"type": "string"}


def test_plain_shell_exec_input_repaired_to_js():
    repaired = _repair_exec_input("cat marker.txt")
    assert "tools.exec_command" in repaired
    assert "cat marker.txt" in repaired
    js = "const r = await tools.exec_command({cmd: 'ls'}); text(r.output);"
    assert _repair_exec_input(js) == js


def test_exec_tool_call_item_repairs_shell():
    item = _atlas_tool_call_item({
        "id": "call_1", "name": "exec", "upstream_name": "exec",
        "namespace": "functions", "custom_kind": "custom",
        "args": '{"input": "cat marker.txt"}',
    })
    assert item["type"] == "custom_tool_call"
    assert "tools.exec_command" in item["input"]
