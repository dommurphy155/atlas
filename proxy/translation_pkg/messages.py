"""Message-list conversion (Anthropic <-> OpenAI)."""
from __future__ import annotations

from .base import *  # noqa: F401,F403
from .reasoning import _stringify_args, split_leading_think, split_unclosed_think_final

# ---------------------------------------------------------------------------
# Message conversion
# ---------------------------------------------------------------------------


def _anthropic_assistant_to_openai(content: list) -> dict:
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    thinking_parts: list[str] = []
    # Preserve cache_control on text blocks for round-trip back to
    # Anthropic format. OpenAI chat/completions doesn't support it
    # natively; we stash it on a private key.
    cache_controls: list[dict[str, Any]] = []
    # Preserve signature-bearing thinking blocks for later round-trip
    # by stuffing them into a private key that most OpenAI clients ignore.
    raw_thinking_blocks: list[dict] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_parts.append(block.get("text", ""))
            cc = block.get("cache_control")
            if cc:
                cache_controls.append(cc)
        elif btype == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": _stringify_args(block.get("input", {})),
                    },
                }
            )
            if "cache_control" in block:
                cache_controls.append(block["cache_control"])
        elif btype == "thinking":
            t = block.get("thinking") or block.get("text") or ""
            if t:
                thinking_parts.append(t)
            raw_thinking_blocks.append(block)
        elif btype == "redacted_thinking":
            thinking_parts.append(block.get("data") or "[redacted_thinking]")
            raw_thinking_blocks.append(block)
        elif btype in ("server_tool_use", "mcp_tool_use"):
            # Best-effort: treat as ordinary tool call
            tool_calls.append(
                {
                    "id": block.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {
                        "name": block.get("name", btype),
                        "arguments": _stringify_args(block.get("input", {})),
                    },
                }
            )
            if "cache_control" in block:
                cache_controls.append(block["cache_control"])
    oai: dict[str, Any] = {
        "role": "assistant",
        "content": "\n".join(text_parts) or None,
    }
    if tool_calls:
        oai["tool_calls"] = tool_calls
    if thinking_parts:
        oai["reasoning_content"] = "\n".join(thinking_parts)
    if raw_thinking_blocks:
        # Non-standard but harmless; allows later Anthropic round-trip
        oai["_anthropic_thinking_blocks"] = raw_thinking_blocks
    if cache_controls:
        oai["_anthropic_cache_control"] = cache_controls
    return oai


def _anthropic_tool_result_to_openai(block: dict, tool_image_parts: list[dict[str, Any]]) -> dict[str, Any]:
    c = block.get("content", "")

    # A tool result may contain text plus multimodal output.
    # Keep ordinary tool output in role=tool, but move images
    # into a standard OpenAI-compatible user image message.
    if isinstance(c, list):
        tool_text_parts: list[str] = []

        for item in c:
            if not isinstance(item, dict):
                if item is not None:
                    tool_text_parts.append(str(item))
                continue

            item_type = item.get("type")

            if item_type == "text":
                text = item.get("text", "")
                if text:
                    tool_text_parts.append(str(text))

            elif item_type in ("input_image", "image_url", "image"):
                part = _anthropic_image_part(item)
                if part is not None:
                    tool_image_parts.append(part)

            else:
                # Preserve unknown tool-result blocks as text
                # instead of silently dropping them.
                tool_text_parts.append(_stringify_args(item))

        if tool_text_parts:
            c = "\n".join(tool_text_parts)
        else:
            # The image itself is emitted separately below.
            # Do not send an invalid image-bearing role=tool
            # content array upstream.
            c = "[image output attached]" if tool_image_parts else ""

    elif isinstance(c, dict):
        # Be tolerant of a single non-list multimodal block.
        item_type = c.get("type")

        if item_type in ("input_image", "image_url", "image"):
            part = _anthropic_image_part(c)
            if part is not None:
                tool_image_parts.append(part)
            c = "[image output attached]"

        else:
            c = _stringify_args(c)

    elif not isinstance(c, str):
        c = _stringify_args(c)

    tr: dict[str, Any] = {
        "role": "tool",
        "tool_call_id": (
            block.get("tool_use_id")
            or block.get("id")
            or ""
        ),
        "content": c,
    }

    if block.get("is_error"):
        if isinstance(tr["content"], str):
            tr["content"] = f"[error] {tr['content']}"

    if "cache_control" in block:
        tr["_anthropic_cache_control"] = block["cache_control"]

    return tr


