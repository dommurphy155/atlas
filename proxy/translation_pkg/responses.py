"""Finish-reason/usage mapping, SSE framing + response translation, prepare_* entry points."""
from __future__ import annotations

from . import base as _base  # noqa: E402
from .base import *  # noqa: F401,F403
from .base import _normalize_message_reasoning  # noqa: E402
from .messages import anthropic_messages_to_openai, openai_messages_to_anthropic, unwrap_hook_context_blocks
from .reasoning import (
    _collect_reasoning_hints,
    _emit_reasoning_for_openai_chat,
    _emit_thinking_for_anthropic,
    _messages_have_tool_images,
    _messages_look_anthropic,
    _messages_look_openai_tools,
    _normalize_openai_tool_images,
    split_leading_think,
    split_unclosed_think_final,
)
from .tools import (
    anthropic_tools_to_openai,
    convert_tool_choice_anthropic_to_openai,
    convert_tool_choice_openai_to_anthropic,
    openai_tools_to_anthropic,
)
from .trim import _enforce_input_limit, _strip_private_keys

# ---------------------------------------------------------------------------
# Finish reason & usage (response path)
# ---------------------------------------------------------------------------

def map_finish_reason_openai_to_anthropic(reason: Optional[str]) -> Optional[str]:
    if reason is None:
        return None
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "content_filter": "end_turn",
        "function_call": "tool_use",
    }.get(reason, reason)


def map_finish_reason_anthropic_to_openai(reason: Optional[str]) -> Optional[str]:
    if reason is None:
        return None
    return {
        "end_turn": "stop",
        "max_tokens": "length",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        "pause_turn": "stop",
        "refusal": "content_filter",
    }.get(reason, reason)


def translate_usage_anthropic_to_openai(usage: Optional[dict]) -> Optional[dict]:
    if not usage:
        return usage
    return {
        "prompt_tokens": usage.get("input_tokens", 0),
        "completion_tokens": usage.get("output_tokens", 0),
        "total_tokens": (
            usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
        ),
        "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
        "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
        "reasoning_tokens": usage.get("reasoning_tokens")
        or ((usage.get("output_tokens_details") or {}).get("reasoning_tokens")),
    }


def translate_usage_openai_to_anthropic(usage: Optional[dict]) -> Optional[dict]:
    if not usage:
        return usage
    out: dict[str, Any] = {
        "input_tokens": usage.get("prompt_tokens", usage.get("input_tokens", 0)),
        "output_tokens": usage.get(
            "completion_tokens", usage.get("output_tokens", 0)
        ),
    }
    details = (
        usage.get("completion_tokens_details")
        or usage.get("output_tokens_details")
        or {}
    )
    if "reasoning_tokens" in details or "reasoning_tokens" in usage:
        out["output_tokens_details"] = {
            "reasoning_tokens": details.get("reasoning_tokens")
            or usage.get("reasoning_tokens"),
        }
    for k in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        if k in usage:
            out[k] = usage[k]
    return out



# ---------------------------------------------------------------------------
# Public prepare functions
# ---------------------------------------------------------------------------

