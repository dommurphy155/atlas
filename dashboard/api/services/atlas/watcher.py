"""Delegation watcher — the background follow-up Atlas may promise.

When Atlas delegates (``agents.delegate`` / ``sessions.send`` /
``sessions.create`` with a prompt) the tool first waits a bounded
in-turn window (see :func:`wait_for`) so short delegations ("say hi")
return the real reply in the same turn. If the target is still running
(or blocked on an approval) when that window ends, a persistent watch
row is already registered here and a background service polls the
target with backoff until it finishes, fails, needs approval, is
cancelled/deleted, or the watch times out (default 2h).

On a terminal/approval transition the watcher, exactly once per
transition:

* appends an assistant message to the Atlas operator session,
* records a bell notification + Web Push (existing push path), and
* publishes a sequenced ``atlas_delegation`` hub frame on the operator
  stream (``speak_text`` included) so an active voice call can speak it.

Watches live in their own additive table, so they survive a dashboard
restart: the service resumes ``watching`` (and half-delivered
``delivering``) rows on startup. One active watch per
(operator session, target session, delegation) — re-registering the
same delegation returns the existing row.

Polling, not events: the chat runtime has no completion callback seam
(turn end is a status write + hub frame), so the service polls session
state with age-based backoff (2s → 30s). The in-turn wait is
event-driven on the delegation task itself.

Test seams: :func:`set_state_provider` injects fake session state and
:func:`set_push` captures pushes; tests never touch the network.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any

from ... import db

log = logging.getLogger("atlas.operator.watcher")

DEFAULT_TIMEOUT_S = 2 * 60 * 60
DEFAULT_WAIT_S = 75.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS atlas_delegation_watch (
    id                  TEXT PRIMARY KEY,
    operator_session_id TEXT NOT NULL,
    target_session_id   TEXT NOT NULL,
    delegation_key      TEXT NOT NULL,
    owner               TEXT NOT NULL DEFAULT '',
    agent               TEXT NOT NULL DEFAULT '',
    title               TEXT NOT NULL DEFAULT '',
    prompt_summary      TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'watching',
    baseline_messages   INTEGER NOT NULL DEFAULT 0,
    baseline_events     INTEGER NOT NULL DEFAULT 0,
    baseline_status     TEXT NOT NULL DEFAULT '',
    seen_running        INTEGER NOT NULL DEFAULT 0,
    notified_approvals  TEXT NOT NULL DEFAULT '[]',
    result_status       TEXT NOT NULL DEFAULT '',
    result_text         TEXT NOT NULL DEFAULT '',
    message_id          TEXT NOT NULL DEFAULT '',
    cancel_reason       TEXT NOT NULL DEFAULT '',
    check_count         INTEGER NOT NULL DEFAULT 0,
    last_checked_at     INTEGER NOT NULL DEFAULT 0,
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL,
    expires_at          INTEGER NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_atlas_watch_dedupe
    ON atlas_delegation_watch(operator_session_id, target_session_id,
                              delegation_key)
    WHERE status IN ('watching', 'delivering');
CREATE INDEX IF NOT EXISTS idx_atlas_watch_status
    ON atlas_delegation_watch(status, created_at);
CREATE INDEX IF NOT EXISTS idx_atlas_watch_target
    ON atlas_delegation_watch(target_session_id, status);
"""

_ensured_for: str = ""

# status values: watching | delivering | done | failed | timeout |
# cancelled | completed_in_turn | failed_in_turn
ACTIVE_STATUSES = ("watching", "delivering")

_state_provider: Callable[[dict[str, Any]], dict[str, Any]] | None = None
_push_fn: Callable[..., None] | None = None


def set_state_provider(fn: Callable[[dict[str, Any]], dict[str, Any]] | None) -> None:
    """Inject fake target-session state (tests). None restores reality."""
    global _state_provider
    _state_provider = fn


def set_push(fn: Callable[..., None] | None) -> None:
    """Inject a push capture (tests). None restores Web Push."""
    global _push_fn
    _push_fn = fn


def ensure() -> None:
    global _ensured_for
    if _ensured_for == str(db.DB_PATH):
        return
    with db.connect() as conn:
        conn.executescript(_SCHEMA)
    _ensured_for = str(db.DB_PATH)


