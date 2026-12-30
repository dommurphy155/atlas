"""Persistent, explicit "don't ask again" approval rules for solo chat.

A rule is created only when the user taps Don't ask again on an
approval card. Scope is deliberately narrow and visible: one agent,
one tool, one exact action (argv tokens for shell commands, canonical
args otherwise), one folder, 30-day expiry, revocable in
Security -> Remembered approvals.

Matching reuses the room's conservative RememberedApproval matcher:
exact agent+tool+folder, unexpired, exact argv shape, and a command
containing shell metacharacters never auto-matches. Dangerous
commands are never rememberable and never auto-allowed by a rule —
they always card.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any

from ... import db
from ..room.safeguards import RememberedApproval, is_secret_path, make_remembered

RULE_TTL_S = 30 * 24 * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_approval_rule (
    id          TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    tool        TEXT NOT NULL,
    pattern     TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    cwd         TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER NOT NULL,
    last_used   INTEGER NOT NULL DEFAULT 0,
    use_count   INTEGER NOT NULL DEFAULT 0
);
"""

_DANGEROUS = [
    re.compile(r"\brm\s+(-[a-zA-Z]*[rf][a-zA-Z]*\s+)+"),
    re.compile(r"\bgit\s+push\b[^\n]*(--force\b|-f\b)"),
    re.compile(r"\b(mkfs|fdisk|wipefs)\b"),
    re.compile(r"\bdd\b[^\n]*\bof=/dev/"),
    re.compile(r"\b(shutdown|reboot|poweroff|halt)\b"),
    re.compile(r"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(ba)?sh\b"),
    re.compile(r"\bchmod\s+(-R\s+)?777\b"),
    re.compile(r"\bkillall\b|\bkill\s+-9\s+-1\b"),
    re.compile(r">\s*/dev/(sd|nvme|hd)"),
]


def _ensure() -> None:
    with db.connect() as conn:
        conn.executescript(_SCHEMA)


def action_args(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalise an approval payload to the args dict rules match on."""
    inp = payload.get("input")
    if isinstance(inp, dict) and inp:
        return dict(inp)
    detail = str(payload.get("detail") or "")
    return {"detail": detail} if detail else {}


def action_detail(payload: dict[str, Any]) -> str:
    args = action_args(payload)
    for key in ("command", "file_path", "path", "url", "query", "pattern",
                "detail"):
        v = args.get(key)
        if isinstance(v, str) and v:
            return v
    return json.dumps(args, sort_keys=True, default=str) if args else ""


def is_dangerous(payload: dict[str, Any]) -> bool:
    """Never rememberable / never rule-allowed: always card."""
    detail = action_detail(payload)
    if not detail:
        return True
    if any(p.search(detail) for p in _DANGEROUS):
        return True
    for tok in re.split(r"[\s'\"=]+", detail):
        if tok and is_secret_path(tok):
            return True
    return False


def scope_text(agent: str, tool: str, cwd: str) -> str:
    return (f"Remembers this exact action for {agent} · {tool} · "
            f"{cwd or 'this folder'} · 30 days. "
            "Revoke in Security → Remembered approvals.")


def create_rule(*, agent: str, tool: str, payload: dict[str, Any],
                cwd: str, now: float | None = None) -> dict[str, Any] | None:
    """Persist a rule from an approved ask. None when dangerous."""
    if is_dangerous(payload):
        return None
    now = time.time() if now is None else now
    remembered = make_remembered(
        agent=agent, tool=tool, args=action_args(payload), cwd=cwd,
        room_id="", now=now, ttl_s=24 * 3600)
    # Room matcher caps ttl at 24h; solo rules are explicit + revocable
    # in Security, so they live 30 days. Pattern/matching unchanged.
    expires = int(now + RULE_TTL_S)
    rule = {
        "id": "ar_" + uuid.uuid4().hex[:12],
        "agent": agent,
        "tool": remembered.tool,
        "pattern": list(remembered.pattern),
        "detail": action_detail(payload)[:2000],
        "cwd": cwd,
        "created_at": int(now),
        "expires_at": expires,
        "last_used": 0,
        "use_count": 0,
    }
    _ensure()
    with db.connect() as conn:
        # Replace an identical live rule instead of stacking duplicates.
        conn.execute(
            "DELETE FROM chat_approval_rule WHERE agent=? AND tool=? "
            "AND pattern=? AND cwd=?",
            (agent, rule["tool"], json.dumps(rule["pattern"]), cwd))
        conn.execute(
            "INSERT INTO chat_approval_rule(id,agent,tool,pattern,detail,"
            "cwd,created_at,expires_at,last_used,use_count) "
            "VALUES(?,?,?,?,?,?,?,?,0,0)",
            (rule["id"], agent, rule["tool"],
             json.dumps(rule["pattern"]), rule["detail"], cwd,
             rule["created_at"], expires))
    return rule


def list_rules(now: float | None = None) -> list[dict[str, Any]]:
    now = time.time() if now is None else now
    _ensure()
    with db.connect() as conn:
        conn.execute("DELETE FROM chat_approval_rule WHERE expires_at<=?",
                     (int(now),))
        rows = conn.execute(
            "SELECT * FROM chat_approval_rule ORDER BY created_at DESC"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["pattern"] = json.loads(d["pattern"])
        except ValueError:
            d["pattern"] = []
        out.append(d)
    return out


def revoke_rule(rule_id: str) -> bool:
    _ensure()
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM chat_approval_rule WHERE id=?",
                           (rule_id,))
        return cur.rowcount > 0


def clear_rules() -> int:
    _ensure()
    with db.connect() as conn:
        cur = conn.execute("DELETE FROM chat_approval_rule")
        return cur.rowcount


def match_rule(*, agent: str, tool: str, payload: dict[str, Any],
               cwd: str, now: float | None = None) -> dict[str, Any] | None:
    """Return the live rule allowing this exact action, else None.

    Dangerous actions never match, even if a rule somehow exists.
    A match stamps last_used/use_count for the Security list.
    """
    if is_dangerous(payload):
        return None
    now = time.time() if now is None else now
    args = action_args(payload)
    for rule in list_rules(now=now):
        remembered = RememberedApproval(
            agent=rule["agent"], tool=rule["tool"],
            pattern=tuple(rule["pattern"]), cwd=rule["cwd"],
            expires_at=float(rule["expires_at"]), room_id="",
            id=rule["id"], created_at=float(rule["created_at"]))
        if remembered.matches(agent=agent, tool=tool, args=args, cwd=cwd,
                              room_id="", now=now):
            with db.connect() as conn:
                conn.execute(
                    "UPDATE chat_approval_rule SET last_used=?, "
                    "use_count=use_count+1 WHERE id=?",
                    (int(now), rule["id"]))
            rule["last_used"] = int(now)
            rule["use_count"] = int(rule["use_count"]) + 1
            return rule
    return None
