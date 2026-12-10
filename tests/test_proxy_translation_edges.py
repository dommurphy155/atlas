"""Coverage: proxy translation edges — responses_tools, trim, reasoning hints.

Pure-function tests: no network, no upstream. Pins namespace flattening
collisions, custom-tool unwrapping, token estimation/trimming invariants
(system messages protected, latest text preserved), effort normalisation.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from proxy.responses_tools import (  # noqa: E402
    _atlas_custom_tool_kind,
    _atlas_custom_tool_map,
    _atlas_flatten_namespace_tools,
    _atlas_tool_call_info,
    _atlas_tool_call_item,
    _atlas_tool_meta,
    _atlas_unwrap_custom_tool_args,
    _atlas_upstream_tool_name,
)
from proxy.translation_pkg.reasoning import (  # noqa: E402
    _collect_reasoning_hints,
    _extract_budget,
    _is_anthropic_content_list,
    _messages_have_tool_images,
    _messages_look_anthropic,
    _messages_look_openai_tools,
    _normalize_effort,
    _normalize_openai_tool_images,
    _stringify_args,
)
from proxy.translation_pkg.trim import (  # noqa: E402
    _enforce_input_limit,
    _estimate_tokens,
    _message_tokens,
    _strip_internal_from_messages,
    _strip_private_keys,
    _trim_message_content,
    _trim_messages,
)


# ---------------------------------------------------------------------------
# responses_tools
# ---------------------------------------------------------------------------
def test_custom_tool_map_and_unwrap():
    tools = [
        {"type": "custom", "name": "exec"},
        {"type": "freeform", "name": "patch"},
        {"type": "apply_patch"},
        {"type": "function", "name": "fn1"},
        "not-a-dict",
        {"name": "noname"},
    ]
    m = _atlas_custom_tool_map(tools)
    assert m["exec"]["type"] == "custom"
    assert m["patch"]["type"] == "freeform"
    assert m["apply_patch"]["type"] == "custom"
    assert "fn1" not in m
    assert _atlas_custom_tool_map(None) == {}
    assert _atlas_custom_tool_kind("exec", m) == "custom"
    assert _atlas_custom_tool_kind("fn1", m) is None
    # Unwrap: JSON {"input": ...} wrapper -> raw string; plain text untouched.
    assert _atlas_unwrap_custom_tool_args('{"input": "raw-text"}') == "raw-text"
    assert _atlas_unwrap_custom_tool_args("plain") == "plain"
    assert _atlas_unwrap_custom_tool_args(123) == 123


def test_namespace_flatten_collisions():
    items = [{
        "type": "additional_tools",
        "tools": [
            {"type": "namespace", "name": "functions", "tools": [
                {"type": "custom", "name": "exec"}]},
            {"type": "namespace", "name": "terminal", "tools": [
                {"type": "custom", "name": "exec"},
                {"type": "function", "name": "run"}]},
            {"type": "namespace", "tools": [{"name": "bare"}]},
        ],
    }, {"type": "not-additional"}]
    tools, meta = _atlas_flatten_namespace_tools(items)
    names = [t["name"] for t in tools]
    assert "exec" in names  # default namespace keeps the bare name
    assert "terminal__exec" in names  # colliding non-default namespace qualified
    assert meta["terminal__exec"]["namespace"] == "terminal"
    assert meta["terminal__exec"]["name"] == "exec"
    # Existing-name collision gets a numeric suffix.
    tools2, _ = _atlas_flatten_namespace_tools(items, existing_names={"exec"})
    assert "functions__exec__2" in [t["name"] for t in tools2]
    assert _atlas_flatten_namespace_tools([]) == ([], {})
    assert _atlas_flatten_namespace_tools(None) == ([], {})


def test_upstream_name_and_tool_call_info():
    meta = {
        "exec": {"name": "exec", "namespace": "functions", "type": "custom"},
        "terminal__exec": {"name": "exec", "namespace": "terminal", "type": "custom"},
        "run": {"name": "run", "namespace": None, "type": "function"},
    }
    assert _atlas_upstream_tool_name("exec", "terminal", meta) == "terminal__exec"
    assert _atlas_upstream_tool_name("exec", "functions", meta) == "exec"
    assert _atlas_upstream_tool_name("run", None, meta) == "run"
    assert _atlas_upstream_tool_name("", None, meta) == ""
    assert _atlas_upstream_tool_name("unknown", None, meta) == "unknown"
    display, ns, kind = _atlas_tool_call_info("terminal__exec", meta, {})
    assert display == "exec" and ns == "terminal" and kind == "custom"
    display, ns, kind = _atlas_tool_call_info("run", meta, {})
    assert display == "run" and kind is None


def test_tool_meta_and_call_item_shapes():
    meta = _atlas_tool_meta([{"type": "function", "name": "f1"}, "junk", {"type": "function"}])
    assert meta == {"f1": {"name": "f1", "namespace": None, "type": "function"}}
    fn_item = _atlas_tool_call_item({"id": "call1", "name": "f1", "args": '{"a":1}'})
    assert fn_item["type"] == "function_call" and fn_item["arguments"] == '{"a":1}'
    assert fn_item["id"].startswith("fc_")
    custom = _atlas_tool_call_item(
        {"id": "call2", "name": "exec", "custom_kind": "custom",
         "args": '{"input":"ls -la"}', "namespace": "terminal"})
    assert custom["type"] == "custom_tool_call" and custom["input"] == "ls -la"
    assert custom["namespace"] == "terminal" and custom["id"].startswith("ctc_")
    empty = _atlas_tool_call_item({"id": "c3", "name": "f"}, include_args=False)
    assert empty["arguments"] == ""


# ---------------------------------------------------------------------------
# trim
# ---------------------------------------------------------------------------
def test_token_estimation_and_trim_invariants():
    assert _estimate_tokens("") == 0
    assert _estimate_tokens(None) == 0
    assert _estimate_tokens("x" * 36) >= 1
    msg = {"role": "user", "content": "hello world " * 20}
    assert _message_tokens(msg) > 0
    # Under budget: unchanged (identity preserved by _trim_messages fast path).
    msgs = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    assert _trim_messages(msgs, 100000) is msgs
    # Over budget: system protected, oldest dropped first, order retained.
    big = "word " * 5000
    msgs2 = [
        {"role": "system", "content": "keep me"},
        {"role": "user", "content": big},
        {"role": "assistant", "content": big},
        {"role": "user", "content": "latest question"},
    ]
    out = _trim_messages(msgs2, 200)
    assert out[0]["content"] == "keep me"
    assert any("latest question" in str(m.get("content")) for m in out)
    assert _trim_messages([], 100) == []
    assert _trim_messages(msgs2, 0) == msgs2


def test_trim_message_content_and_strips():
    m = {"role": "user", "content": "x" * 10000}
    trimmed = _trim_message_content(m, 10)
    assert len(trimmed["content"]) < len(m["content"])
    blocks = {"role": "user", "content": [
        {"type": "text", "text": "y" * 5000},
        {"type": "image_url", "image_url": {"url": "http://x/y.png"}},
    ]}
    out = _trim_message_content(blocks, 50)
    # Non-text blocks retained even when text is trimmed away.
    assert any(b.get("type") == "image_url" for b in out["content"])
    # Internal thinking stripped; private keys removed. Both helpers are
    # copy-on-write (never mutate the caller's dicts), so the RETURNED
    # list is what carries the stripped view.
    msgs = [{"role": "assistant", "_anthropic_cache_control": {"type": "ephemeral"},
             "content": [{"type": "thinking", "thinking": "secret"},
                         {"type": "text", "text": "visible"}]}]
    stripped = _strip_private_keys(_strip_internal_from_messages(msgs))
    assert [b["type"] for b in stripped[0]["content"]] == ["text"]
    assert "_anthropic_cache_control" not in stripped[0]
    assert msgs[0]["content"][0]["type"] == "thinking"  # caller untouched
    limited = _enforce_input_limit([{"role": "user", "content": "hi"}])
    assert limited[0]["content"] == "hi"


# ---------------------------------------------------------------------------
# reasoning
# ---------------------------------------------------------------------------
def test_reasoning_normalisation_and_hints():
    assert _stringify_args("s") == "s"
    assert "1" in _stringify_args({"a": 1})
    assert _normalize_effort(None) is None
    assert _normalize_effort(0) == "none"
    assert _normalize_effort(512) == "low"
    assert _normalize_effort(4096) == "medium"
    assert _normalize_effort(20000) == "high"
    assert _normalize_effort(10**9) == "xhigh"
    assert _normalize_effort("HIGH") == "high"
    assert _normalize_effort("bogus-effort") == "medium"
    assert _extract_budget(None) is None
    assert _extract_budget(2048) == 2048
    assert _extract_budget({"budget_tokens": 1024}) == 1024
    assert _extract_budget({"max_tokens": 512}) == 512
    assert _extract_budget("nope") is None
    body = {"reasoning_effort": "high", "messages": [
        {"role": "user", "content": [{"type": "thinking", "thinking": "t"}]}]}
    hints = _collect_reasoning_hints(body)
    assert isinstance(hints, dict)
    # Anthropic content lists carry thinking/tool blocks, not bare text.
    assert _is_anthropic_content_list([{"type": "thinking", "thinking": "t"}]) is True
    assert _is_anthropic_content_list([{"type": "text", "text": "x"}]) is False
    assert _is_anthropic_content_list("str") is False
    msgs_img = [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "AA"}}]}]
    # Exact semantics (previously `in (True, False)` — unfalsifiable):
    # tool-image detection requires role=="tool" with an image block.
    assert _messages_have_tool_images(msgs_img) is False  # user role, not tool
    tool_img = [{"role": "tool", "content": [{"type": "input_image", "image_url": "x"}]}]
    assert _messages_have_tool_images(tool_img) is True
    assert _messages_look_anthropic(
        [{"role": "user", "content": [{"type": "text", "text": "x"}]}]) is False
    assert _messages_look_anthropic(
        [{"role": "user", "content": [{"type": "thinking", "thinking": "t"}]}]) is True
    assert _messages_look_openai_tools(
        [{"role": "assistant", "tool_calls": []}]) is True  # key present
    assert _messages_look_openai_tools(
        [{"role": "user", "content": "hi"}]) is False
    normalised = _normalize_openai_tool_images(msgs_img)
    assert isinstance(normalised, list)
    assert normalised == msgs_img  # non-tool messages pass through untouched


def test_discovery_router_agents_and_commands(dash_client=None):
    """chat_pkg/discovery: agents picker + slash commands from disk/state."""
    from dashboard.api.routers.chat_pkg import discovery as disc
    skills = disc._skill_names()
    assert isinstance(skills, list)
    plugins = disc._plugin_names()
    assert isinstance(plugins, list)


@pytest.fixture()
def dash_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_DATA_DIR", str(tmp_path))
    from dashboard.api import db
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "atlas.db")
    db.init_db()
    sys.path.insert(0, str(REPO / "tests"))
    from _chat_helpers import signed_in_client
    return signed_in_client("pw-Long-Enough-1", step_up=True)


def test_discovery_endpoints_authenticated(dash_client, monkeypatch, tmp_path):
    """chat discovery router: /agents + /commands honour session + disk skills."""
    skills_root = tmp_path / "home" / ".hermes" / "skills"
    skill_dir = skills_root / "my-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# skill")
    deep = skill_dir / "nested" / "too-deep"
    deep.mkdir(parents=True)
    (deep / "SKILL.md").write_text("# deep")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    r = dash_client.get("/api/chat/agents")
    assert r.status_code == 200 and "agents" in r.json()
    names = {a["name"] for a in r.json()["agents"]}
    assert names <= {"claude", "codex", "hermes"}
    codex = next((a for a in r.json()["agents"] if a["name"] == "codex"), None)
    if codex:
        assert "auth_source" in codex  # categorical preflight, never a secret

    c = dash_client.get("/api/chat/commands")
    assert c.status_code == 200
    body = c.json()
    assert "my-skill" in body["skills"]
    assert isinstance(body["plugins"], list)
    assert isinstance(body["agents"], list)