def _now() -> int:
    return int(time.time())


def _label(agent: str) -> str:
    try:
        from ..chat.runtime import agent_label
        return agent_label(agent)
    except Exception:  # noqa: BLE001
        return (agent or "Agent").title()


def delegation_key(prompt: str) -> str:
    return hashlib.sha256((prompt or "").encode("utf-8", "replace")).hexdigest()[:24]


def _row_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    out["seen_running"] = bool(out.get("seen_running"))
    try:
        out["notified_approvals"] = json.loads(out.get("notified_approvals") or "[]")
    except ValueError:
        out["notified_approvals"] = []
    return out


def get(watch_id: str) -> dict[str, Any] | None:
    ensure()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM atlas_delegation_watch WHERE id = ?",
            (watch_id,)).fetchone()
    return _row_dict(row) if row else None


def list_watches(operator_session_id: str = "",
                 active_only: bool = False) -> list[dict[str, Any]]:
    ensure()
    sql = "SELECT * FROM atlas_delegation_watch"
    where: list[str] = []
    params: list[Any] = []
    if operator_session_id:
        where.append("operator_session_id = ?")
        params.append(operator_session_id)
    if active_only:
        where.append("status IN ('watching', 'delivering')")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC, rowid DESC LIMIT 100"
    with db.connect() as conn:
        return [_row_dict(r) for r in conn.execute(sql, params)]


def has_active_watch(target_session_id: str) -> bool:
    """True while a delegation watch owns notifications for a target.

    The chat runtime consults this so a delegated turn produces ONE
    notification/push (the watcher's, pointing at the operator
    session) instead of its own plus the watcher's."""
    if not target_session_id:
        return False
    try:
        ensure()
        with db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM atlas_delegation_watch "
                "WHERE target_session_id = ? "
                "AND status IN ('watching', 'delivering') LIMIT 1",
                (target_session_id,)).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001 — never wedge a turn on the watcher
        return False


def baseline(target_session_id: str) -> dict[str, Any]:
    """Message/event counts + status before a delegation turn starts.

    Terminal detection compares against these, so a session that was
    already ``done`` from a previous turn is not mistaken for this
    delegation finishing instantly."""
    from ..chat import store as chat_store
    row = chat_store.get_session(target_session_id) or {}
    with db.connect() as conn:
        msgs = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_message WHERE session_id = ?",
            (target_session_id,)).fetchone()["n"]
        events = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_event WHERE session_id = ?",
            (target_session_id,)).fetchone()["n"]
    return {"messages": int(msgs), "events": int(events),
            "status": str(row.get("status") or "")}


def _timeout_setting() -> int:
    try:
        from . import store as atlas_store
        value = int(atlas_store.get_settings().get(
            "atlas_delegation_watch_timeout_seconds") or DEFAULT_TIMEOUT_S)
    except Exception:  # noqa: BLE001
        value = DEFAULT_TIMEOUT_S
    return max(60, min(value, 24 * 60 * 60))


def wait_setting() -> float:
    """Bounded in-turn wait for a delegation, in seconds (0 = none)."""
    try:
        from . import store as atlas_store
        value = float(atlas_store.get_settings().get(
            "atlas_delegate_wait_seconds") or DEFAULT_WAIT_S)
    except Exception:  # noqa: BLE001
        value = DEFAULT_WAIT_S
    return max(0.0, min(value, 300.0))


