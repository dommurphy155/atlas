"""Reasoning/thinking normalization: effort parsing, hint collection, emission."""
from __future__ import annotations

from .base import *  # noqa: F401,F403

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _stringify_args(args: Any) -> str:
    if isinstance(args, str):
        return args
    try:
        import orjson

        return orjson.dumps(args).decode()
    except Exception:
        return str(args)


def split_leading_think(text: Any) -> tuple[str, str]:
    """Split a leading inline ``<think>...</think>`` block from content.

    Some OpenAI-compatible upstreams (MiniMax via Dahl) put reasoning in
    ``message.content`` instead of ``reasoning_content``. Only a leading
    block is treated as reasoning; later literal tags in an answer/code
    sample are preserved. An unclosed leading block is all reasoning.
    Returns ``(thinking, visible_text)``.
    """
    if not isinstance(text, str):
        return "", ""
    stripped = text.lstrip()
    if not stripped.startswith("<think>"):
        return "", text
    rest = stripped[len("<think>"):]
    end = rest.find("</think>")
    if end < 0:
        return rest, ""
    return rest[:end], rest[end + len("</think>"):].lstrip("\r\n")


def split_unclosed_think_final(thinking: str) -> tuple[str, str]:
    """Recover a final answer trapped in an unclosed think block.

    MiniMax often writes reasoning, a blank-line break, then the complete
    final answer, and stops without ``</think>``. Promote the section
    after the last triple newline to visible text; if there is no such
    break, promote the whole block rather than returning no output.
    """
    idx = thinking.rfind("\n\n\n")
    if idx >= 0:
        final = thinking[idx + 3:].strip()
        if final:
            return thinking[:idx].rstrip(), final
    return "", thinking.strip()