def _anthropic_image_part(block: dict) -> dict[str, Any] | None:
    """One Anthropic/OpenAI image block -> one OpenAI image_url part (or None)."""
    btype = block.get("type")
    if btype == "image":
        src = block.get("source") or {}
        if src.get("type") == "base64":
            data = src.get("data", "")
            if data:
                return {"type": "image_url", "image_url": {"url": f"data:{src.get('media_type', 'image/png')};base64,{data}"}}
        elif src.get("type") == "url":
            url = src.get("url", "")
            if url:
                return {"type": "image_url", "image_url": {"url": url}}
        return None
    if btype == "input_image":
        image_url = block.get("image_url", "")
        if image_url:
            part: dict[str, Any] = {"type": "image_url", "image_url": {"url": image_url}}
            if block.get("detail"):
                part["image_url"]["detail"] = block["detail"]
            return part
        return None
    if btype == "image_url":
        obj = block.get("image_url")
        if isinstance(obj, dict):
            if obj.get("url"):
                return {"type": "image_url", "image_url": dict(obj)}
        elif isinstance(obj, str) and obj:
            return {"type": "image_url", "image_url": {"url": obj}}
        return None
    return None



def _anthropic_user_to_openai(content: list) -> list[dict]:
    """One Anthropic user message (list content) -> OpenAI messages.

    Tool results stay in role=tool; tool-result images are promoted to a
    separate multimodal user message (OpenAI-compatible providers expect
    image_url parts on user messages, not inside role=tool).
    """
    _out: list[dict] = []
    text_parts: list[str] = []
    hook_parts: list[str] = []
    tool_results: list[dict[str, Any]] = []
    image_parts: list[dict[str, Any]] = []
    other_parts: list[Any] = []
    user_cache_controls: list[dict[str, Any]] = []
    tool_image_parts: list[dict[str, Any]] = []

    for block in content:
        if not isinstance(block, dict):
            if block is not None:
                text_parts.append(str(block))
            continue
        btype = block.get("type")
        if btype == "text":
            text = block.get("text", "")
            # Claude Code hook additionalContext arrives as a
            # system-reminder block buried among env/skills reminders.
            # Upstream models treat that wrapper as untrusted scaffolding
            # and ignore it. Unwrap it and move it next to the prompt
            # (appended after the other text parts below).
            marker = "UserPromptSubmit hook additional context:"
            if marker in text:
                inner = text.split(marker, 1)[1]
                inner = inner.replace("</system-reminder>", "").strip()
                if inner:
                    hook_parts.append(inner)
            else:
                text_parts.append(text)
            cc = block.get("cache_control")
            if cc:
                user_cache_controls.append(cc)
        elif btype == "tool_result":
            tool_results.append(_anthropic_tool_result_to_openai(block, tool_image_parts))
        elif btype in ("image", "input_image", "image_url"):
            part = _anthropic_image_part(block)
            if part is not None:
                image_parts.append(part)
        else:
            other_parts.append(block)

    _out.extend(tool_results)
    if tool_image_parts:
        _out.append({"role": "user", "content": tool_image_parts})
    if hook_parts:
        text_parts = text_parts + hook_parts
    if text_parts or image_parts or other_parts:
        if image_parts or other_parts:
            content_list: list[Any] = [{"type": "text", "text": t} for t in text_parts] + image_parts
            for ob in other_parts:
                if isinstance(ob, dict) and ob.get("type") == "text":
                    content_list.append(ob)
                else:
                    content_list.append({"type": "text", "text": _stringify_args(ob)})
            user_msg: dict[str, Any] = {"role": "user", "content": content_list}
            if user_cache_controls:
                user_msg["_anthropic_cache_control"] = user_cache_controls
            _out.append(user_msg)
        else:
            user_msg2: dict[str, Any] = {"role": "user", "content": "\n".join(text_parts)}
            if user_cache_controls:
                user_msg2["_anthropic_cache_control"] = user_cache_controls
            _out.append(user_msg2)
    return _out


