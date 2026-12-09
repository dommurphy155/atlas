"""Input-token estimation, trimming, private-key stripping."""
from __future__ import annotations

from .base import *  # noqa: F401,F403

# ---------------------------------------------------------------------------
# Context window safety — proactive trimming before upstream 400s
# ---------------------------------------------------------------------------

# Rough char→token ratio for heuristic estimation. Good enough for trimming
# decisions; we don't need precision, just a consistent ordering.
_CHAR_PER_TOKEN = 3.6


def _estimate_tokens(text: Optional[str]) -> int:
    if not text:
        return 0
    return max(1, int(len(text) / _CHAR_PER_TOKEN))


def _message_tokens(msg: Dict[str, Any]) -> int:
    """Estimate token count for a single message, including nested content."""
    total = 0
    content = msg.get("content")
    role = msg.get("role", "")
    total += _estimate_tokens(role)  # role token overhead

    if isinstance(content, str):
        total += _estimate_tokens(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" or "text" in block:
                total += _estimate_tokens(block.get("text", ""))
            if "input" in block and isinstance(block["input"], str):
                total += _estimate_tokens(block["input"])
            if "source" in block and isinstance(block["source"], dict):
                src = block["source"]
                if src.get("type") == "base64" and src.get("data"):
                    # Base64 data — rough estimate (data is ~3/4 of original bytes)
                    total += len(src["data"]) * 3 // 4 // int(_CHAR_PER_TOKEN)
            # Strip thinking from token count if present (internal monologue)
            if btype == "thinking" and block.get("thinking"):
                total += _estimate_tokens(block.get("thinking", ""))
    # Tool calls
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict):
            fn = tc.get("function") or {}
            total += _estimate_tokens(fn.get("name", ""))
            total += _estimate_tokens(fn.get("arguments", ""))
    return total


def _trim_message_content(msg: Dict[str, Any], max_tokens: int) -> Dict[str, Any]:
    """Trim text conservatively without negative slicing.

    Non-text blocks are retained because dropping images or tool blocks can
    change request meaning. Consequently, this helper cannot guarantee that
    a multimodal message fits when non-text blocks alone exceed the budget.
    """
    msg = dict(msg)
    max_tokens = max(0, int(max_tokens))
    content = msg.get("content")

    if isinstance(content, str):
        allowed_chars = max(0, int(max_tokens * _CHAR_PER_TOKEN * 0.9))
        if _estimate_tokens(content) > max_tokens:
            msg["content"] = (
                content[:allowed_chars] + "...[truncated]"
                if allowed_chars > 0 else ""
            )
        return msg

    if isinstance(content, list):
        # Reserve budget for non-text blocks first. These blocks are preserved,
        # even if their estimated cost exceeds the available budget.
        non_text_cost = sum(
            _message_tokens({"content": [block]})
            for block in content
            if not (isinstance(block, dict) and block.get("type") == "text")
        )
        remaining = max(0, max_tokens - non_text_cost)
        new_blocks = []

        # Preserve the latest text first, matching the previous trimming intent.
        for block in reversed(content):
            if not isinstance(block, dict) or block.get("type") != "text":
                new_blocks.append(block)
                continue

            text = block.get("text", "")
            cost = _estimate_tokens(text)
            if cost <= remaining:
                new_blocks.append(block)
                remaining -= cost
            elif remaining > 0:
                allowed_chars = max(
                    0, int(remaining * _CHAR_PER_TOKEN * 0.9)
                )
                if allowed_chars > 0:
                    new_blocks.append({
                        **block,
                        "text": text[:allowed_chars] + "...[truncated]",
                    })
                remaining = 0
            # If no budget remains, omit this text block rather than using a
            # negative slice or adding more text to an already-full message.

        msg["content"] = list(reversed(new_blocks))

    return msg

def _trim_messages(messages: List[Dict], max_tokens: int) -> List[Dict]:
    """Trim oldest user/assistant/tool messages when total tokens exceed max.

    Keeps system/developer messages intact. Truncates individual message
    content as a last resort rather than dropping messages entirely.
    """
    if not messages or max_tokens <= 0:
        return messages

    total = sum(_message_tokens(m) for m in messages)
    if total <= max_tokens:
        return messages

    # Split into protected (system/developer) and trimmable (user/assistant/tool)
    protected = []
    trimmable = []
    for m in messages:
        role = m.get("role", "") if isinstance(m, dict) else "user"
        if role in ("system", "developer"):
            protected.append(m)
        else:
            trimmable.append(m)

    # Trim from the front of trimmable list (oldest first)
    while len(trimmable) > 1 and total > max_tokens:
        removed = trimmable.pop(0)
        total -= _message_tokens(removed)

    # If a single trimmable message is still over budget, truncate its content
    if total > max_tokens and trimmable:
        remaining_budget = max_tokens - sum(_message_tokens(m) for m in protected)
        if remaining_budget > 0:
            # Truncate each remaining message proportionally
            trimmable = [
                _trim_message_content(m, remaining_budget // len(trimmable))
                for m in trimmable
            ]

    # Retain the original order and remove only messages that were trimmed.
    # Object identity avoids accidentally retaining a removed duplicate message.
    kept_ids = {id(m) for m in trimmable}
    return [
        m for m in messages
        if isinstance(m, dict)
        and (
            m.get("role", "") in ("system", "developer")
            or id(m) in kept_ids
        )
    ]


def _strip_internal_from_messages(messages: List[Dict]) -> List[Dict]:
    """Remove thinking/reasoning blocks from assistant messages before trimming.

    These are internal monologue tokens that consume budget without adding
    value for the upstream model's context. Claude Code includes them in
    the conversation history, but they're not useful for the model to re-read
    — they're output, not input.
    """
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            msg["content"] = [
                b for b in content
                if isinstance(b, dict) and b.get("type") != "thinking" and b.get("type") != "redacted_thinking"
            ]
    return messages


def _enforce_input_limit(messages: List[Dict]) -> List[Dict]:
    """Strip internal monologue and trim to MAX_INPUT_TOKENS."""
    from ..config import MAX_INPUT_TOKENS
    messages = _strip_internal_from_messages(messages)
    return _trim_messages(messages, MAX_INPUT_TOKENS)

_PRIVATE_KEYS = frozenset(
    {"_anthropic_thinking_blocks", "_anthropic_cache_control"}
)


def _strip_private_keys(messages: List[Dict]) -> List[Dict]:
    """Remove internal private keys from messages before sending to upstream.

    These keys (e.g. _anthropic_cache_control, _anthropic_thinking_blocks) are
    used to carry Anthropic-specific metadata through OpenAI-format conversion
    for round-trip preservation, but must not reach the upstream provider.
    """
    for msg in messages:
        if isinstance(msg, dict):
            for k in _PRIVATE_KEYS:
                msg.pop(k, None)
    return messages


