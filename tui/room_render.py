"""Multi-Chat room rendering — a deliberate blend of the three
native harness TUIs (see tui/README.md "Room blend map"):

- Claude Code: identity-coloured message blocks with a left rule,
  spinner verbs + elapsed, tool-call blocks (⏺ Tool(args) / ⎿ result),
  green/red diff lines, todo checklist, approval card, Esc interrupt,
  queued messages, @ mentions, slash commands, status line.
- Codex: session/room header, reasoning/status summaries dimmed,
  patch/diff framing, approval modes (allow once / don't ask / deny),
  plan/task list with state glyphs.
- Hermes: personality roles (orchestrator/coder/reviewer), presence
  + activity verbs, memory/digest-style status surfacing.

Pure functions returning Rich markup strings, so they unit-test
without a terminal. Bodies are escaped — agent text is untrusted
markup-wise.
"""
from __future__ import annotations

import datetime
import re
import time
from typing import Any

from rich.markup import escape

IDENTITY = {
    "hermes": ("◆", "#d9a520", "Hermes", "orchestrator"),
    "claude": ("✳", "#c97a52", "Claude", "coder"),
    "codex": ("⬡", "#f4ede3", "Codex", "reviewer"),
    "dominic": ("●", "#e8e3da", "Dominic", "you"),
    "user": ("●", "#e8e3da", "Dominic", "you"),
    "human": ("●", "#e8e3da", "Dominic", "you"),
    "system": ("⚙", "#8a7f72", "Atlas", "dispatcher"),
}
VERBS = {
    "hermes": ["Orchestrating", "Delegating", "Weighing", "Coordinating",
               "Digesting"],
    "claude": ["Forging", "Sculpting", "Wiring", "Refactoring",
               "Chiselling"],
    "codex": ["Reviewing", "Auditing", "Verifying", "Scrutinising",
              "Checking"],
}
SPINNER = "✳✴✶✷✸✹✺✻✼✽"
BUSY = {"thinking", "working", "delegated", "queued", "active",
        "running", "busy", "awaiting_approval"}
SLASH = [("/stop", "stop all agents (kill switch)"),
         ("/status", "room status, budget, members"),
         ("/board", "task board overlay"),
         ("/rooms", "switch room"),
         ("/new", "new room in current folder"),
         ("/approve", "allow pending approval once"),
         ("/deny", "deny pending approval"),
         ("/clear", "clear the timeline view"),
         ("/help", "commands + keys")]
MENTIONS = ["@hermes", "@claude", "@codex", "@all"]


def identity(author: str) -> tuple[str, str, str, str]:
    return IDENTITY.get((author or "").lower(),
                        ("●", "#e8e3da", author or "?", ""))


def _time(ts: Any) -> str:
    if isinstance(ts, (int, float)) and ts:
        return datetime.datetime.fromtimestamp(ts).strftime("%H:%M")
    return ""


def _diff_lines(body: str) -> str:
    out = []
    for line in body.splitlines():
        e = escape(line)
        if line.startswith("+") and not line.startswith("+++"):
            out.append(f"[#7fb069]{e}[/#7fb069]")
        elif line.startswith("-") and not line.startswith("---"):
            out.append(f"[#c75146]{e}[/#c75146]")
        elif line.startswith("@@"):
            out.append(f"[#8a7f72]{e}[/#8a7f72]")
        elif line.startswith(("diff ", "+++", "---")):
            out.append(f"[b]{e}[/b]")
        else:
            out.append(e)
    return "\n".join(out)


def _looks_diff(body: str) -> bool:
    lines = body.splitlines()
    return any(l.startswith(("diff --git", "@@ ")) for l in lines) or \
        sum(l[:1] in "+-" for l in lines) >= 3


_ID_RE = re.compile(r"\s*\(?`?t_[0-9a-f]{16,}`?\)?\s*:?")
_BOILER = (
    "no result yet", "dispatch confirmation", "sequenced to verify",
    "i'll report", "once the room returns", "that's just the dispatch",
)


