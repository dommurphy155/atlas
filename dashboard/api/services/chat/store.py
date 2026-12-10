"""Chat workspace persistence — additive tables, created IF NOT EXISTS.

Kept in its own module so ``db.py``'s existing schema is untouched. Imported
from ``db.init_db()`` via one guarded call.
"""
from __future__ import annotations

import time
import uuid
from typing import Any

from ... import db

_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_session (
    id          TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    cwd         TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'idle',
    agent_ref   TEXT NOT NULL DEFAULT '',
    turn_id     TEXT NOT NULL DEFAULT '',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_message (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_message_session ON chat_message(session_id, ts);
-- Normalised agent activity (tool calls, results, status, errors). Kept apart
-- from chat_message so a tool call is never rendered as conversation text.
CREATE TABLE IF NOT EXISTS chat_event (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    turn_id     TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT '',
    text        TEXT NOT NULL DEFAULT '',
    meta        TEXT NOT NULL DEFAULT '',
    seq         INTEGER NOT NULL,
    ts          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_event_session ON chat_event(session_id, seq);
CREATE TABLE IF NOT EXISTS chat_notification (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    agent       TEXT NOT NULL DEFAULT '',
    session_id  TEXT NOT NULL DEFAULT '',
    title       TEXT NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    ts          INTEGER NOT NULL,
    read        INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chat_setting (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
-- Materialised index of on-disk discovered sessions (Stage 4.5): the
-- session list reads ONE table instead of rescanning transcript dirs
-- per request. Refreshed by bounded mtime-ranked discovery scans.
CREATE TABLE IF NOT EXISTS chat_discovered (
    agent       TEXT NOT NULL,
    agent_ref   TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    cwd         TEXT NOT NULL DEFAULT '',
    project     TEXT NOT NULL DEFAULT '',
    resumable   INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (agent, agent_ref)
);
CREATE INDEX IF NOT EXISTS idx_chat_discovered_agent
    ON chat_discovered(agent, updated_at DESC);
CREATE TABLE IF NOT EXISTS chat_meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""


def init_chat_tables() -> None:
    """Create chat tables if absent. Safe to call every boot."""
    with db.connect() as conn:
        conn.executescript(_SCHEMA)
        # Additive migrations for databases created before these columns existed.
        dcols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_discovered)")}
        if "resumable" not in dcols:
            conn.execute("ALTER TABLE chat_discovered ADD COLUMN resumable "
                         "INTEGER NOT NULL DEFAULT 0")
        if "project" not in dcols:
            conn.execute("ALTER TABLE chat_discovered ADD COLUMN project "
                         "TEXT NOT NULL DEFAULT ''")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_session)")}
        if "turn_id" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN turn_id TEXT "
                         "NOT NULL DEFAULT ''")
        # Per-row ownership: sessions are stamped with the creating session
        # cookie so one admin session cannot read/rename another's transcript.
        if "owner" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN owner TEXT "
                         "NOT NULL DEFAULT ''")
        # Ownership migration, gated by chat_meta schema version:
        # runs ONCE (and on version bumps), not a full-table re-stamp in a
        # bare except on every boot. Owners used to be RAW session
        # cookies; they are now the stable persisted admin.owner_key
        # digest (owner_key() below). Legacy ownerless rows are adopted
        # by the single admin here; after this migration
        # may_mutate == owned_by == get filter.
        # v2: owner_key() used to be HMAC(password_hash) — it changed on
        # every password change / Argon2 rehash and orphaned rows. The
        # key is now a stored random secret (security.owner_key backfills
        # the legacy HMAC value once, so pre-v2 stamps stay valid), and
        # this bump re-stamps any row still carrying a stale digest.
        try:
            ver_row = conn.execute(
                "SELECT value FROM chat_meta WHERE key='owner_migration'"
            ).fetchone()
            ver = int(ver_row["value"]) if ver_row else 0
            if ver < 2:
                stable = owner_key()
                if stable:
                    # Adopt legacy ownerless rows + re-stamp any digest
                    # that is not the stable key (single-admin: every row
                    # belongs to the one admin). Only stamp the version
                    # once the key was actually applied — stamping v2
                    # with no admin yet permanently orphans pre-setup rows.
                    conn.execute(
                        "UPDATE chat_session SET owner=? WHERE owner=''",
                        (stable,))
                    conn.execute(
                        "UPDATE chat_session SET owner=? WHERE owner != ?",
                        (stable, stable))
                    conn.execute(
                        "INSERT INTO chat_meta(key,value) VALUES('owner_migration','2') "
                        "ON CONFLICT(key) DO UPDATE SET value='2'")
        except Exception:
            import logging
            logging.getLogger(__name__).warning(
                "chat owner migration failed; will retry next boot", exc_info=True)


def owner_key() -> str:
    """The single stable ownership key for chat rows (single-admin).

    Delegates to ``security.owner_key()``: a random secret persisted on
    the admin row (backfilled once from the legacy HMAC(password_hash)
    derivation for pre-existing installs). It must NEVER be derived from
    the password hash again — password changes and silent Argon2
    rehashes would move the key and orphan every stamped row. This is
    the ONLY derivation: routers/chat._owner_of delegates here after
    validating the session, and the boot migration above uses the same
    function. Returns "" when no admin exists yet (pre-setup) — callers
    fail closed on "".
    """
    try:
        from ... import security as _sec
        return _sec.owner_key()
    except Exception:  # noqa: BLE001 — no admin/DB yet: fail closed
        return ""


def restamp_owner(old_owner: str, new_owner: str) -> int:
    """Re-stamp every chat row from ``old_owner`` to ``new_owner``.

    Called by security.rotate_owner_key() — the single rotation path.
    No-op when either key is empty or they already match. Runs under
    the write lock so a concurrent create cannot stamp the old key
    after the sweep.
    """
    if not old_owner or not new_owner or old_owner == new_owner:
        return 0
    with db.write_lock() as conn:
        cur = conn.execute(
            "UPDATE chat_session SET owner=? WHERE owner=?",
            (new_owner, old_owner))
        return cur.rowcount or 0


def _uid() -> str:
    return uuid.uuid4().hex


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(agent: str, title: str = "", model: str = "",
                   cwd: str = "", owner: str = "",
                   max_active: int | None = None) -> dict[str, Any]:
    sid = _uid()
    ts = _now()
    # write_lock makes (cap check + insert) atomic. When max_active is
    # given, the cap counts rows this owner currently OWNS (created
    # sessions), not merely busy turns — the old router check read
    # busy_ids() outside any lock (TOCTOU) and never bounded creation.
    with db.write_lock() as conn:
        if max_active is not None:
            if not owner:
                # Fail closed: a capped create with no owner identity
                # must never insert unchecked (the old `and owner`
                # escape let empty-owner creates bypass the cap).
                raise ValueError("session limit reached")
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM chat_session WHERE owner=?",
                (owner,)).fetchone()["n"]
            if n >= max_active:
                raise ValueError("session limit reached")
        conn.execute(
            "INSERT INTO chat_session (id,agent,title,model,cwd,status,"
            "agent_ref,created_at,updated_at,owner) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sid, agent, title or f"{agent} session", model, cwd, "idle",
             "", ts, ts, owner),
        )
    return get_session(sid)  # type: ignore[return-value]