def register(*, operator_session_id: str, target_session_id: str,
             prompt: str, owner: str = "", agent: str = "",
             title: str = "", baseline_messages: int = 0,
             baseline_events: int = 0, baseline_status: str = "",
             timeout_s: int | None = None,
             now: int | None = None) -> dict[str, Any]:
    """Register (or dedupe) a persistent watch. Raises on DB failure —
    callers must then tell the user follow-up is NOT possible."""
    if not operator_session_id or not target_session_id:
        raise ValueError("watch needs operator and target session ids")
    if operator_session_id == target_session_id:
        raise ValueError("Atlas cannot watch its own session")
    ensure()
    ts = int(now if now is not None else _now())
    expires = ts + int(timeout_s if timeout_s is not None
                       else _timeout_setting())
    key = delegation_key(prompt)
    watch_id = "watch_" + uuid.uuid4().hex[:16]
    with db.write_lock() as conn:
        existing = conn.execute(
            "SELECT * FROM atlas_delegation_watch "
            "WHERE operator_session_id = ? AND target_session_id = ? "
            "AND delegation_key = ? "
            "AND status IN ('watching', 'delivering')",
            (operator_session_id, target_session_id, key)).fetchone()
        if existing is not None:
            out = _row_dict(existing)
            out["deduped"] = True
            return out
        conn.execute(
            "INSERT INTO atlas_delegation_watch (id, operator_session_id, "
            "target_session_id, delegation_key, owner, agent, title, "
            "prompt_summary, status, baseline_messages, baseline_events, "
            "baseline_status, created_at, updated_at, expires_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (watch_id, operator_session_id, target_session_id, key, owner,
             agent, (title or "")[:300],
             " ".join((prompt or "").split())[:300], "watching",
             int(baseline_messages), int(baseline_events), baseline_status,
             ts, ts, expires))
    out = get(watch_id) or {"id": watch_id, "status": "watching"}
    out["deduped"] = False
    ensure_service()
    return out


def public(watch: dict[str, Any] | None) -> dict[str, Any]:
    """Model/UI-facing watcher status — the only basis on which Atlas
    may promise follow-up."""
    if not watch:
        return {"registered": False}
    return {
        "registered": watch.get("status") in ACTIVE_STATUSES
        or str(watch.get("status") or "").endswith("_in_turn"),
        "watch_id": watch.get("id"),
        "status": watch.get("status"),
        "expires_at": watch.get("expires_at"),
        "deduped": bool(watch.get("deduped")),
    }


def _update(watch_id: str, **fields: Any) -> None:
    if not fields:
        return
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in fields)
    ensure()
    with db.connect() as conn:
        conn.execute(
            f"UPDATE atlas_delegation_watch SET {cols} WHERE id = ?",
            (*fields.values(), watch_id))


def cancel(watch_id: str, reason: str = "cancelled") -> bool:
    """Cancel one active watch. No delivery: whoever cancelled knows."""
    ensure()
    with db.write_lock() as conn:
        cur = conn.execute(
            "UPDATE atlas_delegation_watch SET status = 'cancelled', "
            "cancel_reason = ?, updated_at = ? WHERE id = ? "
            "AND status = 'watching'",
            (reason[:200], _now(), watch_id))
        return bool(cur.rowcount)


def cancel_for_session(session_id: str, reason: str = "cancelled") -> int:
    """Cancel active watches where the session is target OR operator
    (user/operator cancel, session delete)."""
    if not session_id:
        return 0
    try:
        ensure()
        with db.write_lock() as conn:
            cur = conn.execute(
                "UPDATE atlas_delegation_watch SET status = 'cancelled', "
                "cancel_reason = ?, updated_at = ? "
                "WHERE status = 'watching' AND (target_session_id = ? "
                "OR operator_session_id = ?)",
                (reason[:200], _now(), session_id, session_id))
            return int(cur.rowcount or 0)
    except Exception:  # noqa: BLE001 — cancel paths must not fail on us
        log.exception("watch cancel failed sid=%s", session_id)
        return 0


def cancel_for_target(target_session_id: str,
                      reason: str = "cancelled") -> int:
    if not target_session_id:
        return 0
    try:
        ensure()
        with db.write_lock() as conn:
            cur = conn.execute(
                "UPDATE atlas_delegation_watch SET status = 'cancelled', "
                "cancel_reason = ?, updated_at = ? "
                "WHERE status = 'watching' AND target_session_id = ?",
                (reason[:200], _now(), target_session_id))
            return int(cur.rowcount or 0)
    except Exception:  # noqa: BLE001
        log.exception("watch cancel failed target=%s", target_session_id)
        return 0


def finalize_in_turn(watch_id: str, state: str) -> None:
    """The reply was relayed in the delegating turn: close the watch
    without a duplicate background message/push."""
    status = "completed_in_turn" if state == "done" else "failed_in_turn"
    ensure()
    with db.write_lock() as conn:
        conn.execute(
            "UPDATE atlas_delegation_watch SET status = ?, "
            "result_status = ?, updated_at = ? WHERE id = ? "
            "AND status = 'watching'",
            (status, state, _now(), watch_id))


