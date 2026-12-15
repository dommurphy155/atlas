"""Deterministic room-state digest for Hermes (spec §2.16).

Derived from board/ledger/timeline state in code — never an LLM summary.
Injected into every Hermes activation (scoped form for Claude/Codex) and
used as the recovery brief after a Hermes restart: if digest and
transcript disagree, board/dispatcher state wins.

``build_digest`` is pure read: returns ``{content, data, source_seq}``
where ``content`` is capped plain text (``max_chars``) and ``data`` is the
same sections structured. ``regenerate_digest`` builds + persists a new
version via ``store.save_digest`` (call on every state change).
"""
from __future__ import annotations

import time
from typing import Any

from . import store

DEFAULT_MAX_CHARS = 4000
_SECTION_CAPS = {"working": 8, "finished": 8, "blocked": 8,
                 "needs_attention": 8, "plan": 12}
_NO_ACK_AFTER_S = 300  # assigned/proposed this long = needs attention


def _task_line(task: dict[str, Any], now: int, extra: str = "") -> str:
    age_min = max(0, (now - int(task["created_at"])) // 60)
    line = (f"- [{task['id']}] {task['to_agent'] or '?'}: "
            f"{task['intent'] or task['objective'] or task['type']} "
            f"({task['state']}, cycle {task['cycle']}, {age_min}m)")
    return line + (f" — {extra}" if extra else "")


def build_digest(room_id: str, max_chars: int = DEFAULT_MAX_CHARS,
                 now: int | None = None) -> dict[str, Any]:
    """Build (but do not persist) the digest for a room.

    Sections (§2.16): Working on / Finished / Blocked / Needs attention /
    Plan / Budget, plus pinned decisions and write-owner when known.
    Deterministic for a given DB state and ``now``; content is hard-capped
    at ``max_chars`` with an explicit truncation note.
    """
    room = store.get_room(room_id)
    if room is None:
        raise store.RoomError(f"unknown room: {room_id}")
    stamp = int(now if now is not None else time.time())
    columns = store.board(room_id)
    tasks = [t for col in columns.values() for t in col]
    by_state = {s: [t for t in tasks if t["state"] == s]
                for s in store.TASK_STATES}
    members = store.list_members(room_id)
    latest = store.get_latest_digest(room_id)
    since_seq = int(latest["source_seq"]) if latest else 0

    working = [_task_line(t, stamp) for t in
               by_state["in_progress"] + by_state["accepted"]]
    finished = []
    for t in sorted(by_state["approved"],
                    key=lambda x: x["state_changed_at"], reverse=True):
        bits = []
        if t.get("checkpoint_ref"):
            bits.append(f"checkpoint {t['checkpoint_ref'][:12]}")
        verdict = (t.get("verdict") or {}).get("verdict") or \
            (t.get("verdict") or {}).get("result")
        if verdict:
            bits.append(f"verdict {verdict}")
        finished.append(_task_line(t, stamp, ", ".join(bits)))

    blocked = []
    for t in by_state["blocked"] + by_state["failed"] + by_state["timed_out"]:
        b = t.get("blocker") or {}
        why = b.get("reason") or t["state"]
        needs = b.get("needs") or ""
        whom = b.get("from") or ""
        extra = why + (f"; needs {needs}" if needs else "") \
            + (f" from {whom}" if whom else "")
        blocked.append(_task_line(t, stamp, extra))

    attention: list[str] = []
    for t in by_state["done"] + by_state["verifying"]:
        attention.append(_task_line(t, stamp, "awaiting review verdict"))
    for t in by_state["proposed"] + by_state["assigned"]:
        if stamp - int(t["state_changed_at"]) >= _NO_ACK_AFTER_S:
            attention.append(_task_line(
                t, stamp, f"no accept-ack from {t['to_agent'] or '?'}"))
    for t in by_state["rejected"]:
        attention.append(_task_line(t, stamp, "rejected; needs rework"))
    for m in members:
        if m["status"] in ("blocked", "failed"):
            attention.append(f"- member {m['agent']} is {m['status']}")

    # Budget position: worst chain by coordination steps drives warnings.
    budgets = room["budgets"]
    total = store.ledger_aggregate(room_id)
    chains: dict[str, dict[str, Any]] = {}
    for row in store.list_ledger(room_id, limit=5000):
        if row["chain_id"]:
            chains.setdefault(row["chain_id"],
                              {"coordination_steps": 0, "activations": 0})
            if row["kind"] == "coordination_step":
                chains[row["chain_id"]]["coordination_steps"] += 1
            elif row["kind"] == "activation":
                chains[row["chain_id"]]["activations"] += 1
    worst = max(chains.values(), key=lambda c: c["coordination_steps"],
                default={"coordination_steps": 0, "activations": 0})
    soft, hard = int(budgets["coordination_soft"]), int(budgets["coordination_hard"])
    if worst["coordination_steps"] >= hard:
        attention.append(
            f"- budget: chain at hard ceiling "
            f"{worst['coordination_steps']}/{hard} coordination steps — stopped")
    elif worst["coordination_steps"] >= soft:
        attention.append(
            f"- budget: chain past soft limit "
            f"{worst['coordination_steps']}/{soft} (hard {hard}) — ask Dominic")
    token_warn = int(budgets.get("token_warn") or 0)
    if token_warn and total["tokens_total"] >= token_warn:
        attention.append(
            f"- budget: tokens {total['tokens_total']} past warn level "
            f"{token_warn} (warn-only)")

    plan_lines = []
    for item in room["plan"]:
        if isinstance(item, dict):
            mark = "x" if item.get("done") else " "
            owner = f" ({item['owner']})" if item.get("owner") else ""
            plan_lines.append(f"- [{mark}] {item.get('text', '')}{owner}")
        else:
            plan_lines.append(f"- [ ] {item}")

    writer = next((m["agent"] for m in members
                   if m["status"] == "active" and m["agent"] == "claude"), "")
    counts = {col: len(columns[col]) for col in store.BOARD_COLUMNS}
    budget = {
        "coordination_steps_worst_chain": worst["coordination_steps"],
        "activations_worst_chain": worst["activations"],
        "coordination_soft": soft, "coordination_hard": hard,
        "max_review_cycles": int(budgets["max_review_cycles"]),
        "tokens_in": total["tokens_in"], "tokens_out": total["tokens_out"],
        "tokens_total": total["tokens_total"],
        "tool_calls": total["tool_calls"],
        "harness_turns": total["harness_turns"],
        "by_agent": total["by_agent"],
    }
    data: dict[str, Any] = {
        "room_id": room_id, "title": room["title"], "cwd": room["cwd"],
        "status": room["status"], "board_counts": counts,
        "working": working[:_SECTION_CAPS["working"]],
        "finished": finished[:_SECTION_CAPS["finished"]],
        "blocked": blocked[:_SECTION_CAPS["blocked"]],
        "needs_attention": attention[:_SECTION_CAPS["needs_attention"]],
        "plan": plan_lines[:_SECTION_CAPS["plan"]],
        "pinned_decisions": [str(p)[:300] for p in room["pinned_decisions"]][:8],
        "members": [{"agent": m["agent"], "role": m["role"],
                     "status": m["status"], "model": m["model"]}
                    for m in members],
        "write_owner": writer,
        "budget": budget,
        "since_seq": since_seq,
    }

    def section(name: str, lines: list[str], total_n: int) -> list[str]:
        if not lines:
            return [f"{name}: none"]
        out = [f"{name}:"]
        out += lines
        if total_n > len(lines):
            out.append(f"- …and {total_n - len(lines)} more")
        return out

    lines = [f"Room: {room['title'] or room_id} ({room['status']}) "
             f"cwd={room['cwd'] or '-'}",
             "Board: " + ", ".join(f"{c} {counts[c]}"
                                   for c in store.BOARD_COLUMNS)]
    if members:
        lines.append("Members: " + ", ".join(
            f"{m['agent']}={m['status']}" for m in members)
            + (f"; write-owner {writer}" if writer else ""))
    lines += section("Working on", data["working"], len(working))
    lines += section("Finished", data["finished"], len(finished))
    lines += section("Blocked", data["blocked"], len(blocked))
    lines += section("Needs attention", data["needs_attention"],
                     len(attention))
    lines += section("Plan", data["plan"], len(plan_lines))
    if data["pinned_decisions"]:
        lines.append("Pinned decisions:")
        lines += [f"- {p}" for p in data["pinned_decisions"]]
    lines.append(
        f"Budget: chain steps {worst['coordination_steps']}/{hard} "
        f"(soft {soft}), activations {worst['activations']}, "
        f"tokens {total['tokens_total']} "
        f"(in {total['tokens_in']} / out {total['tokens_out']}), "
        f"tool calls {total['tool_calls']}, "
        f"harness turns {total['harness_turns']}, "
        f"review cycles max {budget['max_review_cycles']}")
    content = "\n".join(lines)
    cap = max(200, int(max_chars or DEFAULT_MAX_CHARS))
    if len(content) > cap:
        note = "\n…[digest truncated]"
        content = content[:cap - len(note)].rstrip() + note
    return {"room_id": room_id, "content": content, "data": data,
            "source_seq": store.max_message_seq(room_id)}


def regenerate_digest(room_id: str,
                      max_chars: int = DEFAULT_MAX_CHARS) -> dict[str, Any]:
    """Build and persist a new digest version; returns the stored row."""
    built = build_digest(room_id, max_chars=max_chars)
    return store.save_digest(room_id, built["content"], built["data"],
                             source_seq=built["source_seq"])