def anthropic_messages_to_openai(
    messages: list[dict],
    system: Any = None,
) -> list[dict]:
    """Best-effort Anthropic messages (+ system) → OpenAI chat messages."""
    out: list[dict] = []
    if system:
        if isinstance(system, list):
            text = "\n".join(
                b.get("text", "") if isinstance(b, dict) else str(b) for b in system
            )
        else:
            text = str(system)
        if text.strip():
            out.append({"role": "system", "content": text})

    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        content = msg.get("content")
        if role == "assistant" and isinstance(content, list):
            out.append(_anthropic_assistant_to_openai(content))
            continue
        if role == "user" and isinstance(content, list):
            out.extend(_anthropic_user_to_openai(content))
            continue
        # Fallback: flatten list content to string
        if isinstance(content, list):
            texts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            content = "\n".join(texts) if texts else _stringify_args(content)
        out.append({"role": role, "content": content})
    return out



def _openai_system_part(msg: dict, system_parts: list[str], system_cache_controls: list[dict[str, Any]]) -> None:
    """Fold one system/developer message into the system accumulators."""
    content = msg.get("content")
    if isinstance(content, str):
        system_parts.append(content)
    elif isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text":
                system_parts.append(b.get("text", ""))
                if "cache_control" in b:
                    system_cache_controls.append(b["cache_control"])
            elif isinstance(b, str):
                system_parts.append(b)
    # Also pick up cache_control stashed from a prior Anthropic→OpenAI round-trip
    cc = msg.get("_anthropic_cache_control")
    if isinstance(cc, list):
        system_cache_controls.extend(cc)


def _openai_assistant_to_anthropic(msg: dict, content: Any) -> dict:
    """One OpenAI assistant message -> one Anthropic assistant message."""
    blocks: list[dict] = []
    # Prefer preserved Anthropic thinking blocks when present
    preserved = msg.get("_anthropic_thinking_blocks")
    if isinstance(preserved, list) and preserved:
        for pb in preserved:
            if isinstance(pb, dict):
                blocks.append(pb)
    else:
        rc = msg.get("reasoning_content") or msg.get("reasoning")
        if rc:
            blocks.append({"type": "thinking", "thinking": str(rc)})
        for rd in msg.get("reasoning_details") or []:
            if isinstance(rd, dict) and rd.get("text"):
                blocks.append({"type": "thinking", "thinking": rd["text"]})
            elif isinstance(rd, str):
                blocks.append({"type": "thinking", "thinking": rd})

    if content:
        if isinstance(content, str):
            inline_thinking, visible = split_leading_think(content)
            if inline_thinking and not visible and not msg.get("tool_calls"):
                inline_thinking, visible = split_unclosed_think_final(inline_thinking)
            if inline_thinking:
                blocks.append({"type": "thinking", "thinking": inline_thinking})
            if visible:
                blocks.append({"type": "text", "text": visible})
        elif isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "text":
                    blocks.append(
                        {"type": "text", "text": b.get("text", "")}
                    )
                elif isinstance(b, dict):
                    blocks.append(b)
                else:
                    blocks.append({"type": "text", "text": str(b)})
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        args = fn.get("arguments", "{}")
        if isinstance(args, str):
            try:
                args = loads(args)
            except Exception:
                args = {"raw": args}
        tblock: dict[str, Any] = {
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
            "name": fn.get("name", ""),
            "input": args if isinstance(args, dict) else {"raw": args},
        }
        if "_anthropic_cache_control" in fn:
            tblock["cache_control"] = fn["_anthropic_cache_control"]
        blocks.append(tblock)
    # Re-emit cache_control on text blocks from round-trip private key
    cc_list = msg.get("_anthropic_cache_control")
    if isinstance(cc_list, list) and cc_list:
        cc_idx = 0
        for blk in blocks:
            if isinstance(blk, dict) and blk.get("type") == "text" and cc_idx < len(cc_list):
                blk["cache_control"] = cc_list[cc_idx]
                cc_idx += 1
    return {"role": "assistant", "content": blocks or (content or "")}