def _normalize_effort(value: Any) -> Optional[str]:
    """Map any effort-like value to a canonical OpenRouter effort string."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # Numeric budgets sometimes arrive as effort; treat large numbers as high.
        if value <= 0:
            return "none"
        if value < 1024:
            return "low"
        if value < 8192:
            return "medium"
        if value < 32768:
            return "high"
        return "xhigh"
    s = str(value).strip().lower()
    if not s:
        return None
    if s in _EFFORT_VALUES:
        return s
    if s in _EFFORT_ALIASES:
        return _EFFORT_ALIASES[s]
    # Unknown effort string — log a warning so the silent fallback to "medium"
    # is visible, then clamp to a safe default rather than passing through
    # something OpenRouter may reject.
    log.warning("Unknown reasoning_effort value %r — defaulting to 'medium'", s)
    return "medium"


def _extract_budget(obj: Any) -> Optional[int]:
    """Pull a positive integer token budget from assorted shapes."""
    if obj is None:
        return None
    if isinstance(obj, (int, float)) and obj > 0:
        return int(obj)
    if isinstance(obj, dict):
        for key in (
            "budget_tokens",
            "max_tokens",
            "thinking_budget",
            "reasoning_budget",
            "tokens",
            "budget",
        ):
            v = obj.get(key)
            if isinstance(v, (int, float)) and v > 0:
                return int(v)
    return None


def _is_anthropic_content_list(content: Any) -> bool:
    if not isinstance(content, list) or not content:
        return False
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype in _ANTHROPIC_BLOCK_TYPES and btype != "text":
            return True
        # Anthropic image / tool_result without explicit type still detectable
        if "tool_use_id" in block or "input_schema" in block:
            return True
        if isinstance(block.get("source"), dict) and block["source"].get("type") in (
            "base64",
            "url",
        ):
            return True
    return False


def _messages_have_tool_images(messages: list[Any]) -> bool:
    """Detect Codex/OpenAI tool results containing image payloads."""
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            continue

        content = msg.get("content")
        if not isinstance(content, list):
            continue

        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("input_image", "image_url", "image"):
                return True

    return False


def _normalize_openai_tool_images(messages: list[Any]) -> list[Any]:
    """Promote images from OpenAI/Codex tool results into user vision input."""
    out: list[Any] = []

    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "tool":
            out.append(msg)
            continue

        content = msg.get("content")

        if not isinstance(content, list):
            out.append(msg)
            continue

        text_parts: list[str] = []
        image_parts: list[dict[str, Any]] = []

        for item in content:
            if not isinstance(item, dict):
                text_parts.append(_stringify_args(item))
                continue

            item_type = item.get("type")

            if item_type == "input_image":
                url = item.get("image_url", "")
                if url:
                    image_part: dict[str, Any] = {
                        "type": "image_url",
                        "image_url": {"url": url},
                    }
                    if item.get("detail"):
                        image_part["image_url"]["detail"] = item["detail"]
                    image_parts.append(image_part)
                continue

            if item_type == "image_url":
                image_url = item.get("image_url")
                if isinstance(image_url, dict):
                    url = image_url.get("url", "")
                    if url:
                        image_parts.append({
                            "type": "image_url",
                            "image_url": dict(image_url),
                        })
                elif isinstance(image_url, str) and image_url:
                    image_parts.append({
                        "type": "image_url",
                        "image_url": {"url": image_url},
                    })
                continue

            if item_type == "image":
                source = item.get("source")
                if isinstance(source, dict):
                    source_type = source.get("type")

                    if source_type == "base64":
                        media_type = source.get("media_type", "image/jpeg")
                        data = source.get("data", "")
                        if data:
                            image_parts.append({
                                "type": "image_url",
                                "image_url": {
                                    "url": f"data:{media_type};base64,{data}"
                                },
                            })
                        continue

                    if source_type == "url":
                        url = source.get("url", "")
                        if url:
                            image_parts.append({
                                "type": "image_url",
                                "image_url": {"url": url},
                            })
                        continue

            text_parts.append(_stringify_args(item))

        # Preserve the tool result for the function/tool-call protocol.
        tool_msg = dict(msg)

        if text_parts:
            tool_msg["content"] = "\n".join(text_parts)
        elif image_parts:
            tool_msg["content"] = "[image output attached]"
        else:
            tool_msg["content"] = ""

        out.append(tool_msg)

        # Chat Completions vision input belongs on a user message.
        if image_parts:
            out.append({
                "role": "user",
                "content": image_parts,
            })

    return out


def _messages_look_anthropic(messages: list[Any]) -> bool:
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if _is_anthropic_content_list(content):
            return True
        # Anthropic never uses role "tool"; presence of tool_use blocks already caught.
    return False


def _messages_look_openai_tools(messages: list[Any]) -> bool:
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool":
            return True
        if "tool_calls" in msg:
            return True
    return False


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Reasoning / thinking normalization (core of the 10/10 fix)
# ---------------------------------------------------------------------------

def _collect_reasoning_hints(body: dict[str, Any]) -> dict[str, Any]:
    """Gather every known reasoning/thinking alias into a single internal form.

    Returns a dict that may contain:
      mode: "none" | "effort" | "budget" | "adaptive"
      effort: str
      budget_tokens: int
      exclude: bool
      display: str (Anthropic)
    """
    hints: dict[str, Any] = {}

    # 1. Explicit reasoning object (OpenRouter / OpenAI style)
    reasoning = body.get("reasoning")
    if isinstance(reasoning, dict):
        if "effort" in reasoning:
            e = _normalize_effort(reasoning["effort"])
            if e:
                hints["effort"] = e
                hints["mode"] = "effort" if e != "none" else "none"
        if "max_tokens" in reasoning:
            b = _extract_budget(reasoning)
            if b:
                hints["budget_tokens"] = b
                hints.setdefault("mode", "budget")
        if reasoning.get("exclude") is True or reasoning.get("exclude") == "true":
            hints["exclude"] = True
        if reasoning.get("enabled") is False:
            hints["mode"] = "none"
        elif reasoning.get("enabled") is True and "mode" not in hints:
            hints["mode"] = "adaptive"

    # 2. Top-level reasoning_effort (OpenAI / OpenRouter shorthand)
    if "reasoning_effort" in body:
        e = _normalize_effort(body["reasoning_effort"])
        if e:
            hints["effort"] = e
            hints["mode"] = "effort" if e != "none" else "none"

    # 3. Anthropic thinking object
    thinking = body.get("thinking")
    if isinstance(thinking, dict):
        ttype = thinking.get("type")
        if ttype == "disabled":
            hints["mode"] = "none"
        elif ttype == "enabled":
            b = _extract_budget(thinking)
            if b:
                hints["budget_tokens"] = max(b, 1024)  # Anthropic minimum
                hints["mode"] = "budget"
            else:
                hints["mode"] = "adaptive"
        elif ttype == "adaptive":
            hints["mode"] = "adaptive"
        if "display" in thinking:
            hints["display"] = thinking["display"]
    elif isinstance(thinking, bool):
        hints["mode"] = "adaptive" if thinking else "none"
    elif isinstance(thinking, str):
        t = thinking.lower()
        if t in ("enabled", "on", "true"):
            hints["mode"] = "adaptive"
        elif t in ("disabled", "off", "false", "none"):
            hints["mode"] = "none"

    # 4. Top-level budget aliases
    for key in ("budget_tokens", "thinking_budget", "reasoning_budget"):
        if key in body:
            b = _extract_budget(body[key])
            if b:
                hints["budget_tokens"] = max(b, 1024)
                hints.setdefault("mode", "budget")

    # 5. include_reasoning (deprecated OpenRouter alias → exclude=False)
    if body.get("include_reasoning") is True:
        hints["exclude"] = False
    elif body.get("include_reasoning") is False:
        hints["exclude"] = True

    # 6. verbosity → effort mapping for Anthropic (OpenRouter documents this)
    verbosity = body.get("verbosity")
    if verbosity and "effort" not in hints:
        e = _normalize_effort(verbosity)
        if e and e != "none":
            hints["effort"] = e
            hints.setdefault("mode", "effort")

    # 7. output_config.effort (already Anthropic-shaped)
    oc = body.get("output_config")
    if isinstance(oc, dict) and "effort" in oc and "effort" not in hints:
        e = _normalize_effort(oc["effort"])
        if e:
            hints["effort"] = e
            hints.setdefault("mode", "effort")

    return hints


def _emit_reasoning_for_openai_chat(hints: dict[str, Any]) -> tuple[Optional[dict], Optional[str]]:
    """Produce (reasoning object, reasoning_effort shorthand) for chat path."""
    if not hints or hints.get("mode") == "none":
        # Explicitly disable when requested
        if hints.get("mode") == "none":
            return {"effort": "none"}, "none"
        return None, None

    reasoning: dict[str, Any] = {}
    effort = hints.get("effort")
    budget = hints.get("budget_tokens")

    if effort:
        reasoning["effort"] = effort
    elif budget:
        reasoning["max_tokens"] = budget
    else:
        # adaptive / enabled without specifics → high effort
        reasoning["effort"] = "high"

    if hints.get("exclude") is True:
        reasoning["exclude"] = True

    # Prefer the shorthand when only effort is present (cleaner for OpenRouter)
    if list(reasoning.keys()) == ["effort"]:
        return reasoning, reasoning["effort"]
    return reasoning, None


def _emit_thinking_for_anthropic(
    hints: dict[str, Any], max_tokens: Optional[int] = None
) -> tuple[Optional[dict], Optional[dict]]:
    """Produce (thinking object, output_config) for Anthropic messages path."""
    if not hints:
        return None, None

    mode = hints.get("mode")
    if mode == "none":
        return {"type": "disabled"}, None

    thinking: dict[str, Any] = {}
    output_config: Optional[dict] = None

    budget = hints.get("budget_tokens")
    effort = hints.get("effort")

    if mode == "budget" and budget:
        # Clamp budget relative to max_tokens when possible
        if max_tokens and budget >= max_tokens:
            budget = max(1024, max_tokens - 1)
        thinking = {"type": "enabled", "budget_tokens": max(budget, 1024)}
    else:
        # Prefer adaptive for modern models; effort goes into output_config
        thinking = {"type": "adaptive"}
        if effort and effort != "none":
            output_config = {"effort": effort}
        elif mode == "adaptive" and not effort:
            pass  # pure adaptive
        else:
            # fallback: if we only had a vague "enabled", use high effort
            output_config = {"effort": effort or "high"}

    if hints.get("display"):
        thinking["display"] = hints["display"]

    return thinking, output_config


# ---------------------------------------------------------------------------
# Context window safety — proactive trimming before upstream 400s
# ---------------------------------------------------------------------------

# Rough char→token ratio for heuristic estimation. Good enough for trimming
# decisions; we don't need precision, just a consistent ordering.