def clean_body(body: str) -> str:
    """Group-chat hygiene: strip internal ids and dispatch
    boilerplate lines agents love to narrate."""
    out = []
    in_diff = False
    for line in (body or "").splitlines():
        if line.startswith("diff --git"):
            in_diff = True
            continue
        if in_diff:
            if line.startswith(("@@", "+", "-", "index ", "---", "+++")):
                continue
            in_diff = False
        low = line.lower()
        if any(b in low for b in _BOILER):
            continue
        line = _ID_RE.sub("", line).rstrip()
        out.append(line)
    text = "\n".join(out).strip("\n")
    return re.sub(r"\n{3,}", "\n\n", text)


def md_lite(line: str) -> str:
    """Render the markdown agents actually emit: **bold**, `code`,
    headings, bullets. Everything else escaped."""
    e = escape(line)
    e = re.sub(r"\*\*(.+?)\*\*", r"[b]\1[/b]", e)
    e = re.sub(r"`([^`]+)`", r"[#f0a35e]\1[/#f0a35e]", e)
    if e.startswith("#"):
        e = "[b]" + e.lstrip("# ") + "[/b]"
    return e


def _short_path(path: str) -> str:
    parts = [x for x in str(path).split("/") if x]
    return "/".join(parts[-2:]) if len(parts) > 2 else str(path)


def tool_line(m: dict, expanded: bool = False) -> str:
    """Claude-style one-liner: ⏺ Write(path) / Edit(path) +diff /
    Bash(cmd). Write never shows content; diff only for Edit."""
    import json as _json
    meta = m.get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = _json.loads(meta)
        except Exception:
            meta = {}
    tool = str(meta.get("tool") or m.get("body") or "tool")
    args = meta.get("args") or {}
    if isinstance(args, str):
        try:
            args = _json.loads(args)
        except Exception:
            args = {"detail": args}
    if not isinstance(args, dict):
        args = {}
    path = str(args.get("file_path") or args.get("path")
               or args.get("notebook_path") or "")
    name = tool.split("__")[-1]
    low = name.lower()
    if low in ("write", "write_file", "create_file"):
        return f"⏺ [b]Write[/b]({_short_path(path)})" if path else "⏺ [b]Write[/b]"
    if low in ("edit", "multiedit", "patch", "apply_patch",
               "notebookedit"):
        head = f"⏺ [b]Update[/b]({_short_path(path)})" if path else "⏺ [b]Update[/b]"
        old = str(args.get("old_string") or "")
        new = str(args.get("new_string") or "")
        if not old and isinstance(args.get("edits"), list) and args["edits"]:
            e0 = args["edits"][0] or {}
            old, new = str(e0.get("old_string") or ""), str(e0.get("new_string") or "")
        if old or new:
            removed = [l for l in old.splitlines() if l not in new.splitlines()]
            added = [l for l in new.splitlines() if l not in old.splitlines()]
            head += (f"  [#8a7f72]added {len(added)} · removed "
                     f"{len(removed)}[/#8a7f72]")
            shown_r = removed if expanded else removed[:4]
            shown_a = added if expanded else added[:4]
            for l in shown_r:
                head += f"\n  [#c75146]- {escape(l[:100])}[/#c75146]"
            for l in shown_a:
                head += f"\n  [#7fb069]+ {escape(l[:100])}[/#7fb069]"
            extra = (len(removed) - len(shown_r)) + (len(added) - len(shown_a))
            if extra > 0:
                head += f"\n  [#8a7f72]… +{extra} lines (o)[/#8a7f72]"
        return head
    if low in ("bash", "terminal", "execute", "command_execution",
               "shell"):
        cmd = str(args.get("command") or args.get("detail") or "")
        cmd = cmd.splitlines()[0][:90] if cmd else ""
        return f"⏺ [b]Bash[/b]({escape(cmd)})" if cmd else "⏺ [b]Bash[/b]"
    if low in ("read", "read_file", "glob", "grep", "search", "ls"):
        target = _short_path(path) if path else str(
            args.get("pattern") or args.get("query") or "")[:60]
        label = name.capitalize()
        return f"⏺ [b]{label}[/b]({escape(target)})" if target else f"⏺ [b]{label}[/b]"
    detail = path or str(args.get("query") or args.get("url") or "")[:60]
    return (f"⏺ [b]{escape(name)}[/b]({escape(_short_path(detail))})"
            if detail else f"⏺ [b]{escape(name)}[/b]")


