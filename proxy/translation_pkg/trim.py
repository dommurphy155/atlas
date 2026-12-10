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


def _message_tokens(msg: dict[str, Any]) -> int:
    """Estimate token count for a single message, including nested content."""
    if not isinstance(msg, dict):
        # _trim_messages tolerates non-dict entries (skips them); the
        # estimator must not crash first. A non-dict carries no
        # estimable content — count it as one role token's worth.
        return _estimate_tokens(str(msg))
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


def _trim_message_content(msg: dict[str, Any], max_tokens: int) -> dict[str, Any]:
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

def _message_tool_call_ids(msg: Any) -> set[str]:
    """IDs of tool calls MADE by this message (OpenAI tool_calls / Anthropic tool_use)."""
    ids: set[str] = set()
    if not isinstance(msg, dict):
        return ids
    for tc in msg.get("tool_calls") or []:
        if isinstance(tc, dict) and tc.get("id"):
            ids.add(str(tc["id"]))
    content = msg.get("content")
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") in ("tool_use", "server_tool_use", "mcp_tool_use") and b.get("id"):
                ids.add(str(b["id"]))
    return ids


def _message_tool_result_ids(msg: Any) -> set[str]:
    """IDs of tool calls ANSWERED by this message (role=tool / Anthropic tool_result)."""
    ids: set[str] = set()
    if not isinstance(msg, dict):
        return ids
    if msg.get("role") == "tool" and msg.get("tool_call_id"):
        ids.add(str(msg["tool_call_id"]))
    content = msg.get("content")
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id"):
                ids.add(str(b["tool_use_id"]))
    return ids


def _tool_pair_linked(prev: Any, nxt: Any) -> bool:
    """True if nxt belongs to prev's tool exchange (call->result or result->result chains)."""
    if not isinstance(prev, dict) or not isinstance(nxt, dict):
        return False
    # nxt answers a call made by prev (OpenAI role=tool or Anthropic tool_result)
    if _message_tool_result_ids(nxt) & _message_tool_call_ids(prev):
        return True
    # nxt is another result in the same run (parallel calls answered in sequence)
    if _message_tool_result_ids(prev) and _message_tool_result_ids(nxt):
        return True
    return False


def _trim_messages(messages: list[dict], max_tokens: int) -> list[dict]:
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

    # Trim from the front of trimmable list (oldest first), but never split
    # a tool-call/tool-result pair: dropping the assistant tool_calls
    # message while keeping its role=tool reply leaves an orphaned output
    # that upstreams reject ("No function call found for function call
    # output with call_id ..."). Pop whole exchange groups instead.
    while len(trimmable) > 1 and total > max_tokens:
        group = [trimmable[0]]
        # Consume any following messages that belong to the head's exchange
        # (tool results answering the head's calls, or vice versa).
        while len(trimmable) > len(group) and len(trimmable) > 1:
            nxt = trimmable[len(group)]
            if _tool_pair_linked(group[-1], nxt):
                group.append(nxt)
            else:
                break
        for removed in group:
            total -= _message_tokens(removed)
            trimmable.pop(0)
        if len(trimmable) <= 1:
            break

    # If a single trimmable message is still over budget, truncate its content
    replacements: dict[int, Any] = {}
    if total > max_tokens and trimmable:
        remaining_budget = max_tokens - sum(_message_tokens(m) for m in protected)
        if remaining_budget > 0:
            # Truncate each remaining message proportionally.
            # _trim_message_content copies dicts, so track replacements BY
            # ORIGINAL INDEX — an id()-based rebuild silently drops every
            # truncated copy (the copy has a new id), which can erase the
            # user's last message in precisely the rescue scenario.
            for idx, msg in enumerate(trimmable):
                if isinstance(msg, dict):
                    replacements[idx] = _trim_message_content(
                        msg, remaining_budget // len(trimmable))

    # Rebuild in original order by position. Messages removed by the
    # front-trimming loop are absent from `trimmable`; track that by a
    # kept-index set computed from identity BEFORE any replacement copies
    # were made for the surviving tail positions.
    kept_trimmable_ids = {id(m) for m in trimmable}
    trimmable_pos = 0
    out: list[Any] = []
    for m in messages:
        if isinstance(m, dict) and m.get("role", "") in ("system", "developer"):
            out.append(m)
            continue
        if id(m) not in kept_trimmable_ids:
            continue  # trimmed from the front
        out.append(replacements.get(trimmable_pos, m))
        trimmable_pos += 1
        # Non-dict entries were classified as trimmable above; they pass
        # through here only if still kept (never silently dropped by the
        # isinstance filter that used to guard this rebuild).
    return out


def _strip_internal_from_messages(messages: list[dict]) -> list[dict]:
    """Remove thinking/reasoning blocks from assistant messages before trimming.

    These are internal monologue tokens that consume budget without adding
    value for the upstream model's context. Claude Code includes them in
    the conversation history, but they're not useful for the model to re-read
    — they're output, not input.

    Returns a new list with shallow-copied dicts for any message whose
    content list was filtered; the caller's dicts are never mutated.
    """
    out: list[dict] = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, list):
            filtered = [
                b for b in content
                if isinstance(b, dict) and b.get("type") != "thinking" and b.get("type") != "redacted_thinking"
            ]
            if len(filtered) != len(content):
                msg = dict(msg)
                msg["content"] = filtered
        out.append(msg)
    return out