def _openai_tool_run_to_anthropic(messages: list[dict], i: int) -> tuple[dict, int]:
    """Consecutive OpenAI tool messages -> one Anthropic user tool_result msg."""
    blocks: list[dict] = []
    n = len(messages)
    while i < n and isinstance(messages[i], dict) and messages[i].get("role") == "tool":
        m = messages[i]
        c = m.get("content")
        if not isinstance(c, (str, list)):
            c = _stringify_args(c)
        tr: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": m.get("tool_call_id") or "",
            "content": c,
        }
        if isinstance(c, str) and c.startswith("[error]"):
            tr["is_error"] = True
            tr["content"] = c[len("[error]"):].strip()
        cc = m.get("_anthropic_cache_control")
        if cc is not None:
            tr["cache_control"] = cc[0] if isinstance(cc, list) and cc else cc
        blocks.append(tr)
        i += 1
    return {"role": "user", "content": blocks}, i


def _openai_user_content_to_anthropic(msg: dict, content: Any) -> dict:
    """One OpenAI user/function message -> Anthropic message."""
    role = msg.get("role")
    if isinstance(content, list):
        anthro_blocks: list[dict] = []
        for part in content:
            if not isinstance(part, dict):
                anthro_blocks.append({"type": "text", "text": str(part)})
                continue
            ptype = part.get("type")
            if ptype == "text":
                anthro_blocks.append({"type": "text", "text": part.get("text", "")})
            elif ptype == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                if url.startswith("data:"):
                    try:
                        header, b64 = url.split(",", 1)
                        media = header.split(";")[0].split(":")[1]
                        anthro_blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": b64}})
                    except Exception:  # noqa: BLE001 — malformed data URI falls back to text
                        anthro_blocks.append({"type": "text", "text": url})
                else:
                    anthro_blocks.append({"type": "image", "source": {"type": "url", "url": url}})
            else:
                anthro_blocks.append(part)
        cc_list = msg.get("_anthropic_cache_control")
        if isinstance(cc_list, list) and cc_list:
            cc_idx = 0
            for blk in anthro_blocks:
                if isinstance(blk, dict) and blk.get("type") == "text" and cc_idx < len(cc_list):
                    blk["cache_control"] = cc_list[cc_idx]
                    cc_idx += 1
        return {"role": role or "user", "content": anthro_blocks}
    user_out: dict[str, Any] = {"role": role or "user", "content": content or ""}
    cc_list = msg.get("_anthropic_cache_control")
    if isinstance(cc_list, list) and cc_list and content:
        user_out["content"] = [{"type": "text", "text": content, "cache_control": cc_list[0]}]
    return user_out