def render_message(m: dict, expanded: bool = False) -> str:
    author = str(m.get("author") or m.get("role") or m.get("agent") or "?")
    glyph, colour, name, role = identity(author)
    kind = str(m.get("kind") or "text")
    body = clean_body(str(m.get("body") or m.get("content") or m.get("text") or ""))
    when = _time(m.get("ts"))
    head = (f"[{colour}]{glyph} [b]{name}[/b][/{colour}]"
            + (f" [#8a7f72]{role}[/#8a7f72]" if role else "")
            + (f" [#8a7f72]{when}[/#8a7f72]" if when else ""))
    rule = f"[{colour}]│[/{colour}] "
    if kind in ("status", "system_note"):
        # Internal machinery (validation retries, idempotency) is
        # not group chat. Only surface stops/failures Dominic acts on.
        low = body.lower()
        if any(k in low for k in ("delegation rejected",
                                  "duplicate dispatch",
                                  "wall-clock warning",
                                  "token usage at")):
            return ""
        return f"[#8a7f72]⚙ {escape(body)}[/#8a7f72]"
    if kind == "delegation":
        return (head + " [#e07b39]→ delegation[/#e07b39]\n"
                + "\n".join(rule + md_lite(l) for l in body.splitlines()))
    if kind == "tool_group":
        return head + "\n" + "\n".join(
            rule + l for l in tool_line(m, expanded).splitlines())
    if kind == "approval":
        return (f"[#e07b39]⚠ approval[/#e07b39] {head}\n"
                + "\n".join(rule + escape(l) for l in body.splitlines()))
    if kind == "result":
        verdict = ""
        up = body.upper()
        if "PASS" in up:
            verdict = " [#7fb069][b]✓ PASS[/b][/#7fb069]"
        elif "FAIL" in up or "REJECT" in up:
            verdict = " [#c75146][b]✗ FAIL[/b][/#c75146]"
        return head + verdict + "\n" + "\n".join(
            rule + md_lite(l) for l in body.splitlines())
    if kind == "plan":
        out = [head + " [#8a7f72]plan[/#8a7f72]"]
        for l in body.splitlines():
            s = l.strip().lstrip("-* ")
            done = s.lower().startswith(("[x]", "✓", "done"))
            box = "[#7fb069]☑[/#7fb069]" if done else "☐"
            out.append(rule + f"{box} {escape(s)}")
        return "\n".join(out)
    if not body:
        return ""
    return head + "\n" + "\n".join(rule + md_lite(l)
                                    for l in body.splitlines())


def dedupe_messages(messages: list) -> list:
    """Collapse duplicate agent bubbles: same author + kind + body
    at (nearly) the same time — the 13:09 double-Hermes bug, where
    a turn was persisted/rendered twice. Genuine repeats minutes
    apart survive."""
    out, seen = [], {}
    for m in messages:
        if not isinstance(m, dict):
            out.append(m); continue
        body = str(m.get("body") or m.get("content")
                   or m.get("text") or "")
        key = (str(m.get("author") or m.get("role")
                   or m.get("agent") or "").lower(),
               str(m.get("kind") or "text"), body)
        ts = m.get("ts")
        prev = seen.get(key)
        if prev is not None and body and (
                not isinstance(ts, (int, float))
                or not isinstance(prev, (int, float))
                or abs(ts - prev) <= 120):
            continue
        seen[key] = ts
        out.append(m)
    return out