def _drop_orphaned_tool_results(messages: list[dict]) -> list[dict]:
    """Drop tool results whose call_id has no matching call in history.

    Upstreams (OpenAI/Anthropic contract) reject any tool result that does
    not answer a preceding tool call: "No function call found for function
    call output with call_id ...". Orphans arise when history is trimmed
    mid-exchange, when clients replay partial history, or when a call was
    dropped by earlier normalisation. A result with a missing/empty ID can
    never match a call and is dropped the same way. Valid pairs (matching
    ids, including parallel runs and Anthropic tool_use/tool_result blocks)
    are preserved untouched and in order.
    """
    known: set[str] = set()
    out: list[dict] = []
    changed = False
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        # A role=tool message with no tool_call_id can never match a call.
        if msg.get("role") == "tool" and not msg.get("tool_call_id"):
            changed = True
            continue
        calls = _message_tool_call_ids(msg)
        known |= calls
        results = _message_tool_result_ids(msg)
        if results:
            keep_blocks = []
            content = msg.get("content")
            block_level = isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            )
            if block_level:
                assert isinstance(content, list)
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid = b.get("tool_use_id")
                        if tid and str(tid) in known:
                            keep_blocks.append(b)
                        else:
                            changed = True
                    else:
                        keep_blocks.append(b)
                if not keep_blocks:
                    changed = True
                    continue
                if len(keep_blocks) != len(content):
                    msg = dict(msg)
                    msg["content"] = keep_blocks
                out.append(msg)
                continue
            # Message-level result (OpenAI role=tool): keep only if it
            # answers a known call. Mixed results (some known, some not)
            # keep the message — the upstream matches on tool_call_id.
            if results & known:
                out.append(msg)
            else:
                changed = True
        else:
            out.append(msg)
    return out if changed else messages


def _enforce_input_limit(messages: list[dict]) -> list[dict]:
    """Strip internal monologue and trim to MAX_INPUT_TOKENS."""
    from ..config import MAX_INPUT_TOKENS
    messages = _strip_internal_from_messages(messages)
    messages = _drop_orphaned_tool_results(messages)
    return _trim_messages(messages, MAX_INPUT_TOKENS)

_PRIVATE_KEYS = frozenset(
    {"_anthropic_thinking_blocks", "_anthropic_cache_control"}
)


def _strip_private_keys(messages: list[dict]) -> list[dict]:
    """Remove internal private keys from messages before sending to upstream.

    These keys (e.g. _anthropic_cache_control, _anthropic_thinking_blocks) are
    used to carry Anthropic-specific metadata through OpenAI-format conversion
    for round-trip preservation, but must not reach the upstream provider.

    Returns a new list with shallow-copied dicts for any message that lost a
    key; the caller's dicts are never mutated.
    """
    out: list[dict] = []
    for msg in messages:
        if isinstance(msg, dict) and any(k in msg for k in _PRIVATE_KEYS):
            msg = dict(msg)
            for k in _PRIVATE_KEYS:
                msg.pop(k, None)
        out.append(msg)
    return out


