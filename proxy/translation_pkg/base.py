"""Shared constants/helpers for the translation subpackage.

Goal (unchanged from the former translation.py): accept every reasonable
harness / SDK payload shape and emit only fields that OpenRouter (and
the underlying providers it routes to) will accept. Unknown or
provider-rejected keys are normalized or dropped so they never produce
upstream HTTP 400s.
"""
from __future__ import annotations

import uuid
from typing import Any, Optional

from ..config import (
    NVIDIA_SUPPORTED_PARAMS,
    REASONING_MODE,
    get_logger,
    get_provider,
    provider_strict_param_compat,
)
from ..system_prompt import (
    _inject_system_override_anthropic,
    _inject_system_override_openai,
    detect_harness,
)
from ..utils import loads

log = get_logger(__name__)

# Explicit surface: submodules `from .base import *` get exactly this.
__all__ = [
    "_EFFORT_VALUES", "_EFFORT_ALIASES", "_THINKING_TYPES",
    "_ANTHROPIC_BLOCK_TYPES", "_STRIP_AFTER_NORMALIZE", "_SAFE_FORWARD",
    "_NV_NEVER_FORWARD", "_nvidia_system_text", "_apply_nvidia_compat",
    "_is_nvidia",
    "_REASONING_MODE_CACHE", "_REASONING_MODE_CACHE_MAX",
    "_resolve_reasoning_mode", "_cache_reasoning_mode",
    "note_reasoning_rejected", "_normalize_message_reasoning",
    "_sanitize_body", "_apply_max_tokens_alias",
    "log", "uuid", "loads",
    "Any", "Optional",
    "_inject_system_override_openai", "_inject_system_override_anthropic",
    "detect_harness",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# OpenAI / OpenRouter reasoning_effort values (plus common aliases).
_EFFORT_VALUES = frozenset(
    {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
)

# Map common non-standard effort strings → canonical.
_EFFORT_ALIASES: dict[str, str] = {
    "auto": "medium",
    "default": "medium",
    "normal": "medium",
    "full": "high",
    "maximum": "max",
    "ultra": "high",
    "min": "minimal",
    "disabled": "none",
    "off": "none",
    "0": "none",
    "1": "low",
    "2": "medium",
    "3": "high",
}

# Anthropic thinking.type values we understand.
_THINKING_TYPES = frozenset({"enabled", "adaptive", "disabled"})

# Content-block types that indicate an Anthropic-shaped message list.
_ANTHROPIC_BLOCK_TYPES = frozenset(
    {
        "tool_use",
        "tool_result",
        "thinking",
        "redacted_thinking",
        "image",
        "document",
        "search_result",
        "server_tool_use",
        "web_search_tool_result",
        "code_execution_tool_result",
        "mcp_tool_use",
        "mcp_tool_result",
        "container_upload",
        "text",  # alone is ambiguous; used with others
    }
)

# Top-level keys that are known to be invalid / dangerous for OpenRouter
# chat/completions or messages and should be stripped after normalization.
# (Responses-API-only fields, harness-private keys, deprecated aliases that
# we have already rewritten, etc.)
_STRIP_AFTER_NORMALIZE = frozenset(
    {
        # OpenAI Responses API shapes (not supported on chat/messages path)
        "input",
        "instructions",
        "previous_response_id",
        "response_id",
        "conversation",
        "conversation_id",
        "parent_response_id",
        "store",
        "client_metadata",
        "prompt_cache_key",
        "prompt_cache_retention",
        "safety_identifier",
        "truncation",
        "include",
        "text",  # Responses structured-output container
        # Anthropic-native fields that OpenRouter prices on /messages.
        #
        # "safeguards" is sent by Claude Code on every /v1/messages request
        # (dangerous_tool_use classifier). OpenRouter forwards it to a
        # billable Anthropic-native route, so a request carrying it 402s
        # with "Insufficient credits" on any zero-credit account — even
        # for a ":free" model. Stripped: the classifier is a client-side
        # safety feature, not something the upstream model needs.
        #
        # "context_management" (clear_thinking_20251015) is an Anthropic
        # server-side context-editing feature with no OpenRouter equivalent.
        # It is inert today but rides the same native path — strip it so a
        # future OpenRouter price change cannot 402 us again.
        "safeguards",
        "context_management",
        # Already consumed / rewritten
        "thinking",
        "reasoning_budget",
        "thinking_budget",
        "budget_tokens",
        "include_reasoning",
        "reasoning_tokens",
        "reasoning_mode",
        "reasoning_details",  # request-side only; response path is separate
        # Common harness private / experimental keys
        "betas",
        "anthropic_beta",
        "anthropic_version",
        "x-api-key",
        "api_key",
        "extra_headers",
        "extra_body",
        "client",
        "timeout",
        "http_client",
        "base_url",
        "default_headers",
        "_debug_render_only",
        "debug_render_only",
    }
)

# Keys that are safe to forward unchanged (OpenRouter accepts them or
# silently ignores them without 400).
_SAFE_FORWARD = frozenset(
    {
        "model",
        "models",
        "messages",
        "system",
        "prompt",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "stop",
        "stop_sequences",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "top_k",
        "top_a",
        "min_p",
        "frequency_penalty",
        "presence_penalty",
        "repetition_penalty",
        "seed",
        "n",
        "stream",
        "stream_options",
        "response_format",
        "structured_outputs",
        "logit_bias",
        "logprobs",
        "top_logprobs",
        "user",
        "metadata",
        "provider",
        "plugins",
        "transforms",
        "route",
        "reasoning",
        "reasoning_effort",
        "verbosity",
        "output_config",
        "modalities",
        "prediction",
        "service_tier",
        "web_search_options",
        "cache_control",
        "max_tool_calls",
        "stop_server_tools_when",
    }
)

# Keys that must never be forwarded to NVIDIA's hosted endpoint.
# NVIDIA's strict validator 400s on unknown top-level parameters
# (``output_config``, top-level ``system``, the OpenRouter ``reasoning``
# object) instead of ignoring them. ``response_format`` /
# ``reasoning_effort`` / ``chat_template_kwargs`` are supported and are
# kept; ``output_config`` is folded into those (see
# ``_apply_nvidia_compat``) before this set is enforced.
_NV_NEVER_FORWARD = frozenset(
    {
        "output_config",
        "system",
        "reasoning",
        "thinking",
        "verbosity",
        "structured_outputs",
        "modalities",
        "prediction",
        "metadata",
        "provider",
        "plugins",
        "transforms",
        "route",
        "service_tier",
        "web_search_options",
        "cache_control",
        "max_tool_calls",
        "stop_server_tools_when",
        "logit_bias",
        "top_a",
        "safeguards",
        "context_management",
        "betas",
        "anthropic_beta",
        "anthropic_version",
    }
)


def _nvidia_system_text(system: Any) -> str:
    """Flatten an Anthropic ``system`` field (str | block list) to text."""
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        parts: list[str] = []
        for b in system:
            if isinstance(b, dict):
                t = b.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
            elif isinstance(b, str) and b:
                parts.append(b)
        return "\n".join(parts)
    return str(system)


def _apply_nvidia_compat(body: dict[str, Any]) -> dict[str, Any]:
    from .reasoning import _normalize_effort  # local: reasoning imports base
    """Fold Anthropic/OpenRouter-only fields into NVIDIA-supported ones.

    - Top-level ``system`` (str or Anthropic block list) becomes a
      leading ``role:"system"`` message. NVIDIA's chat endpoint has no
      top-level ``system`` parameter and 400s when it sees one.
    - ``output_config.format`` (JSON-schema structured output) becomes
      OpenAI ``response_format=json_schema``; ``output_config.effort``
      becomes ``reasoning_effort``. The hints pass in
      ``prepare_chat_body`` already consumes effort for chat bodies,
      but a bare Anthropic ``output_config`` with no other reasoning
      hints reaches here unfolded, so handle it directly.
    - Anything in ``_NV_NEVER_FORWARD`` is dropped. Supported fields
      (``reasoning_effort``, ``response_format``, ``chat_template_kwargs``,
      sampling params, tools) are preserved untouched.
    """
    system_text = _nvidia_system_text(body.pop("system", None))
    if system_text.strip():
        msgs = body.get("messages")
        if not isinstance(msgs, list):
            msgs = []
            body["messages"] = msgs
        # _inject_system_override_* runs later and consolidates leading
        # system messages, so prepend is safe here.
        msgs.insert(0, {"role": "system", "content": system_text})

    oc = body.get("output_config")
    if isinstance(oc, dict):
        fmt = oc.get("format")
        if isinstance(fmt, dict) and "response_format" not in body:
            body["response_format"] = {"type": "json_schema", "json_schema": fmt}
        effort = oc.get("effort")
        if effort and "reasoning_effort" not in body and "reasoning" not in body:
            e = _normalize_effort(effort)
            if e and e != "none":
                body["reasoning_effort"] = e

    # NVIDIA's deserializer is strict about tool shapes (live 400s
    # 2026-12-16, qwen/qwen4-35b-a3b): a typed/server tool forwarded
    # without function.name -> "missing field `name`", and tools=[]
    # -> "tools array cannot be empty; omit the field entirely".
    # Keep only callable function tools; drop the rest.
    tools = body.get("tools")
    if isinstance(tools, list):
        kept = []
        for t in tools:
            if not isinstance(t, dict):
                continue
            fn = t.get("function") if isinstance(t.get("function"), dict) else None
            if fn is None and t.get("name"):
                fn = {"name": t["name"]}
                if t.get("description") is not None:
                    fn["description"] = t["description"]
                fn["parameters"] = (
                    t.get("parameters") or t.get("input_schema")
                    or {"type": "object", "properties": {}}
                )
                t = {"type": "function", "function": fn}
            if fn and isinstance(fn.get("name"), str) and fn["name"].strip():
                fn.pop("_anthropic_cache_control", None)
                kept.append(t)
        if kept:
            body["tools"] = kept
        else:
            body.pop("tools", None)
            body.pop("tool_choice", None)
            body.pop("parallel_tool_calls", None)
    elif "tools" in body:
        body.pop("tools", None)
        body.pop("tool_choice", None)
        body.pop("parallel_tool_calls", None)

    # tool_choice naming a tool we dropped (or no tools at all) 400s too.
    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        names = {
            t["function"]["name"] for t in body.get("tools") or []
            if isinstance(t, dict) and isinstance(t.get("function"), dict)
        }
        tc_name = (tc.get("function") or {}).get("name") if isinstance(tc.get("function"), dict) else None
        if tc.get("type") == "function" and tc_name not in names:
            body["tool_choice"] = "auto" if names else None
            if body["tool_choice"] is None:
                body.pop("tool_choice", None)

    # History tool_calls with a missing/empty function.name hit the
    # same deserializer error; drop those calls, keep the text.
    msgs = body.get("messages")
    if isinstance(msgs, list):
        for m in msgs:
            if not isinstance(m, dict) or not isinstance(m.get("tool_calls"), list):
                continue
            valid = [
                c for c in m["tool_calls"]
                if isinstance(c, dict)
                and isinstance(c.get("function"), dict)
                and isinstance(c["function"].get("name"), str)
                and c["function"]["name"].strip()
            ]
            if valid:
                m["tool_calls"] = valid
            else:
                m.pop("tool_calls", None)
                if not m.get("content"):
                    m["content"] = ""

    # NVIDIA streams carry no usage chunk unless asked (tokens showed
    # IN — / OUT — on every success); OpenRouter included it by default.
    if body.get("stream"):
        so = body.get("stream_options")
        so = dict(so) if isinstance(so, dict) else {}
        so["include_usage"] = True
        body["stream_options"] = so

    for k in list(body.keys()):
        if k in _NV_NEVER_FORWARD and k != "system":
            body.pop(k, None)
    # Enforce the allowlist last: drop any remaining unknown top-level
    # key NVIDIA would reject. Keep ``_STRIP_AFTER_NORMALIZE`` handling
    # in _sanitize_body; this is the NVIDIA-only strict pass.
    for k in list(body.keys()):
        if k not in NVIDIA_SUPPORTED_PARAMS:
            body.pop(k, None)
    return body


def _is_nvidia(provider: str | None = None) -> bool:
    # Retained name for existing callers/tests. Semantics is now the
    # registry's strict_param_compat flag: True only for NVIDIA. Kilo is
    # OpenAI-compatible (needs translation) but tolerant — it must NOT
    # receive NVIDIA's strict param-stripping pass. *provider* is the
    # request's effective (possibly routed) provider; None = active.
    return provider_strict_param_compat(provider)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Message-level reasoning deduplication
# ---------------------------------------------------------------------------

# Per (provider, model) cache of the working reasoning mode.  Once a provider
#+model rejects duplicate `reasoning`/`reasoning_content`, later requests
# start in strip mode with no wasted round trip.
_REASONING_MODE_CACHE: dict[tuple[str, str], str] = {}
_REASONING_MODE_CACHE_MAX = 256


def _resolve_reasoning_mode(
    model: str, override: str | None = None, provider: str | None = None
) -> str:
    """Resolve the reasoning normalization mode.

    Precedence: per-(provider,model) cache > explicit override > env default
    (ATLAS_REASONING_MODE, default "dedupe"). *provider* is the
    request's effective (possibly routed) provider; None = active.
    """
    cache_key = (provider or get_provider(), model)
    if cache_key in _REASONING_MODE_CACHE:
        return _REASONING_MODE_CACHE[cache_key]
    if override:
        return override
    return REASONING_MODE


def _cache_reasoning_mode(model: str, mode: str,
                          provider: str | None = None) -> None:
    """Remember that (provider, model) works with *mode*."""
    if len(_REASONING_MODE_CACHE) >= _REASONING_MODE_CACHE_MAX:
        _REASONING_MODE_CACHE.clear()
    _REASONING_MODE_CACHE[(provider or get_provider(), model)] = mode


def note_reasoning_rejected(model: str, provider: str | None = None) -> None:
    """Public entry point for routes: upstream rejected duplicate
    reasoning fields for *model*, so strip them from now on.

    Capped (cache clears at the bound rather than growing unbounded on
    attacker-influenced model names) and logged on first learn — the old
    private mutation was silent and permanent until restart.
    """
    key = (provider or get_provider(), model)
    if _REASONING_MODE_CACHE.get(key) != "strip":
        log.warning(
            "reasoning_content rejected for model %s — switching to strip mode for this model",
            model,
        )
    _cache_reasoning_mode(model, "strip", provider=provider)


def _normalize_message_reasoning(
    messages: list[dict], mode: str = "dedupe"
) -> list[dict]:
    """Normalize message-level reasoning / reasoning_content duplicates.

    Claude Code emits assistant messages with both `reasoning` and
    `reasoning_content` (identical strings). Some providers alias them to the
    same serde field and HTTP 400 with "duplicate field reasoning_content".

    mode:
      - dedupe: if both present, keep `reasoning` (non-empty preferred),
        drop `reasoning_content`
      - strip: drop both from assistant messages
      - passthrough: leave messages untouched

    Returns a NEW list of shallow-copied dicts: the caller's message
    dicts are never mutated, so concurrent requests sharing a parsed
    body object cannot corrupt each other's reasoning fields.
    """
    if mode == "passthrough" or not isinstance(messages, list):
        return messages
    out: list[dict] = []
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            out.append(m)
            continue
        m = dict(m)
        has_reasoning = "reasoning" in m
        has_reasoning_content = "reasoning_content" in m
        if has_reasoning or has_reasoning_content:
            if mode == "strip":
                m.pop("reasoning", None)
                m.pop("reasoning_content", None)
            elif mode == "dedupe" and has_reasoning and has_reasoning_content:
                if m.get("reasoning"):
                    m.pop("reasoning_content", None)
                else:
                    m.pop("reasoning", None)
        out.append(m)
    return out


def _sanitize_body(body: dict[str, Any], *, target: str) -> dict[str, Any]:
    """Drop keys that are known to cause provider 400s after we have
    normalized the ones we understand.  Keep everything in _SAFE_FORWARD
    and any other key that looks like a simple scalar/plugin option.
    """
    # Always remove the aliases we have already consumed
    for k in list(body.keys()):
        if k in _STRIP_AFTER_NORMALIZE:
            body.pop(k, None)
    return body


def _apply_max_tokens_alias(body: dict[str, Any], *, prefer_completion: bool = False) -> None:
    """Unify max_tokens / max_completion_tokens."""
    mt = body.get("max_tokens")
    mct = body.get("max_completion_tokens")
    if prefer_completion:
        if mct is None and mt is not None:
            body["max_completion_tokens"] = mt
        # leave both; OpenRouter accepts either
    else:
        if mt is None and mct is not None:
            body["max_tokens"] = mct