def owned_session_count(owner: str) -> int:
    with db.connect() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM chat_session WHERE owner=?",
            (owner,)).fetchone()["n"])


def get_session(sid: str, owner: str = "") -> dict[str, Any] | None:
    """Read one session. When ``owner`` is given, foreign rows are invisible.

    An empty owner keeps the unscoped read for internal callers (discovery,
    the agent runtime) that already hold a session id.
    """
    with db.connect() as conn:
        if owner:
            row = conn.execute("SELECT * FROM chat_session WHERE id=? AND owner=?",
                               (sid, owner)).fetchone()
        else:
            row = conn.execute("SELECT * FROM chat_session WHERE id=?", (sid,)).fetchone()
    if not row:
        return None
    out = dict(row)
    out.pop("owner", None)  # never echo the (hashed) owner back to clients
    return out


def may_mutate(sid: str, owner: str) -> bool:
    """True when ``owner`` may mutate this row via the API.

    Rows stamped with an owner are protected: only that owner may mutate.
    Legacy ownerless rows (created before ownership, or by tests/internal
    callers) remain operable by any authenticated admin — this is a
    single-admin system, and WS subscribability stays stricter (owned_by).
    """
    if not sid or not owner:
        return False
    with db.connect() as conn:
        row = conn.execute("SELECT owner FROM chat_session WHERE id=?",
                           (sid,)).fetchone()
    if row is None:
        return False
    stored = (row["owner"] or "").strip()
    return stored == "" or stored == owner