# ---------------------------------------------------------------------------
# Target state
# ---------------------------------------------------------------------------
def _default_state(watch: dict[str, Any]) -> dict[str, Any]:
    from ..chat import runtime as chat_runtime
    from ..chat import store as chat_store
    target = watch["target_session_id"]
    row = chat_store.get_session(target)
    if row is None:
        return {"exists": False}
    approvals: list[dict[str, Any]] = []
    session = chat_runtime._sessions.get(target)
    if session is not None:
        for approval_id, entry in list(session.pending_approvals.items()):
            payload = entry.get("payload") or {}
            approvals.append({
                "id": approval_id,
                "tool": entry.get("tool") or payload.get("tool_name") or "",
                "detail": str(payload.get("detail") or "")[:500],
                "title": str(payload.get("title") or "")[:300],
            })
    messages = chat_store.list_messages(target)
    new_messages = messages[int(watch.get("baseline_messages") or 0):]
    reply = ""
    for message in reversed(new_messages):
        if message.get("role") == "assistant" and str(
                message.get("content") or "").strip():
            reply = str(message["content"]).strip()
            break
    with db.connect() as conn:
        event_count = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_event WHERE session_id = ?",
            (target,)).fetchone()["n"]
        error_row = conn.execute(
            "SELECT text FROM chat_event WHERE session_id = ? "
            "AND kind = 'error' AND text != '' "
            "ORDER BY rowid DESC LIMIT 1", (target,)).fetchone()
    return {
        "exists": True,
        "busy": chat_runtime.is_busy(target),
        "status": str(row.get("status") or ""),
        "agent": str(row.get("agent") or watch.get("agent") or ""),
        "title": str(row.get("title") or watch.get("title") or ""),
        "approvals": approvals,
        "reply": reply,
        "error": str(error_row["text"])[:1000] if error_row else "",
        "message_count": len(messages),
        "event_count": int(event_count),
    }


def snapshot(watch: dict[str, Any]) -> dict[str, Any]:
    """Normalised target state: running | approval_needed | done |
    failed | missing, with reply/error/approvals."""
    provider = _state_provider or _default_state
    raw = provider(watch) or {}
    if not raw.get("exists", True):
        return {"state": "missing", "approvals": [], "reply": "",
                "error": "", "agent": watch.get("agent") or "",
                "title": watch.get("title") or ""}
    approvals = list(raw.get("approvals") or [])
    busy = bool(raw.get("busy"))
    status = str(raw.get("status") or "")
    progressed = (
        bool(watch.get("seen_running"))
        or int(raw.get("message_count") or 0)
        > int(watch.get("baseline_messages") or 0)
        or int(raw.get("event_count") or 0)
        > int(watch.get("baseline_events") or 0)
        or (status and status != str(watch.get("baseline_status") or ""))
    )
    if approvals:
        state = "approval_needed"
    elif busy or status == "active":
        state = "running"
    elif status in ("done", "failed") and progressed:
        state = status
    elif status in ("done", "failed"):
        # Terminal status predates this delegation (previous turn) and
        # the new turn has not visibly started yet.
        state = "running"
    else:
        state = "running"
    return {
        "state": state,
        "busy": busy,
        "status": status,
        "approvals": approvals,
        "reply": str(raw.get("reply") or ""),
        "error": str(raw.get("error") or ""),
        "agent": str(raw.get("agent") or watch.get("agent") or ""),
        "title": str(raw.get("title") or watch.get("title") or ""),
        "message_count": int(raw.get("message_count") or 0),
        "event_count": int(raw.get("event_count") or 0),
        "progressed": progressed,
    }


# ---------------------------------------------------------------------------
# Delivery: operator message + bell/push + speakable hub frame
# ---------------------------------------------------------------------------
def _push(title: str, body: str, tag: str, ttl: int = 3600) -> None:
    if _push_fn is not None:
        _push_fn(title, body, tag=tag, urgency="high", ttl=ttl)
        return
    from ..chat import push
    push.notify_async(title, body, tag=tag, urgency="high", ttl=ttl)