def prepare_chat_body(
    body: dict[str, Any],
    reasoning_mode: Optional[str] = None,
    *,
    harness=None,
    provider: Optional[str] = None,
    routed_model: Optional[str] = None,
) -> dict[str, Any]:
    """Normalize an incoming chat/completions body for OpenRouter.

    Accepts pure OpenAI, pure Anthropic, or mixed harness payloads.
    Emits only OpenRouter-safe chat/completions fields.

    *provider*/*routed_model* carry an authorised per-request route
    (proxy/routing.py): translation/compat follow that provider and
    the routed model is exact (force-default bypassed for this request
    only). Both None keeps the global active-provider behaviour.
    """
    from ..config import get_default_model, get_force_default_model, get_provider

    # Work on a shallow copy so we never mutate the caller's dict
    body = dict(body)
    body.pop("_atlas_route", None)  # internal field: never upstream

    _active = get_provider()
    _provider = provider or _active
    _default_model = (get_default_model() if _provider == _active
                      else get_default_model(_provider))

    # Resolve reasoning normalization mode: cache > override > env default
    _model = routed_model or body.get("model", "") or _default_model
    _mode = _resolve_reasoning_mode(_model, reasoning_mode, provider=_provider)

    # ----- Codex / empty request handling -----
    if not body.get("messages") and not body.get("prompt"):
        session_id = body.get("client_metadata", {}).get("session_id", "unknown")
        body["messages"] = [{"role": "user", "content": f"[Codex session {session_id}]"}]

    # Model resolution: per-provider force flag (default True) overrides every
    # request to the provider's default model. When False, the client's model
    # passes through if present (for multi-model setups). A routed model is
    # exact and bypasses the force flag for this request only.
    if routed_model:
        body["model"] = routed_model
    elif (get_force_default_model() if _provider == _active
          else get_force_default_model(_provider)) or not body.get("model"):
        body["model"] = _default_model

    # ----- tools -----
    if "tools" in body:
        body["tools"] = anthropic_tools_to_openai(body["tools"])

    # ----- tool_choice -----
    if "tool_choice" in body:
        body["tool_choice"] = convert_tool_choice_anthropic_to_openai(
            body["tool_choice"]
        )

    # ----- messages (heuristic conversion) -----
    msgs = body.get("messages")
    if msgs and isinstance(msgs, list) and msgs:
        msgs = unwrap_hook_context_blocks(msgs)
        body["messages"] = msgs
        # Convert when any Anthropic-style block is present (not only first msg).
        # A top-level "system" field is Anthropic-shaped too: Claude Code's
        # first turn is text-only blocks (system-reminders incl. hook
        # additionalContext + prompt), which block-type detection misses.
        # Passing that raw block list upstream loses every block but the
        # prompt on some providers; conversion joins them into one string.
        if _messages_look_anthropic(msgs) or body.get("system") is not None:
            system = body.pop("system", None)
            body["messages"] = anthropic_messages_to_openai(msgs, system)

        # Codex/OpenAI tool results can contain input_image blocks. These are
        # already OpenAI-shaped messages otherwise, but the image must be
        # promoted into a user multimodal message for Chat Completions.
        elif _messages_have_tool_images(msgs):
            body["messages"] = _normalize_openai_tool_images(msgs)

    # ----- message-level reasoning deduplication -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _normalize_message_reasoning(
            body["messages"], mode=_mode
        )

    # ----- stop -----
    if "stop_sequences" in body and "stop" not in body:
        body["stop"] = body.pop("stop_sequences")
    elif "stop_sequences" in body and "stop" in body:
        # Prefer the OpenAI key; drop the Anthropic alias
        body.pop("stop_sequences", None)

    # ----- max_tokens alias -----
    _apply_max_tokens_alias(body, prefer_completion=False)

    # ----- reasoning / thinking normalization -----
    hints = _collect_reasoning_hints(body)
    if hints:
        reasoning_obj, effort_shorthand = _emit_reasoning_for_openai_chat(hints)
        # Remove all source aliases first
        for k in (
            "thinking",
            "reasoning",
            "reasoning_effort",
            "reasoning_budget",
            "thinking_budget",
            "budget_tokens",
            "include_reasoning",
            "verbosity",
        ):
            body.pop(k, None)
        if reasoning_obj is not None:
            body["reasoning"] = reasoning_obj
        if effort_shorthand is not None and "reasoning" not in body:
            body["reasoning_effort"] = effort_shorthand
        # Keep verbosity only if it was not consumed as effort
        # (already popped above)

    # ----- parallel_tool_calls stays as-is (OpenRouter understands it) -----

    # ----- strip dangerous / Responses-only keys -----
    body = _sanitize_body(body, target="openai")

    # ----- NVIDIA strict-compat: fold system/output_config/reasoning -----
    # Zero-arg on the unrouted path preserves the historical seam.
    if _base._is_nvidia() if provider is None else _base._is_nvidia(_provider):
        body = _apply_nvidia_compat(body)

    # ----- system prompt override (additive) -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _inject_system_override_openai(
            body["messages"], harness=harness
        )

    # ----- enforce input token limit (strip thinking, trim oldest) -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _enforce_input_limit(body["messages"])

    # ----- strip internal private keys from messages before upstream -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _strip_private_keys(body["messages"])

    return body


