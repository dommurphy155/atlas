"""Edit/retry rewind planning — pure helpers, no I/O.

Per-harness honesty (investigated live on this VM):
* Codex app-server (0.164) HAS true truncation: ``thread/fork`` with
  ``lastTurnId`` copies history up to one turn into a new thread, and
  ``thread/revert`` replaces durable history with the prefix before a
  turn. The runtime uses fork (original thread untouched) when the
  dashboard's user messages map exactly onto the thread's turns.
* Claude Code ``--resume <id> --fork-session`` and Hermes ACP
  ``session/fork`` only copy the WHOLE history — neither takes a
  truncation point (verified: claude 2.1.347 --help; Hermes 0.19
  acp_adapter fork_session deep-copies full history). Forking those
  would keep the removed turns in the model's context while the UI
  pretended they were gone, so Claude/Hermes (and Codex when turn
  mapping fails) start a FRESH harness session seeded with the
  surviving history as an explicit context note.
"""
from __future__ import annotations

import re
from typing import Any

_MARKER = re.compile(r"\[\[attachment:([^:\]]+):([^:\]]+):([^\]]*)\]\]")

# Seed budget: prompt cap is 100k bytes (providers.MAX_PROMPT_BYTES);
# keep the seed well inside it alongside the edited message.
SEED_CHAR_BUDGET = 60_000
_PER_MESSAGE_CAP = 8_000


def strip_markers(content: str) -> str:
    """Display text of a stored message (attachment markers removed)."""
    return _MARKER.sub("", content or "").replace("\n\n\n", "\n\n").strip()


def marker_ids(content: str) -> list[str]:
    return [m.group(1) for m in _MARKER.finditer(content or "")]


def marker_lines(content: str) -> list[str]:
    return [m.group(0) for m in _MARKER.finditer(content or "")]


def seed_prompt(prior: list[dict[str, Any]], current: str) -> str:
    """Harness prompt for a fresh session carrying surviving history.

    ``prior`` is the truncated transcript BEFORE the edited message;
    ``current`` is the edited/resent user text, delivered as the real
    message after the context note. Oldest turns are dropped first
    when over budget, and the note says so — never silently.
    """
    if not prior:
        return current
    rendered: list[str] = []
    for m in prior:
        text = strip_markers(str(m.get("content") or ""))
        if not text:
            continue
        if len(text) > _PER_MESSAGE_CAP:
            text = text[:_PER_MESSAGE_CAP] + "\n[message truncated]"
        who = "User" if m.get("role") == "user" else "Assistant"
        rendered.append(f"{who}: {text}")
    dropped = 0
    while rendered and sum(
            len(r.encode("utf-8", "replace")) for r in rendered
    ) > SEED_CHAR_BUDGET:
        rendered.pop(0)
        dropped += 1
    note = (
        "[Context note from the Atlas dashboard: this conversation was "
        "edited and rewound. The turns below are the surviving history "
        "in a fresh session; anything that came after the edited "
        "message was removed and must be treated as never having "
        "happened. Tool calls and file changes from the surviving "
        "turns are not replayed here — re-check the workspace if you "
        "need their results. Do not mention this note unless it is "
        "directly relevant.]"
    )
    if dropped:
        note += (f"\n[{dropped} oldest turn(s) omitted from this "
                 "context note for length.]")
    history = "\n\n".join(rendered)
    return (f"{note}\n\n{history}\n\n"
            f"[End of prior history. The user's current message "
            f"follows.]\n\n{current}")


def codex_turn_user_texts(turns: list[Any]) -> list[tuple[str, str]]:
    """[(turn_id, user_text)] from a thread/read ``turns`` array."""
    out: list[tuple[str, str]] = []
    for turn in turns or []:
        if not isinstance(turn, dict):
            continue
        text = ""
        for item in turn.get("items") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") not in ("userMessage", "user_message"):
                continue
            parts = []
            for block in item.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
            text = "".join(parts)
            break
        out.append((str(turn.get("id") or ""), text))
    return out


def _text_matches(thread_text: str, dashboard_text: str) -> bool:
    """Dashboard prompt vs what Codex recorded. The harness prompt may
    carry an appended attachment note, so a prefix match on a line
    boundary counts; a seeded prompt (context note first) does not."""
    a, b = thread_text.strip(), dashboard_text.strip()
    return a == b or a.startswith(b + "\n")


def codex_fork_point(turns: list[Any], prior_user_texts: list[str],
                     target_text: str) -> str | None:
    """lastTurnId for thread/fork, or None when mapping is not exact.

    Exact means: the thread's first len(prior)+1 turns carry exactly
    the dashboard's prior user texts followed by the target text.
    Anything else (seeded prompts, failed turns that never reached
    Codex, CLI turns interleaved) refuses the fork so the caller
    falls back to a seeded fresh session instead of forking at a
    guessed point.
    """
    mapped = codex_turn_user_texts(turns)
    expected = [*prior_user_texts, target_text]
    if len(mapped) < len(expected) or not prior_user_texts:
        return None
    for (_tid, text), want in zip(mapped, expected):
        if not _text_matches(text, want):
            return None
    last_prior_id = mapped[len(prior_user_texts) - 1][0]
    return last_prior_id or None