def _deliver(watch: dict[str, Any], *, state: str, text: str,
             speak_text: str, title: str, tag: str,
             ttl: int = 3600) -> dict[str, Any]:
    """Append + notify + publish one transition. Returns delivery info.

    The caller owns exactly-once claiming (status transitions /
    notified-approval marking); this only performs the side effects.
    A missing operator session means nowhere to append: report
    ``appended=False`` and let the caller cancel the watch."""
    from ..chat import store as chat_store
    from ..chat.events import hub
    operator = watch["operator_session_id"]
    if chat_store.get_session(operator) is None:
        return {"appended": False, "message_id": ""}
    message_id = str(watch.get("message_id") or "")
    if state != "approval_needed" and message_id:
        pass  # half-delivered before a restart: do not append twice
    else:
        row = chat_store.add_message(operator, "assistant", text)
        message_id = str(row.get("id") or "")
    body = " ".join(text.split())[:300]
    try:
        notifications_on = chat_store.get_settings().get(
            "notifications_enabled", "true") == "true"
    except Exception:  # noqa: BLE001
        notifications_on = True
    if notifications_on:
        kind = {"done": "done", "approval_needed": "approval"}.get(
            state, "failed")
        note = chat_store.add_notification(
            kind=kind, title=title, body=body,
            agent=str(watch.get("agent") or ""), session_id=operator)
        hub.publish_event({"t": "notification", **note})
        _push(title, body, tag=tag, ttl=ttl)
    hub.publish_stream_event(operator, {
        "t": "atlas_delegation",
        "sid": operator,
        "watch_id": watch["id"],
        "state": state,
        "agent": watch.get("agent") or "",
        "target_session_id": watch["target_session_id"],
        "message_id": message_id,
        "text": text[:4000],
        "speak_text": speak_text[:600],
    })
    try:
        from ..chat import runtime as chat_runtime
        chat_runtime.notify_sessions_changed(operator)
    except Exception:  # noqa: BLE001
        pass
    return {"appended": True, "message_id": message_id}


def _terminal_text(watch: dict[str, Any], state: str,
                   result_text: str) -> tuple[str, str, str]:
    """(message, speak_text, push_title) for a terminal transition."""
    label = _label(str(watch.get("agent") or ""))
    title = str(watch.get("title") or "").strip()
    where = f" ({title})" if title else ""
    if state == "done":
        reply = (result_text or "").strip()
        message = f"{label} finished the delegated task{where}."
        if reply:
            message += f"\n\n{reply[:6000]}"
            if len(reply) > 6000:
                message += "\n\n[Reply truncated — open the session for the full text.]"
        else:
            message += " It left no reply text; open its session to see what it did."
        speak = f"{label} finished. {' '.join(reply.split())[:300]}".strip()
        return message, speak, f"{label} finished"
    if state == "timeout":
        message = (
            f"I stopped watching the delegated {label} task{where} after "
            f"the watch timeout. The session may still be running — open "
            f"it to check; I will not report back on it again.")
        return message, f"I stopped watching the {label} task.", \
            f"{label} watch timed out"
    error = " ".join((result_text or "").split())[:1000]
    message = f"{label} failed the delegated task{where}."
    if error:
        message += f"\n\n{error}"
    speak = f"{label} failed. {error[:200]}".strip()
    return message, speak, f"{label} failed"


def _deliver_terminal(watch: dict[str, Any]) -> dict[str, Any]:
    state = str(watch.get("result_status") or "failed")
    message, speak, title = _terminal_text(
        watch, state, str(watch.get("result_text") or ""))
    delivered = _deliver(
        watch, state=state, text=message, speak_text=speak, title=title,
        tag=f"atlas-delegation-{watch['id']}")
    if not delivered["appended"]:
        _update(watch["id"], status="cancelled",
                cancel_reason="operator session deleted")
        return {"watch_id": watch["id"], "state": "cancelled"}
    _update(watch["id"], status=state,
            message_id=delivered["message_id"])
    return {"watch_id": watch["id"], "state": state,
            "message_id": delivered["message_id"]}