def prepare_messages_body(
    body: dict[str, Any],
    reasoning_mode: Optional[str] = None,
    *,
    harness=None,
    provider: Optional[str] = None,
    routed_model: Optional[str] = None,
) -> dict[str, Any]:
    """Normalize an incoming Anthropic /messages body for OpenRouter.

    Accepts pure Anthropic, pure OpenAI, or mixed harness payloads.
    Emits only OpenRouter-safe Anthropic-messages fields.

    *provider*/*routed_model*: see prepare_chat_body.
    """
    from ..config import get_default_model, get_force_default_model, get_provider

    body = dict(body)
    body.pop("_atlas_route", None)  # internal field: never upstream

    _active = get_provider()
    _provider = provider or _active
    _default_model = (get_default_model() if _provider == _active
                      else get_default_model(_provider))

    # Resolve reasoning normalization mode: cache > override > env default
    _model = routed_model or body.get("model", "") or _default_model
    _mode = _resolve_reasoning_mode(_model, reasoning_mode, provider=_provider)

    # Same model resolution policy as prepare_chat_body: force to default
    # when per-provider flag is set or model is absent; otherwise pass
    # through. A routed model is exact (force bypassed, this request only).
    if routed_model:
        body["model"] = routed_model
    elif (get_force_default_model() if _provider == _active
          else get_force_default_model(_provider)) or not body.get("model"):
        body["model"] = _default_model

    # Capture parallel_tool_calls before we may strip it
    parallel = body.get("parallel_tool_calls")

    # ----- tools -----
    if "tools" in body:
        body["tools"] = openai_tools_to_anthropic(body["tools"])

    # ----- tool_choice (also folds parallel_tool_calls) -----
    if "tool_choice" in body or parallel is not None:
        tc = body.get("tool_choice")
        body["tool_choice"] = convert_tool_choice_openai_to_anthropic(
            tc, parallel_tool_calls=parallel
        )

    # ----- messages -----
    msgs = body.get("messages")
    if msgs and isinstance(msgs, list):
        msgs = unwrap_hook_context_blocks(msgs)
        body["messages"] = msgs
        if _messages_look_openai_tools(msgs) or any(
            isinstance(m, dict) and m.get("role") in ("system", "developer", "tool")
            for m in msgs
        ):
            # Also convert when system/developer roles are present so they
            # become the top-level system field.
            converted, system = openai_messages_to_anthropic(msgs)
            body["messages"] = converted
            if system and "system" not in body:
                body["system"] = system
        # else: pure Anthropic messages left alone
        body["messages"] = unwrap_hook_context_blocks(body["messages"])

    # ----- message-level reasoning deduplication -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _normalize_message_reasoning(
            body["messages"], mode=_mode
        )

    # ----- stop -----
    if "stop" in body and "stop_sequences" not in body:
        stop = body.pop("stop")
        if isinstance(stop, str):
            body["stop_sequences"] = [stop]
        elif isinstance(stop, list):
            body["stop_sequences"] = stop
    elif "stop" in body and "stop_sequences" in body:
        body.pop("stop", None)

    # ----- max_tokens (Anthropic requires it; alias from max_completion_tokens) -----
    _apply_max_tokens_alias(body, prefer_completion=False)
    max_tokens = body.get("max_tokens")
    if isinstance(max_tokens, (int, float)):
        max_tokens = int(max_tokens)
    else:
        max_tokens = None

    # ----- reasoning / thinking normalization -----
    hints = _collect_reasoning_hints(body)
    if hints:
        thinking_obj, output_config = _emit_thinking_for_anthropic(
            hints, max_tokens=max_tokens
        )
        for k in (
            "thinking",
            "reasoning",
            "reasoning_effort",
            "reasoning_budget",
            "thinking_budget",
            "budget_tokens",
            "include_reasoning",
            "verbosity",
        ):
            body.pop(k, None)
        if thinking_obj is not None:
            body["thinking"] = thinking_obj
        if output_config is not None:
            existing_oc = body.get("output_config")
            if isinstance(existing_oc, dict):
                existing_oc = dict(existing_oc)
                existing_oc.update(output_config)
                body["output_config"] = existing_oc
            else:
                body["output_config"] = output_config

        # Anthropic constraint: thinking + forced tool_choice is illegal
        if thinking_obj and thinking_obj.get("type") in ("enabled", "adaptive"):
            tc = body.get("tool_choice")
            if isinstance(tc, dict) and tc.get("type") in ("any", "tool"):
                log.warning(
                    "Dropping forced tool_choice %s because thinking is enabled "
                    "(Anthropic rejects this combination)",
                    tc,
                )
                body["tool_choice"] = {"type": "auto"}
            elif tc == "required":
                body["tool_choice"] = {"type": "auto"}

    # ----- strip parallel_tool_calls (folded into tool_choice) -----
    body.pop("parallel_tool_calls", None)

    # ----- strip dangerous keys -----
    body = _sanitize_body(body, target="anthropic")

    # ----- system prompt override -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"], body["system"] = _inject_system_override_anthropic(
            body["messages"], body.get("system"), harness=harness
        )

    # ----- enforce input token limit (strip thinking, trim oldest) -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _enforce_input_limit(body["messages"])

    # ----- strip internal private keys from messages before upstream -----
    if "messages" in body and isinstance(body["messages"], list):
        body["messages"] = _strip_private_keys(body["messages"])

    return body