def openai_messages_to_anthropic(
    messages: list[dict],
) -> tuple[list[dict], Optional[str]]:
    """OpenAI chat messages → Anthropic messages + optional system string."""
    system_parts: list[str] = []
    system_cache_controls: list[dict[str, Any]] = []
    out: list[dict] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        if not isinstance(msg, dict):
            i += 1
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "system" or role == "developer":
            _openai_system_part(msg, system_parts, system_cache_controls)
            i += 1
            continue
        if role == "assistant":
            out.append(_openai_assistant_to_anthropic(msg, content))
            i += 1
            continue
        if role == "tool":
            tool_msg, i = _openai_tool_run_to_anthropic(messages, i)
            out.append(tool_msg)
            continue
        out.append(_openai_user_content_to_anthropic(msg, content))
        i += 1

    if system_parts and system_cache_controls:
        system: Any = [
            {"type": "text", "text": part, "cache_control": system_cache_controls[idx]}
            if idx < len(system_cache_controls)
            else {"type": "text", "text": part}
            for idx, part in enumerate(system_parts)
        ]
    elif system_parts:
        system = "\n".join(system_parts)
    else:
        system = None
    return out, system


_HOOK_CONTEXT_MARKER = "UserPromptSubmit hook additional context:"

# Codex delivers UserPromptSubmit additionalContext as a developer-role
# message whose content is the hook text itself (no Claude-style marker).
# The Responses adapter converts developer -> system, then structural
# filtering drops mid-conversation system messages, so the context never
# reaches the model. Recognise the vault hook's own openings and unwrap
# those messages to plain user text, same as the Claude path.
_VAULT_HOOK_OPENINGS = (
    "STOP \u2014 PRIOR VAULT RECORD",
    "PRIOR VAULT RECORD",
    "Vault match (standing instruction):",
    "Vault check (standing instruction):",
    "Vault judgement (standing instruction):",
    "Context from Dominic own Obsidian vault",
    "Context from Dominic's Obsidian vault",
)


def _extract_hook_context(text: str) -> str | None:
    if _HOOK_CONTEXT_MARKER in text:
        inner = text.split(_HOOK_CONTEXT_MARKER, 1)[1]
        return inner.replace("[escaped: /system-reminder>", "").strip() or None
    stripped = text.strip()
    for opening in _VAULT_HOOK_OPENINGS:
        idx = stripped.find(opening)
        if idx != -1 and idx <= 300:
            return stripped[idx:].strip() or None
    return None


def unwrap_hook_context_blocks(messages: list[dict]) -> list[dict]:
    """Unwrap hook additionalContext (Claude Code + Codex) in messages.

    Claude: system-reminder text block buried among env/skills reminders.
    Codex: developer-role message (converted to system by the Responses
    adapter) carrying the hook text directly. Upstream models ignore that
    scaffolding and structural filtering drops mid-system messages, so
    extract the hook context as plain user text after the prompt.
    """
    out: list[dict] = []
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
            content = msg.get("content")
            texts: list[str] = []
            if isinstance(content, str):
                texts = [content]
            elif isinstance(content, list):
                texts = [str(b.get("text", "")) for b in content if isinstance(b, dict)]
            hook_blocks = []
            for text in texts:
                inner = _extract_hook_context(text)
                if inner:
                    hook_blocks.append({"type": "text", "text": inner})
            if hook_blocks:
                # Plain string: chat-completions upstreams may ignore
                # Anthropic-style text-block lists on user messages.
                out.append({"role": "user", "content": "\n\n".join(
                    b["text"] for b in hook_blocks)})
                continue
        if not isinstance(msg, dict) or msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            out.append(msg)
            continue
        blocks = msg["content"]
        if not any(isinstance(b, dict) and _HOOK_CONTEXT_MARKER in str(b.get("text", "")) for b in blocks):
            out.append(msg)
            continue
        kept: list[Any] = []
        hook_blocks: list[dict] = []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text" and _HOOK_CONTEXT_MARKER in str(b.get("text", "")):
                inner = str(b["text"]).split(_HOOK_CONTEXT_MARKER, 1)[1]
                inner = inner.replace("</system-reminder>", "").strip()
                if inner:
                    hook_blocks.append({"type": "text", "text": inner})
            else:
                kept.append(b)
        out.append({**msg, "content": kept + hook_blocks})
    return out