def owned_by(sid: str, owner: str) -> bool:
    """True when ``owner`` created that session. Fail closed on empty owner."""
    if not sid or not owner:
        return False
    with db.connect() as conn:
        row = conn.execute("SELECT 1 FROM chat_session WHERE id=? AND owner=?",
                           (sid, owner)).fetchone()
    return row is not None


def list_sessions(agent: str | None = None,
                  owner: str = "") -> list[dict[str, Any]]:
    with db.connect() as conn:
        if owner and agent:
            # BOTH predicates: owner alone leaked every agent's sessions
            # into every agent tab (user-confirmed contamination).
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE owner=? AND agent=? "
                "ORDER BY updated_at DESC",
                (owner, agent)).fetchall()
        elif owner:
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE owner=? ORDER BY updated_at DESC",
                (owner,)).fetchall()
        elif agent:
            rows = conn.execute(
                "SELECT * FROM chat_session WHERE agent=? ORDER BY updated_at DESC",
                (agent,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_session ORDER BY updated_at DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d.pop("owner", None)
        out.append(d)
    return out


def touch(sid: str, ts: int | None = None) -> None:
    """Record activity at an explicit time.

    ``updated_at`` otherwise moves for any change (a rename, a status flip), so
    it cannot be used to order by real conversation activity. This sets both,
    with the caller's timestamp when the activity happened elsewhere (a CLI
    turn), so the row sorts by when the conversation actually last moved.
    """
    stamp = int(ts) if ts else _now()
    with db.connect() as conn:
        conn.execute("UPDATE chat_session SET updated_at=? WHERE id=?",
                     (stamp, sid))


def last_activity(sid: str) -> int:
    """Timestamp of the newest stored message, 0 when there are none."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(ts), 0) AS n FROM chat_message "
            "WHERE session_id=?", (sid,)).fetchone()
    return int(row["n"])


_UPDATABLE_SESSION_COLUMNS = frozenset({
    "agent", "title", "model", "cwd", "status", "agent_ref", "turn_id",
    "updated_at",
})
"""Allowlist for update_session(). Column names cannot be bound as SQL
parameters, so interpolating caller-supplied keys was an injection hole
for any key outside this set (e.g. ``owner`` or a crafted identifier).
Anything not listed is rejected loudly instead of silently applied."""


def update_session(sid: str, **fields: Any) -> None:
    if not fields:
        return
    bad = set(fields) - _UPDATABLE_SESSION_COLUMNS
    if bad:
        raise ValueError(
            f"update_session: refusing non-updatable column(s): "
            f"{', '.join(sorted(bad))}")
    fields["updated_at"] = _now()
    cols = ", ".join(f"{k}=?" for k in fields)
    with db.connect() as conn:
        conn.execute(f"UPDATE chat_session SET {cols} WHERE id=?",
                     (*fields.values(), sid))


def delete_session(sid: str, owner: str = "") -> bool:
    """Delete one session. With ``owner``, only that owner's row is removed.

    Returns True when a session row was deleted."""
    with db.write_lock() as conn:
        if owner:
            cur = conn.execute(
                "DELETE FROM chat_session WHERE id=? AND (owner=? OR owner='')",
                (sid, owner))
        else:
            cur = conn.execute(
                "DELETE FROM chat_session WHERE id=?", (sid,))
        if not (cur.rowcount or 0):
            return False
        conn.execute("DELETE FROM chat_message WHERE session_id=?", (sid,))
        conn.execute("DELETE FROM chat_event WHERE session_id=?", (sid,))
    return True


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------
def add_message(session_id: str, role: str, content: str) -> dict[str, Any]:
    mid = _uid()
    ts = _now()
    with db.write_lock() as conn:
        conn.execute(
            "INSERT INTO chat_message (id,session_id,role,content,ts) "
            "VALUES (?,?,?,?,?)", (mid, session_id, role, content, ts))
        # Keep the session's activity clock on the newest message, so ordering
        # reflects real conversation activity rather than the last rename.
        conn.execute("UPDATE chat_session SET updated_at=? WHERE id=?",
                     (ts, session_id))
    return {"id": mid, "session_id": session_id, "role": role,
            "content": content, "ts": ts}


def list_messages(session_id: str, limit: int = 0) -> list[dict[str, Any]]:
    """Messages oldest-first. limit>0 returns the most recent `limit` rows
    (still oldest-first) - the transcript endpoint's tail bound."""
    with db.connect() as conn:
        if limit and limit > 0:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM chat_message WHERE session_id=? "
                "ORDER BY rowid DESC LIMIT ?) ORDER BY rowid ASC",
                (session_id, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_message WHERE session_id=? ORDER BY rowid ASC",
                (session_id,)).fetchall()
    return [dict(r) for r in rows]


def delete_messages(session_id: str, role: str) -> None:
    """Drop stored rows for one role — used to undo an optimistic user row."""
    with db.connect() as conn:
        conn.execute("DELETE FROM chat_message WHERE session_id=? AND role=?",
                     (session_id, role))


def dedupe_messages(session_id: str) -> int:
    """Collapse identical CONSECUTIVE rows, keeping the earliest.

    A retried turn can persist the same prompt twice in a row; the
    transcript must show it once. The previous version deduped globally by
    (role, content), deleting legitimate repeats ("yes" in two different
    turns) forever. Consecutive-only scope fixes that.
    """
    removed = 0
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id, role, content FROM chat_message WHERE session_id=? "
            "ORDER BY rowid ASC", (session_id,)).fetchall()
        prev_key = None
        for r in rows:
            key = (r["role"], r["content"])
            if key == prev_key:
                conn.execute("DELETE FROM chat_message WHERE id=?", (r["id"],))
                removed += 1
            else:
                prev_key = key
    return removed


# ---------------------------------------------------------------------------
# Events — normalised agent activity, ordered per session
# ---------------------------------------------------------------------------
def add_event(session_id: str, kind: str, text: str = "", name: str = "",
              status: str = "", meta: str = "", turn_id: str = "",
              seq: int | None = None) -> dict[str, Any]:
    """Append one event.

    ``seq`` is allocated inside the write transaction (``MAX(seq)+1`` under the
    same lock that inserts), so two concurrent writers cannot read the same
    maximum and produce a duplicate sequence number.
    """
    eid = _uid()
    ts = _now()
    with db.write_lock() as conn:
        if seq is None:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS n FROM chat_event "
                "WHERE session_id=?", (session_id,)).fetchone()
            seq = int(row["n"]) + 1
        conn.execute(
            "INSERT INTO chat_event (id,session_id,turn_id,kind,name,status,"
            "text,meta,seq,ts) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (eid, session_id, turn_id, kind, name, status, text, meta, seq, ts))
    return {"id": eid, "session_id": session_id, "turn_id": turn_id,
            "kind": kind, "name": name, "status": status, "text": text,
            "meta": meta, "seq": seq, "ts": ts}


def list_events(session_id: str, after_seq: int = 0,
                limit: int = 0) -> list[dict[str, Any]]:
    with db.connect() as conn:
        if limit and limit > 0:
            rows = conn.execute(
                "SELECT * FROM chat_event WHERE session_id=? AND seq>? "
                "ORDER BY seq ASC LIMIT ?",
                (session_id, after_seq, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_event WHERE session_id=? AND seq>? "
                "ORDER BY seq ASC",
                (session_id, after_seq)).fetchall()
    return [dict(r) for r in rows]


def clear_events(session_id: str) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM chat_event WHERE session_id=?", (session_id,))


def active_sessions() -> list[str]:
    """Session ids whose last turn never reported a terminal status."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id FROM chat_session WHERE status='active'").fetchall()
    return [r["id"] for r in rows]


def reconcile_active(exclude: set | None = None) -> int:
    """Flip orphaned ``active`` rows to ``failed``. Returns how many changed.

    ``exclude`` holds sessions a live turn is driving in this process: their
    row is legitimately ``active`` and must not be reaped at boot.
    """
    skip = exclude or set()
    changed = 0
    for sid in active_sessions():
        if sid in skip:
            continue
        update_session(sid, status="failed", turn_id="")
        changed += 1
    return changed


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
def add_notification(kind: str, title: str, body: str = "", agent: str = "",
                     session_id: str = "") -> dict[str, Any]:
    nid = _uid()
    ts = _now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO chat_notification (id,kind,agent,session_id,title,body,"
            "ts,read) VALUES (?,?,?,?,?,?,?,0)",
            (nid, kind, agent, session_id, title, body, ts))
    return {"id": nid, "kind": kind, "agent": agent, "session_id": session_id,
            "title": title, "body": body, "ts": ts, "read": 0}


def list_notifications(limit: int = 50) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_notification ORDER BY ts DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def mark_notifications_read(ids: list[str] | None = None) -> None:
    with db.connect() as conn:
        if ids:
            q = ",".join("?" for _ in ids)
            conn.execute(f"UPDATE chat_notification SET read=1 WHERE id IN ({q})",
                         tuple(ids))
        else:
            conn.execute("UPDATE chat_notification SET read=1")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
_SETTING_DEFAULTS = {
    "chat_default_agent": "claude",
    "chat_max_active": "8",
    "terminal_max": "6",
    "chat_session_retention_days": "30",
    "terminal_shell": "",
    "terminal_require_reauth": "true",
    # How much rope agents get: full | workspace | readonly. Product default is
    # full — an agent that cannot act is worse than no agent — but an operator
    # can tighten it without a code change.
    "chat_permission_mode": "full",
    "notifications_enabled": "true",
}


def prune(keep_days: int | None = None) -> int:
    """Delete sessions older than the retention window. Returns rows removed.

    The retention setting existed with no consumer, so old conversations
    accumulated forever.
    """
    days = keep_days
    if days is None:
        try:
            days = int(get_settings().get("chat_session_retention_days", "30"))
        except (TypeError, ValueError):
            days = 30
    if days <= 0:
        return 0
    cutoff = _now() - days * 86400
    removed = 0
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id FROM chat_session WHERE updated_at < ?", (cutoff,)).fetchall()
        for r in rows:
            conn.execute("DELETE FROM chat_message WHERE session_id=?", (r["id"],))
            conn.execute("DELETE FROM chat_event WHERE session_id=?", (r["id"],))
            conn.execute("DELETE FROM chat_session WHERE id=?", (r["id"],))
            removed += 1
    return removed


def replace_discovered(agent: str, rows: list[dict[str, Any]]) -> None:
    """Replace the discovered-session index for one agent (bounded refresh)."""
    with db.write_lock() as conn:
        conn.execute("DELETE FROM chat_discovered WHERE agent=?", (agent,))
        conn.executemany(
            "INSERT OR REPLACE INTO chat_discovered "
            "(agent, agent_ref, title, cwd, project, resumable, updated_at) "
            "VALUES (?,?,?,?,?,?,?)",
            [(r.get("agent", agent), r.get("id", ""), r.get("title", ""),
              r.get("cwd", ""), r.get("project", ""),
              1 if r.get("resumable") else 0,
              int(r.get("updated_at", 0) or 0)) for r in rows
             if r.get("id")],
        )


def list_discovered(agent: str | None = None) -> list[dict[str, Any]]:
    """Indexed discovered sessions, newest activity first."""
    with db.connect() as conn:
        if agent:
            rows = conn.execute(
                "SELECT * FROM chat_discovered WHERE agent=? "
                "ORDER BY updated_at DESC", (agent,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM chat_discovered ORDER BY updated_at DESC"
            ).fetchall()
    return [dict(r) for r in rows]


def max_event_seq(session_id: str) -> int:
    """Persisted seq ceiling for one session (hub seeding, Stage 4.3)."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS n FROM chat_event WHERE session_id=?",
            (session_id,)).fetchone()
    return int(row["n"]) if row else 0


def get_settings() -> dict[str, str]:
    out = dict(_SETTING_DEFAULTS)
    with db.connect() as conn:
        for row in conn.execute("SELECT key,value FROM chat_setting").fetchall():
            out[row["key"]] = row["value"]
    return out


def set_settings(updates: dict[str, str]) -> dict[str, str]:
    with db.connect() as conn:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO chat_setting (key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    return get_settings()