def notify_approval(watch: dict[str, Any],
                    approvals: list[dict[str, Any]]) -> bool:
    """Deliver approval-needed once per approval id; watch stays live
    so the eventual outcome is still reported."""
    if not approvals:
        return False
    ensure()
    ids = [str(a.get("id") or "") for a in approvals if a.get("id")]
    with db.write_lock() as conn:
        row = conn.execute(
            "SELECT * FROM atlas_delegation_watch WHERE id = ?",
            (watch["id"],)).fetchone()
        if row is None or row["status"] != "watching":
            return False
        current = _row_dict(row)
        notified = list(current.get("notified_approvals") or [])
        fresh = [i for i in ids if i not in notified]
        if not fresh:
            return False
        conn.execute(
            "UPDATE atlas_delegation_watch SET notified_approvals = ?, "
            "updated_at = ? WHERE id = ?",
            (json.dumps((notified + fresh)[-20:]), _now(), watch["id"]))
    label = _label(str(watch.get("agent") or ""))
    first = approvals[0]
    detail = " ".join(str(first.get("title") or first.get("detail")
                          or first.get("tool") or "").split())[:500]
    message = (f"{label} needs your approval to continue the delegated "
               f"task. Open its session and tap the approval card.")
    if detail:
        message += f"\n\n{detail}"
    if len(approvals) > 1:
        message += f"\n\n({len(approvals)} approvals are waiting.)"
    delivered = _deliver(
        current, state="approval_needed", text=message,
        speak_text=f"{label} needs your approval. {detail[:200]}".strip(),
        title=f"{label} needs approval",
        tag=f"atlas-delegation-{watch['id']}-approval-{fresh[0]}",
        ttl=900)
    return bool(delivered["appended"])


# ---------------------------------------------------------------------------
# Polling check + background service
# ---------------------------------------------------------------------------
def check_once(now: int | None = None) -> list[dict[str, Any]]:
    """One watcher pass over active rows. Synchronous (DB + hub +
    fire-and-forget push); the service runs it in a thread."""
    ensure()
    ts = int(now if now is not None else _now())
    with db.connect() as conn:
        rows = [_row_dict(r) for r in conn.execute(
            "SELECT * FROM atlas_delegation_watch "
            "WHERE status IN ('watching', 'delivering') "
            "ORDER BY created_at ASC LIMIT 100")]
    actions: list[dict[str, Any]] = []
    for watch in rows:
        try:
            action = _check_one(watch, ts)
        except Exception:  # noqa: BLE001 — one bad watch must not stall all
            log.exception("delegation watch check failed id=%s", watch["id"])
            action = None
        if action:
            actions.append(action)
    return actions


def _check_one(watch: dict[str, Any], ts: int) -> dict[str, Any] | None:
    if watch["status"] == "delivering":
        # Claimed before a restart/crash: finish the delivery.
        return _deliver_terminal(watch)
    if ts >= int(watch.get("expires_at") or 0):
        if _claim_terminal(watch, "timeout", ""):
            return _deliver_terminal(get(watch["id"]) or watch)
        return None
    snap = snapshot(watch)
    fields: dict[str, Any] = {
        "last_checked_at": ts,
        "check_count": int(watch.get("check_count") or 0) + 1,
    }
    if snap["state"] in ("running", "approval_needed") or snap.get("busy"):
        fields["seen_running"] = 1
    _update(watch["id"], **fields)
    if (snap["state"] == "running" and not snap.get("busy")
            and snap.get("status") in ("idle", "active")
            and ts - int(watch.get("created_at") or ts) > 180):
        # Orphaned: the turn never started, or the dashboard restarted
        # and killed it without a terminal status (reconcile normally
        # flips active -> failed at boot; idle means it never began).
        # A live turn is busy or done/failed, never idle/active+idle
        # for minutes, so report failure instead of watching to timeout.
        if _claim_terminal(
                watch, "failed",
                "the delegated turn did not survive (dashboard "
                "restart or it never started)"):
            return _deliver_terminal(get(watch["id"]) or watch)
        return None
    if snap["state"] == "missing":
        cancel(watch["id"], "target session deleted")
        return {"watch_id": watch["id"], "state": "cancelled"}
    if snap["state"] == "approval_needed":
        if notify_approval(watch, snap["approvals"]):
            return {"watch_id": watch["id"], "state": "approval_needed"}
        return None
    if snap["state"] in ("done", "failed"):
        result = snap["reply"] if snap["state"] == "done" else snap["error"]
        if _claim_terminal(watch, snap["state"], result):
            return _deliver_terminal(get(watch["id"]) or watch)
    return None