# ---------------------------------------------------------------------------
# OpenAI → Anthropic response translation (OpenAI-compatible providers,
# e.g. NVIDIA, serving Anthropic /v1/messages clients)
# ---------------------------------------------------------------------------

def _anthropic_stop_reason(reason: Optional[str]) -> str:
    """Map an OpenAI finish_reason to a valid Anthropic stop_reason.

    Single live implementation (the earlier duplicate emitted the invalid
    values ``tool_calls``/``stop``; the correct table above was dead code).
    ``None``/unknown reasons default to ``end_turn`` — a stream that ends
    without a reason is a completed turn for the client, never an error.
    """
    mapped = map_finish_reason_openai_to_anthropic(reason)
    return mapped if mapped in ("end_turn", "max_tokens", "tool_use") else "end_turn"


def split_sse_frames(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Split complete SSE frames out of *buffer*; return (frames, remainder).

    Handles both ``\n\n`` and ``\r\n\r\n`` frame boundaries (some
    upstreams emit CRLF). Frames are returned without their terminator.
    This is the one splitter for the proxy hot path — previously each
    streaming translator hand-rolled its own, and the Responses-API
    translator handled only ``\n\n``, silently stalling on CRLF
    upstreams. (Pure function: the input buffer is never mutated.)
    """
    frames: list[bytes] = []
    buf = buffer
    while True:
        sep = buf.find(b"\n\n")
        width = 2
        if sep < 0:
            sep = buf.find(b"\r\n\r\n")
            width = 4
        if sep < 0:
            break
        frames.append(buf[:sep])
        buf = buf[sep + width:]
    return frames, buf


def openai_response_to_anthropic(data: dict[str, Any], *, rid: str = "") -> dict[str, Any]:
    """Convert a non-streaming OpenAI chat/completions response to the
    Anthropic /messages response shape.

    Input (OpenAI-style):
        {"id": "...", "choices": [{"message": {"role":"assistant","content":"...","tool_calls":[...]}}], "usage": {...}}

    Output (Anthropic-style):
        {"id": "...", "type": "message", "role": "assistant", "content": [...], "usage": {...}, ...}
    """
    import uuid

    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content_str = msg.get("content") or ""
    tool_calls = msg.get("tool_calls") or []
    reasoning_strs = [
        s for s in (msg.get("reasoning_content"), msg.get("reasoning"))
        if isinstance(s, str) and s.strip()
    ]
    inline_thinking, content_str = split_leading_think(content_str)
    if inline_thinking and not content_str and not tool_calls:
        inline_thinking, content_str = split_unclosed_think_final(inline_thinking)
    if inline_thinking:
        reasoning_strs.append(inline_thinking)

    content_blocks: list[dict[str, Any]] = []
    if reasoning_strs:
        # A reasoning-only response is real output, not an empty turn.
        content_blocks.append({
            "type": "thinking",
            "thinking": "\n".join(reasoning_strs),
        })
    if isinstance(content_str, str) and content_str:
        content_blocks.append({"type": "text", "text": content_str})

    tool_blocks: list[dict[str, Any]] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        # Anthropic tool_use.input is a JSON *object*; OpenAI carries the
        # arguments as a JSON string. Parse it (mirrors
        # _openai_assistant_to_anthropic in messages.py) — leaving it a
        # string breaks every strict Anthropic client.
        args = fn.get("arguments", "{}")
        if isinstance(args, str):
            try:
                args = loads(args)
            except Exception:
                args = {"raw": args}
        tool_blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
            "name": fn.get("name", ""),
            "input": args if isinstance(args, dict) else {"raw": args},
        })

    out: dict[str, Any] = {
        "id": data.get("id") or rid or f"msg_{uuid.uuid4().hex[:12]}",
        "type": "message",
        "role": "assistant",
        "model": data.get("model", ""),
        "content": content_blocks + tool_blocks,
        "stop_reason": _anthropic_stop_reason(choice.get("finish_reason")),
        "stop_sequence": None,
        "usage": translate_usage_openai_to_anthropic(data.get("usage")),
    }
    return out


# ---------------------------------------------------------------------------
# OpenAI SSE → Anthropic SSE streaming translation (OpenAI-compatible
# providers, e.g. NVIDIA, serving Anthropic /v1/messages clients)
# ---------------------------------------------------------------------------

def openai_sse_to_anthropic_sse(
    sse_chunk: dict[str, Any],
    state: Optional[dict[str, Any]] = None,
) -> list[tuple[str, Optional[dict]]]:
    """Convert a single OpenAI SSE payload into Anthropic SSE events."""

    out: list[tuple[str, Optional[dict]]] = []

    if state is None:
        state = {
            "thinking_started": False,
            "tool_blocks": {},
            "next_index": 1,
        }

    def _alloc() -> int:
        idx = state.get("next_index", 1)
        state["next_index"] = idx + 1
        return idx

    choices = sse_chunk.get("choices") or []
    if not choices:
        return out

    choice = choices[0]
    delta = choice.get("delta") or {}
    finish_reason = choice.get("finish_reason")

    # --- text / inline-think content ---
    # Some upstreams (MiniMax via Dahl) stream reasoning as a leading
    # <think>...</think> block inside delta.content instead of using
    # reasoning_content. Split it into a real Anthropic thinking block,
    # handling tags fragmented across SSE chunks. Only the leading block
    # is special; later literal tags remain visible text.
    def _emit_text(text: str) -> None:
        if text:
            state["visible_text_emitted"] = True
            out.append(("content_block_delta", {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            }))

    def _emit_thinking(text: str, *, inline: bool = False) -> None:
        if not text:
            return
        if inline:
            state["inline_think_text"] = state.get("inline_think_text", "") + text
        if not state.get("thinking_started"):
            state["thinking_index"] = _alloc()
            out.append(("content_block_start", {
                "type": "content_block_start",
                "index": state["thinking_index"],
                "content_block": {"type": "thinking", "thinking": ""},
            }))
            state["thinking_started"] = True
        out.append(("content_block_delta", {
            "type": "content_block_delta",
            "index": state["thinking_index"],
            "delta": {"type": "thinking_delta", "thinking": text},
        }))

    def _feed_content(content: str) -> None:
        mode = state.get("inline_think_mode", "undecided")
        buf = state.get("inline_think_buffer", "") + content
        if mode == "visible":
            state["inline_think_buffer"] = ""
            if state.pop("inline_think_strip_leading_ws", False):
                buf = buf.lstrip("\r\n")
                if not buf:
                    state["inline_think_strip_leading_ws"] = True
                    return
            _emit_text(buf)
            return
        if mode == "undecided":
            stripped = buf.lstrip()
            if stripped.startswith("<think>"):
                state["inline_think_mode"] = "in_think"
                buf = stripped[len("<think>"):]
            elif "<think>".startswith(stripped):
                # Whitespace or a fragmented opening tag; wait for more.
                state["inline_think_buffer"] = buf
                return
            else:
                state["inline_think_mode"] = "visible"
                state["inline_think_buffer"] = ""
                _emit_text(buf)
                return
        # in_think: emit up to </think>, holding a possible fragmented
        # closing tag suffix for the next chunk.
        end = buf.find("</think>")
        if end >= 0:
            _emit_thinking(buf[:end], inline=True)
            state["inline_think_mode"] = "visible"
            state["inline_think_buffer"] = ""
            visible = buf[end + len("</think>"):].lstrip("\r\n")
            if visible:
                _emit_text(visible)
            else:
                state["inline_think_strip_leading_ws"] = True
            return
        hold = 0
        for n in range(min(len(buf), len("</think>") - 1), 0, -1):
            if "</think>".startswith(buf[-n:]):
                hold = n
                break
        _emit_thinking(buf[:-hold] if hold else buf, inline=True)
        state["inline_think_buffer"] = buf[-hold:] if hold else ""

    content = delta.get("content")
    if isinstance(content, str) and content:
        _feed_content(content)

    # --- reasoning / thinking field ---
    reasoning = delta.get("reasoning_content") or delta.get("reasoning")
    if isinstance(reasoning, str) and reasoning:
        _emit_thinking(reasoning)

    # --- tool calls ---
    tcs = delta.get("tool_calls") or []

    for tc in tcs:
        if not isinstance(tc, dict):
            continue

        idx = tc.get("index", 0)
        try:
            idx = int(idx)
        except Exception:
            idx = 0
        fn = tc.get("function") or {}
        name = fn.get("name")
        arguments = fn.get("arguments")

        if arguments and not isinstance(arguments, str):
            import json
            arguments = json.dumps(arguments)

        block = state["tool_blocks"].get(idx)

        # Some upstreams stream argument fragments before the chunk that
        # carries the tool name. Buffer them instead of dropping them:
        # without this the arguments are silently lost and the client
        # sees an empty tool call.
        if block is None:
            block = {
                "anthropic_idx": None,
                "started": False,
                "pending_args": "",
                "pending_id": tc.get("id") or "",
            }
            state["tool_blocks"][idx] = block
        if tc.get("id"):
            block["pending_id"] = tc["id"]

        if name and not block["started"]:
            block["anthropic_idx"] = _alloc()
            block["started"] = True
            state["tool_block_started"] = True
            block["name"] = name

            out.append(("content_block_start", {
                "type": "content_block_start",
                "index": block["anthropic_idx"],
                "content_block": {
                    "type": "tool_use",
                    "id": block.get("pending_id") or tc.get("id") or "",
                    "name": name,
                    "input": {},
                },
            }))
            if block.get("pending_args"):
                out.append(("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block["anthropic_idx"],
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": block.pop("pending_args"),
                    },
                }))

        if arguments:
            if block["started"]:
                out.append(("content_block_delta", {
                    "type": "content_block_delta",
                    "index": block["anthropic_idx"],
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": arguments,
                    },
                }))
            else:
                block["pending_args"] = block.get("pending_args", "") + str(arguments)

    # --- finish ---
    if finish_reason:
        held = state.get("inline_think_buffer", "")
        if held:
            if state.get("inline_think_mode") == "in_think":
                _emit_thinking(held, inline=True)
            else:
                _emit_text(held)
            state["inline_think_buffer"] = ""
        if (
            state.get("inline_think_mode") == "in_think"
            and not state.get("visible_text_emitted")
            and not state.get("tool_block_started")
            and state.get("inline_think_text")
        ):
            _thinking, _final = split_unclosed_think_final(state["inline_think_text"])
            if _final:
                _emit_text(_final)
        # Close thinking exactly once.
        if state["thinking_started"]:
            out.append(("content_block_stop", {
                "type": "content_block_stop",
                "index": state.get("thinking_index", 1),
            }))
            state["thinking_started"] = False

        # A tool block whose name never arrived is unusable; drop it
        # rather than emitting a stop for a block that never started.
        for block in list(state["tool_blocks"].values()):
            if not block.get("started"):
                continue
            out.append(("content_block_stop", {
                "type": "content_block_stop",
                "index": block["anthropic_idx"],
            }))
        state["tool_blocks"].clear()

        _usage = sse_chunk.get("usage") or {}
        _msg_delta: dict[str, Any] = {
            "type": "message_delta",
            "delta": {
                "stop_reason": _anthropic_stop_reason(finish_reason),
            },
        }
        if _usage:
            _msg_delta["usage"] = {
                "input_tokens": int(_usage.get("prompt_tokens", 0) or 0),
                "output_tokens": int(_usage.get("completion_tokens", 0) or 0),
            }
        out.append(("message_delta", _msg_delta))
    return out