def board_summary(tasks: dict) -> str:
    """One-line board for narrow terminals (full board via /board)."""
    board = tasks.get("board") or tasks.get("tasks") or {}
    if not isinstance(board, dict) or not board:
        return "☐ board: no tasks · /board"
    bits = []
    for column, items in board.items():
        if isinstance(items, list) and items:
            icon = COLUMN_ICON.get(str(column), "•")
            bits.append(f"{icon} {column} {len(items)}")
    return "board: " + (" · ".join(bits) if bits else "empty") + " · /board"


def busy_members(members: list) -> list[dict]:
    return [m for m in members if isinstance(m, dict)
            and str(m.get("status", "")).lower() in BUSY]


def spinner_line(members: list, tick: int, now: float | None = None,
                 queued: int = 0) -> str:
    """Claude-style working indicator: spinner verb, elapsed, tokens."""
    now = now or time.time()
    busy = busy_members(members)
    if not busy:
        return (f"[#8a7f72]{queued} queued — sends when room is idle"
                f"[/#8a7f72]" if queued else "")
    parts = []
    for m in busy:
        agent = str(m.get("agent", "?")).lower()
        glyph, colour, name, _ = identity(agent)
        verbs = VERBS.get(agent, ["Working"])
        verb = m.get("verb") or m.get("current_verb") or \
            verbs[(tick // 8) % len(verbs)]
        started = m.get("started_at")
        elapsed = m.get("elapsed_s")
        if elapsed is None and isinstance(started, (int, float)):
            elapsed = max(0, now - started)
        if m.get("tool"):
            verb = f"{m['tool']}"
            if m.get("tool_detail"):
                verb += f" {str(m['tool_detail'])[:40]}"
        elif str(m.get("status", "")).lower() == "awaiting_approval":
            verb = "waiting on your approval"
        bits = [f"{verb}…"]
        if elapsed is not None:
            bits.append(f"{int(elapsed)}s")
        tokens = m.get("tokens") or m.get("tokens_out")
        if tokens:
            bits.append(f"{tokens} tok")
        parts.append(f"[{colour}]{SPINNER[tick % len(SPINNER)]} "
                     f"{name}[/{colour}] [#8a7f72]{' · '.join(bits)}"
                     f"[/#8a7f72]")
    line = "   ".join(parts) + "  [#8a7f72]Esc to interrupt[/#8a7f72]"
    for m in busy:
        tail = " ".join(str(m.get("thinking") or "").split())[-140:]
        if tail:
            glyph, colour, name, _ = identity(str(m.get("agent", "?")))
            line += (f"\n[{colour}]{glyph}[/{colour}] "
                     f"[i #8a7f72]{escape(tail)}[/i #8a7f72]")
    if queued:
        line += f"  [#e07b39]{queued} queued[/#e07b39]"
    return line


def status_line(detail: dict, queued: int = 0,
                compact: bool = False) -> str:
    if not detail:
        return ""
    room = detail.get("room") or {}
    budget = detail.get("budget") or {}
    members = detail.get("members") or []
    presence = []
    for agent in ("hermes", "claude", "codex"):
        glyph, colour, name, _ = identity(agent)
        m = next((x for x in members
                  if str(x.get("agent", "")).lower() == agent), {})
        st = str(m.get("status") or "idle").lower()
        dot = colour if st in BUSY else "#8a7f72"
        presence.append(f"[{dot}]{glyph}[/{dot}] {name} [#8a7f72]{st}"
                        f"[/#8a7f72]")
    steps = budget.get("steps")
    soft = budget.get("soft_steps", 12)
    hard = budget.get("hard_steps", 20)
    tokens = budget.get("tokens")
    if compact:
        glyphs = " ".join(p.split(" ")[0] for p in presence)
        bits = [f"[b]{escape(str(room.get('title') or 'room'))}[/b]",
                glyphs]
        if steps is not None:
            bits.append(f"[#8a7f72]steps {steps}/{hard}[/#8a7f72]")
        if queued:
            bits.append(f"[#e07b39]{queued} queued[/#e07b39]")
        return "  │  ".join(bits)
    bits = [f"[b]{escape(str(room.get('title') or 'room'))}[/b]",
            " · ".join(presence)]
    if room.get("cwd"):
        bits.append(f"[#8a7f72]{escape(str(room['cwd']))}[/#8a7f72]")
    if steps is not None:
        warn = "#c75146" if steps >= hard else \
            "#e07b39" if steps >= soft else "#8a7f72"
        bits.append(f"[{warn}]steps {steps}/{soft} soft · {hard} hard"
                    f"[/{warn}]")
    if tokens:
        bits.append(f"[#8a7f72]{tokens} tok[/#8a7f72]")
    if queued:
        bits.append(f"[#e07b39]{queued} queued[/#e07b39]")
    return "  │  ".join(bits)


COLUMN_ICON = {"pending": "☐", "in_progress": "◐",
               "awaiting_review": "◑", "blocked": "⚠",
               "completed": "☑", "failed": "✗",
               "Pending": "☐", "In progress": "◐",
               "Awaiting review": "◑", "Blocked": "⚠",
               "Completed": "☑", "Failed": "✗"}


def render_board(tasks: dict) -> str:
    board = tasks.get("board") or tasks.get("tasks") or {}
    lines: list[str] = []
    if isinstance(board, dict):
        for column, items in board.items():
            if not isinstance(items, list):
                continue
            icon = COLUMN_ICON.get(str(column), "•")
            lines.append(f"[b #f0a35e]{icon} {escape(str(column))}"
                         f"[/b #f0a35e] [#8a7f72]({len(items)})[/#8a7f72]")
            for t in items[:8]:
                if isinstance(t, dict):
                    title = str(t.get("title") or t.get("objective")
                                or t.get("intent") or "?")
                    to = str(t.get("to_agent") or t.get("to") or "")
                    glyph, colour, name, _ = identity(to) if to else \
                        ("", "#8a7f72", "", "")
                    who = f" [{colour}]{glyph} {name}[/{colour}]" if to else ""
                    lines.append(f"  {escape(title[:30])}{who}")
                else:
                    lines.append(f"  {escape(str(t)[:30])}")
    elif isinstance(board, list):
        for t in board[:20]:
            if isinstance(t, dict):
                icon = COLUMN_ICON.get(str(t.get("state", "")), "•")
                lines.append(f"{icon} {escape(str(t.get('title',''))[:28])}")
    return "\n".join(lines) or "No tasks yet."


def completions(text: str) -> list[tuple[str, str]]:
    """@mention / slash-command autocomplete candidates for composer."""
    m = re.search(r"@(\w*)$", text)
    if m:
        return [(a, identity(a[1:])[3] or "everyone") for a in MENTIONS
                if a[1:].startswith(m.group(1).lower())]
    if text.startswith("/") and " " not in text:
        return [(c, d) for c, d in SLASH if c.startswith(text.lower())]
    return []


def header_line(detail: dict, overview: dict | None = None,
                rooms: list | None = None,
                room_id: str | None = None) -> str:
    """Claude/Codex-style small header: mark, name, room, model, cwd.
    Two quiet lines max, no box."""
    room = (detail or {}).get("room") or {}
    title = room.get("title")
    if not title and rooms:
        match = next((r for r in rooms
                      if str(r.get("id")) == str(room_id)), None)
        title = (match or rooms[0]).get("title")
    rp = (overview or {}).get("runtime_provider") or {}
    cfg = (overview or {}).get("config") or {}
    model = rp.get("model") or cfg.get("default_model")
    provider = rp.get("provider") or cfg.get("provider")
    cwd = room.get("cwd")
    line1 = "[#c97a52]✳[/#c97a52] [b]Atlas Room[/b]"
    if title:
        line1 += f"  [#8a7f72]{escape(str(title))}[/#8a7f72]"
    bits = [escape(str(x)) for x in (model, provider, cwd) if x]
    line2 = f"[#8a7f72]{' · '.join(bits)}[/#8a7f72]" if bits else \
        "[#8a7f72]◆ Hermes orchestrates · ✳ Claude writes · " \
        "⬡ Codex reviews[/#8a7f72]"
    return line1 + "\n" + line2