def _claim_terminal(watch: dict[str, Any], state: str,
                    result_text: str) -> bool:
    """watching → delivering, atomically: exactly one deliverer wins,
    even across a restart racing the service."""
    ensure()
    with db.write_lock() as conn:
        cur = conn.execute(
            "UPDATE atlas_delegation_watch SET status = 'delivering', "
            "result_status = ?, result_text = ?, updated_at = ? "
            "WHERE id = ? AND status = 'watching'",
            (state, (result_text or "")[:8000], _now(), watch["id"]))
        return bool(cur.rowcount)


def _poll_interval() -> float:
    """Age-based backoff: fast while a short delegation may land,
    slow for long tasks. No watches → idle until woken."""
    try:
        rows = list_watches(active_only=True)
    except Exception:  # noqa: BLE001
        return 5.0
    if not rows:
        return 30.0
    age = max(0, _now() - min(int(r["created_at"]) for r in rows))
    if age < 60:
        return 2.0
    if age < 600:
        return 5.0
    if age < 3600:
        return 15.0
    return 30.0


_service_task: asyncio.Task | None = None
_service_loop: asyncio.AbstractEventLoop | None = None
_wake: asyncio.Event | None = None


async def _service_main() -> None:
    while True:
        try:
            await asyncio.to_thread(check_once)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("delegation watcher pass failed")
        wake = _wake
        try:
            if wake is not None:
                await asyncio.wait_for(wake.wait(), _poll_interval())
                wake.clear()
            else:
                await asyncio.sleep(_poll_interval())
        except TimeoutError:
            pass


def ensure_service() -> bool:
    """Start the background watcher on the running loop if needed.
    Called at dashboard startup (resume) and on every registration."""
    global _service_task, _service_loop, _wake
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if (_service_task is not None and not _service_task.done()
            and _service_loop is loop):
        if _wake is not None:
            _wake.set()
        return True
    _service_loop = loop
    _wake = asyncio.Event()
    _service_task = loop.create_task(_service_main())
    return True


def start_service() -> bool:
    return ensure_service()


async def stop_service() -> None:
    global _service_task, _service_loop, _wake
    task = _service_task
    _service_task = None
    _service_loop = None
    _wake = None
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# Bounded in-turn wait
# ---------------------------------------------------------------------------
async def wait_for(watch: dict[str, Any] | None, task: asyncio.Task,
                   outcome: dict[str, Any], timeout_s: float
                   ) -> dict[str, Any]:
    """Wait up to ``timeout_s`` for a delegation turn, in-turn.

    Event-driven on the task; slices only to notice an approval card
    early (the user should be told now, not after the full wait).
    Returns a snapshot dict. On approval the notification is delivered
    here (message + push + speakable frame) and the watch stays live
    for the final outcome. Cancellation of the Atlas turn propagates;
    the registered watch keeps following up in the background."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        remaining = deadline - time.monotonic()
        if task.done() or remaining <= 0:
            break
        done, _pending = await asyncio.wait(
            {task}, timeout=min(0.5, remaining))
        if done:
            break
        if watch is not None:
            snap = await asyncio.to_thread(snapshot, watch)
            if snap["state"] == "approval_needed":
                await asyncio.to_thread(
                    notify_approval, watch, snap["approvals"])
                return snap
    if watch is not None:
        snap = await asyncio.to_thread(snapshot, watch)
    else:
        snap = {"state": "running", "approvals": [], "reply": "",
                "error": ""}
    if task.done():
        # The turn is over whatever the row says (early-return paths in
        # runtime.send never wrote a terminal status; _start_turn
        # records the outcome).
        if snap["state"] not in ("done", "failed"):
            ok = bool(outcome.get("ok")) and outcome.get("status") == "done"
            snap = {**snap, "state": "done" if ok else "failed",
                    "error": snap.get("error") or str(
                        outcome.get("error") or "")}
        if snap["state"] == "approval_needed":
            snap = {**snap, "state": "failed",
                    "error": snap.get("error") or "turn ended awaiting approval"}
    elif snap["state"] == "approval_needed" and watch is not None:
        await asyncio.to_thread(notify_approval, watch, snap["approvals"])
    return snap
