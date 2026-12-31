"""Chat workspace persistence — additive tables, created IF NOT EXISTS.

Kept in its own module so ``db.py``'s existing schema is untouched. Imported
from ``db.init_db()`` via one guarded call.
"""
from __future__ import annotations

import json
import sqlite3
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
    permission_mode TEXT NOT NULL DEFAULT '',
    effort      TEXT NOT NULL DEFAULT '',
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
-- Web Push (PWA closed-app notifications): one row per browser/device
-- subscription, plus the server's VAPID keypair. The private key is
-- deliberately NOT in chat_setting — get_settings() returns every
-- setting to the client.
CREATE TABLE IF NOT EXISTS chat_push_subscription (
    endpoint    TEXT PRIMARY KEY,
    p256dh      TEXT NOT NULL,
    auth        TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_push_vapid (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    private_pem TEXT NOT NULL,
    public_b64  TEXT NOT NULL
);
"""


def init_chat_tables() -> None:
    """Create chat tables if absent. Safe to call every boot."""
    with db.connect() as conn:
        conn.executescript(_SCHEMA)
        # Cascade deletes without rebuilding pre-existing tables for FKs:
        # triggers give ON DELETE CASCADE semantics for chat children even
        # on databases created before any FK existed.
        conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS trg_chat_session_cascade
        AFTER DELETE ON chat_session BEGIN
            DELETE FROM chat_message WHERE session_id = OLD.id;
            DELETE FROM chat_event WHERE session_id = OLD.id;
        END;
        """)
        # Additive migrations for databases created before these columns existed.
        dcols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_discovered)")}
        if "resumable" not in dcols:
            conn.execute("ALTER TABLE chat_discovered ADD COLUMN resumable "
                         "INTEGER NOT NULL DEFAULT 0")
        if "project" not in dcols:
            conn.execute("ALTER TABLE chat_discovered ADD COLUMN project "
                         "TEXT NOT NULL DEFAULT ''")
        # Message -> turn linkage (edit/retry truncation): user and
        # assistant rows of one turn share the runtime turn_id, so a
        # rewind can delete exactly that turn's events. Legacy rows
        # keep '' and truncation falls back to timestamps for them.
        mcols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_message)")}
        if "turn_id" not in mcols:
            conn.execute("ALTER TABLE chat_message ADD COLUMN turn_id TEXT "
                         "NOT NULL DEFAULT ''")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(chat_session)")}
        if "turn_id" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN turn_id TEXT "
                         "NOT NULL DEFAULT ''")
        # Per-session permission mode (ask | approve_for_me | full).
        # '' on pre-existing rows resolves to the global default at
        # read/turn time, never silently to full.
        if "permission_mode" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN "
                         "permission_mode TEXT NOT NULL DEFAULT ''")
        if "effort" not in cols:
            conn.execute("ALTER TABLE chat_session ADD COLUMN "
                         "effort TEXT NOT NULL DEFAULT ''")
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
        # One owned row per discovered conversation: a partial unique index
        # on non-empty agent_ref makes concurrent adoption claim atomically
        # instead of double-creating (and double-running) the same CLI
        # session. Pre-existing duplicates keep the earliest row's ref;
        # later rows keep their history but lose the claim.
        try:
            conn.execute(
                "UPDATE chat_session SET agent_ref='' WHERE agent_ref != '' "
                "AND rowid NOT IN (SELECT MIN(rowid) FROM chat_session "
                "WHERE agent_ref != '' GROUP BY agent, agent_ref)")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_session_agent_ref "
                "ON chat_session(agent, agent_ref) WHERE agent_ref != ''")
        except Exception:
            import logging
            logging.getLogger(__name__).warning(
                "chat agent_ref unique index failed; will retry next boot",
                exc_info=True)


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
# Permission modes
# ---------------------------------------------------------------------------
# The three user-facing modes, in menu order. Legacy global values map
# onto them: workspace/readonly were "ask-ish" restrictions, full is full.
PERMISSION_MODES = ("ask", "approve_for_me", "full")
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def normalize_effort(value: str | None) -> str:
    e=(value or '').strip().lower()
    return e if e in EFFORT_LEVELS else ''
_LEGACY_PERMISSION_MODES = {"workspace": "ask", "readonly": "ask",
                            "manual": "ask", "auto": "approve_for_me"}


def normalize_permission_mode(value: str | None,
                              default: str = "approve_for_me") -> str:
    mode = (value or "").strip().lower()
    mode = _LEGACY_PERMISSION_MODES.get(mode, mode)
    return mode if mode in PERMISSION_MODES else default


def default_permission_mode() -> str:
    """Mode for a NEW session: the operator's global setting when they
    set one, otherwise approve_for_me (each harness's modern default).
    Full is never the shipped default."""
    try:
        return normalize_permission_mode(
            get_settings().get("chat_permission_mode"))
    except Exception:  # noqa: BLE001 — settings unavailable pre-init
        return "approve_for_me"


def session_permission_mode(sess: dict | None,
                            default: str | None = None) -> str:
    """Effective mode for a session row (''/legacy -> global default).

    Lane B: the default used to be evaluated eagerly on EVERY call —
    a settings DB read per row of the session list (measured ~3ms x
    page size, the bulk of a warm list request). Now the default is
    only resolved when the row actually needs it, and list callers
    resolve it once and pass it in."""
    raw = ((sess or {}).get("permission_mode") or "").strip().lower()
    raw = _LEGACY_PERMISSION_MODES.get(raw, raw)
    if raw in PERMISSION_MODES:
        return raw
    return default if default in PERMISSION_MODES \
        else default_permission_mode()


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(agent: str, title: str = "", model: str = "",
                   cwd: str = "", owner: str = "",
                   max_active: int | None = None,
                   permission_mode: str = "", effort: str = "") -> dict[str, Any]:
    sid = _uid()
    ts = _now()
    # Bound row fields regardless of caller (router also validates).
    agent = (agent or "")[:32]
    title = (title or "")[:300]
    model = (model or "")[:200]
    cwd = (cwd or "")[:4096]
    mode = (normalize_permission_mode(permission_mode,
                                      default_permission_mode())
            if permission_mode else default_permission_mode())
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
            # chat_max_active bounds ACTIVE turns, not all history:
            # counting every owned row 429'd new sessions forever once a
            # user had `cap` past conversations.
            n = conn.execute(
                "SELECT COUNT(*) AS n FROM chat_session "
                "WHERE owner=? AND status='active'",
                (owner,)).fetchone()["n"]
            if n >= max_active:
                raise ValueError("session limit reached")
        conn.execute(
            "INSERT INTO chat_session (id,agent,title,model,cwd,status,"
            "agent_ref,created_at,updated_at,owner,permission_mode,effort) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, agent, title or f"{agent} session", model, cwd, "idle",
             "", ts, ts, owner, mode, normalize_effort(effort)),
        )
    return get_session(sid)  # type: ignore[return-value]


def get_by_agent_ref(agent_ref: str, agent: str = "") -> dict[str, Any] | None:
    """Owned row claiming ``agent_ref`` (adopted discovered session), if any."""
    if not agent_ref:
        return None
    with db.connect() as conn:
        if agent:
            row = conn.execute(
                "SELECT * FROM chat_session WHERE agent=? AND agent_ref=?",
                (agent, agent_ref)).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM chat_session WHERE agent_ref=? LIMIT 1",
                (agent_ref,)).fetchone()
    if not row:
        return None
    out = dict(row)
    out.pop("owner", None)
    return out


def adopt_session(agent: str, title: str, cwd: str, owner: str,
                  agent_ref: str,
                  max_active: int | None = None,
                  permission_mode: str = "") -> dict[str, Any]:
    """Atomically claim a discovered session for ``owner``.

    The claim (check-by-agent_ref + insert with the ref already stamped)
    runs under the write lock and is backstopped by the partial unique
    index, so two concurrent sends to the same discovered id get the SAME
    row (one then wins try_begin, the other 409s) instead of two rows
    resuming — and double-running — one CLI conversation.
    Raises ValueError("session limit reached") at the active cap and
    PermissionError when another owner already claimed the ref.
    """
    if not owner or not agent_ref:
        raise PermissionError("unknown session")
    agent = (agent or "")[:32]
    title = (title or "")[:300]
    cwd = (cwd or "")[:4096]
    agent_ref = agent_ref[:256]
    mode = (normalize_permission_mode(permission_mode,
                                      default_permission_mode())
            if permission_mode else default_permission_mode())
    try:
        with db.write_lock() as conn:
            row = conn.execute(
                "SELECT * FROM chat_session WHERE agent=? AND agent_ref=?",
                (agent, agent_ref)).fetchone()
            if row is not None:
                if not _is_owner(dict(row).get("owner") or "", owner):
                    raise PermissionError("unknown session")
                sid = row["id"]
            else:
                if max_active is not None:
                    n = conn.execute(
                        "SELECT COUNT(*) AS n FROM chat_session "
                        "WHERE owner=? AND status='active'",
                        (owner,)).fetchone()["n"]
                    if n >= max_active:
                        raise ValueError("session limit reached")
                sid = _uid()
                ts = _now()
                conn.execute(
                    "INSERT INTO chat_session (id,agent,title,model,cwd,"
                    "status,agent_ref,created_at,updated_at,owner,"
                    "permission_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (sid, agent, title or f"{agent} session", "", cwd,
                     "idle", agent_ref, ts, ts, owner, mode))
    except sqlite3.IntegrityError:
        # Lost a race against a writer outside the lock (unique index):
        # re-fetch the winner's row instead of erroring/double-running.
        existing = get_by_agent_ref(agent_ref, agent)
        if existing is None:
            raise
        if not may_mutate(existing["id"], owner):
            raise PermissionError("unknown session") from None
        return existing
    return get_session(sid)  # type: ignore[return-value]


def prune_empty_sessions(max_age_seconds: int = 3600) -> int:
    """Delete abandoned empty sessions. Returns rows removed.

    An empty session is an owned row with no messages and no agent_ref
    (adopted history rows carry a ref and are real conversations even
    before Atlas stores a message for them). The dashboard no longer
    creates a row for an unsent chat at all, but rows created by older
    clients / direct API calls must not accumulate: the session list
    filters them out immediately, and this removes them once they are
    older than ``max_age_seconds`` — a generous grace window for the
    create-then-send gap of any client that still creates first, so a
    session about to receive its first message is never deleted.
    Sessions with messages are never touched; neither are active ones.
    """
    cutoff = _now() - max(0, int(max_age_seconds))
    with db.write_lock() as conn:
        cur = conn.execute(
            "DELETE FROM chat_session WHERE agent_ref='' "
            "AND status != 'active' AND created_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM chat_message m "
            "                WHERE m.session_id = chat_session.id)",
            (cutoff,))
        return cur.rowcount or 0


def owned_session_count(owner: str) -> int:
    with db.connect() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM chat_session WHERE owner=?",
            (owner,)).fetchone()["n"])


def _is_owner(stored: str, owner: str) -> bool:
    """Single ownership predicate shared by get/may_mutate/owned_by/delete.

    Fail closed: empty owner never owns; a foreign stamp never owns. A
    legacy ownerless row belongs only to the stable single-admin key
    (the boot migration stamps it to that key; until then only that exact
    identity may touch it) — previously may_mutate let ANY authenticated
    caller mutate ownerless rows while owned_by/WS denied everyone.
    """
    if not owner:
        return False
    stored = (stored or "").strip()
    if stored:
        return stored == owner
    stable = owner_key()
    return bool(stable) and owner == stable


def get_session(sid: str, owner: str = "") -> dict[str, Any] | None:
    """Read one session. When ``owner`` is given, foreign rows are invisible.

    An empty owner keeps the unscoped read for internal callers (discovery,
    the agent runtime) that already hold a session id.
    """
    with db.read_connect() as conn:
        row = conn.execute("SELECT * FROM chat_session WHERE id=?", (sid,)).fetchone()
    if not row:
        return None
    if owner and not _is_owner(dict(row).get("owner") or "", owner):
        return None
    out = dict(row)
    out.pop("owner", None)  # never echo the (hashed) owner back to clients
    return out


def may_mutate(sid: str, owner: str) -> bool:
    """True when ``owner`` may mutate this row via the API.

    Same predicate as owned_by()/get_session(owner=): fail closed on
    empty/foreign owners; ownerless legacy rows only for the stable
    single-admin key (see _is_owner).
    """
    if not sid or not owner:
        return False
    with db.connect() as conn:
        row = conn.execute("SELECT owner FROM chat_session WHERE id=?",
                           (sid,)).fetchone()
    if row is None:
        return False
    return _is_owner(dict(row).get("owner") or "", owner)


def owned_by(sid: str, owner: str) -> bool:
    """True when ``owner`` owns that session. Fail closed on empty owner."""
    return may_mutate(sid, owner)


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


def search_sessions(owner: str, query: str, agent: str = "",
                    limit: int = 30) -> list[dict[str, Any]]:
    """Title + message-content search over the caller's owned sessions.

    Bounded by design: query capped, result count capped, one snippet per
    session (first matching message, excerpted around the hit). LIKE
    wildcards in the query are escaped so ``%`` searches literally.
    Discovered history transcripts are not in this DB, so they are not
    content-searched here (the UI still title-matches them locally).
    """
    q = (query or "").strip()[:200]
    if len(q) < 2 or not owner:
        return []
    limit = max(1, min(int(limit or 30), 50))
    pat = "%" + q.replace("\\", "\\\\").replace("%", "\\%") \
        .replace("_", "\\_") + "%"
    owner_pred = ("(s.owner = ? OR s.owner = '')"
                  if _is_owner("", owner) else "s.owner = ?")
    sql = (
        "SELECT s.*, COALESCE((SELECT MAX(ts) FROM chat_message m "
        "WHERE m.session_id = s.id), s.updated_at) AS activity_at "
        f"FROM chat_session s WHERE {owner_pred} "
        "AND (s.agent_ref != '' OR EXISTS (SELECT 1 FROM chat_message m "
        "WHERE m.session_id = s.id)) "
        "AND (LOWER(s.title) LIKE LOWER(?) ESCAPE '\\' OR EXISTS ("
        "SELECT 1 FROM chat_message m WHERE m.session_id = s.id "
        "AND LOWER(m.content) LIKE LOWER(?) ESCAPE '\\'))"
    )
    params: list[Any] = [owner, pat, pat]
    if agent:
        sql += " AND s.agent = ?"
        params.append(agent)
    sql += " ORDER BY activity_at DESC LIMIT ?"
    params.append(limit)
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(sql, params)]
        for row in rows:
            row.pop("owner", None)
            row["permission_mode"] = session_permission_mode(row)
            title_hit = q.lower() in (row.get("title") or "").lower()
            row["match"] = "title" if title_hit else "content"
            row["snippet"] = ""
            hit = conn.execute(
                "SELECT role, content FROM chat_message WHERE session_id=? "
                "AND LOWER(content) LIKE LOWER(?) ESCAPE '\\' "
                "ORDER BY ts ASC LIMIT 1", (row["id"], pat)).fetchone()
            if hit:
                content = str(hit["content"] or "")
                at = content.lower().find(q.lower())
                if at >= 0:
                    lo = max(0, at - 60)
                    hi = min(len(content), at + len(q) + 80)
                    row["snippet"] = (
                        ("…" if lo else "")
                        + " ".join(content[lo:hi].split())
                        + ("…" if hi < len(content) else ""))
                    row["match"] = "content" if not title_hit else "title+content"
    return rows


def session_usage(session_id: str) -> dict[str, Any]:
    """Aggregate provider-reported usage from stored done events.

    Only turns whose provider reported usage contribute; ``has_usage``
    is False (and cost None) when nothing was ever reported, so the UI
    can show an honest dash instead of zeros dressed as data.
    """
    out: dict[str, Any] = {
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
        "cache_creation_tokens": 0, "cost_usd": None, "turns": 0,
        "has_usage": False}
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT meta FROM chat_event WHERE session_id=? AND kind='done' "
            "AND meta != '' ORDER BY seq ASC LIMIT 5000",
            (session_id,)).fetchall()
    for r in rows:
        try:
            payload = json.loads(r["meta"] or "{}")
        except ValueError:
            continue
        usage = payload.get("usage") if isinstance(payload, dict) else None
        if not isinstance(usage, dict):
            continue
        counted = False
        for key in ("input_tokens", "output_tokens", "cache_read_tokens",
                    "cache_creation_tokens"):
            v = usage.get(key)
            if isinstance(v, (int, float)) and v > 0:
                out[key] += int(v)
                counted = True
        cost = payload.get("cost_usd")
        if isinstance(cost, (int, float)) and cost > 0:
            out["cost_usd"] = (out["cost_usd"] or 0.0) + float(cost)
            counted = True
        if counted:
            out["turns"] += 1
            out["has_usage"] = True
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
    "updated_at", "permission_mode",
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
            # Ownerless rows only for the stable admin key (_is_owner),
            # not for any caller who happens to pass an owner string.
            if _is_owner("", owner):
                cur = conn.execute(
                    "DELETE FROM chat_session WHERE id=? "
                    "AND (owner=? OR owner='')", (sid, owner))
            else:
                cur = conn.execute(
                    "DELETE FROM chat_session WHERE id=? AND owner=?",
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
def add_message(session_id: str, role: str, content: str,
                turn_id: str = "") -> dict[str, Any]:
    mid = _uid()
    ts = _now()
    content = (content or "")[:1_000_000]
    with db.write_lock() as conn:
        # No orphan resurrection: a turn finishing after its session was
        # deleted must not recreate child rows for a gone session.
        cur = conn.execute(
            "INSERT INTO chat_message (id,session_id,role,content,ts,turn_id) "
            "SELECT ?,?,?,?,?,? WHERE EXISTS "
            "(SELECT 1 FROM chat_session WHERE id=?)",
            (mid, session_id, role, content, ts, turn_id, session_id))
        if not (cur.rowcount or 0):
            return {"id": mid, "session_id": session_id, "role": role,
                    "content": content, "ts": ts, "turn_id": turn_id}
        # Keep the session's activity clock on the newest message, so ordering
        # reflects real conversation activity rather than the last rename.
        conn.execute("UPDATE chat_session SET updated_at=? WHERE id=?",
                     (ts, session_id))
    return {"id": mid, "session_id": session_id, "role": role,
            "content": content, "ts": ts, "turn_id": turn_id}


def get_message(session_id: str, message_id: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_message WHERE session_id=? AND id=?",
            (session_id, message_id)).fetchone()
    return dict(row) if row else None


def update_message(session_id: str, message_id: str, content: str,
                   turn_id: str = "") -> bool:
    """Replace one message's content in place (edit-and-resend reuses
    the row: no duplicate bubble, same position in the transcript)."""
    with db.write_lock() as conn:
        cur = conn.execute(
            "UPDATE chat_message SET content=?, turn_id=?, ts=? "
            "WHERE session_id=? AND id=?",
            ((content or "")[:1_000_000], turn_id, _now(),
             session_id, message_id))
        return bool(cur.rowcount)


def truncate_from(session_id: str, message_id: str) -> dict[str, Any] | None:
    """Rewind the stored conversation to ``message_id`` (kept).

    Deletes every message after the target and every event belonging
    to the target's turn or later turns, atomically. Event selection:
    turn_id linkage when present (exact); legacy rows without it fall
    back to ``ts >= target.ts`` (second granularity — a same-second
    prior-turn event can be swept, which is the honest limit of the
    old schema). Returns prior/target/removed counts, or None when
    the target is not in this session.
    """
    with db.write_lock() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT rowid AS _rowid, * FROM chat_message "
            "WHERE session_id=? ORDER BY rowid ASC", (session_id,))]
        idx = next((i for i, r in enumerate(rows)
                    if r["id"] == message_id), None)
        if idx is None:
            return None
        prior, target, later = rows[:idx], rows[idx], rows[idx + 1:]
        turn_ids = {r.get("turn_id") or "" for r in [target, *later]} - {""}
        prior_turns = {r.get("turn_id") or "" for r in prior} - {""}
        removed_events = 0
        if turn_ids:
            marks = ",".join("?" * len(turn_ids))
            cur = conn.execute(
                f"DELETE FROM chat_event WHERE session_id=? "
                f"AND turn_id IN ({marks})",
                (session_id, *sorted(turn_ids)))
            removed_events += cur.rowcount or 0
            # Orphan legacy events after the target (no turn linkage,
            # not part of a surviving turn).
            cur = conn.execute(
                "DELETE FROM chat_event WHERE session_id=? AND turn_id='' "
                "AND ts > ?", (session_id, int(target["ts"])))
            removed_events += cur.rowcount or 0
        else:
            # Fully legacy transcript: timestamp is all we have. Never
            # delete events stamped with a surviving prior turn.
            if prior_turns:
                marks = ",".join("?" * len(prior_turns))
                cur = conn.execute(
                    f"DELETE FROM chat_event WHERE session_id=? AND ts>=? "
                    f"AND turn_id NOT IN ({marks})",
                    (session_id, int(target["ts"]), *sorted(prior_turns)))
            else:
                cur = conn.execute(
                    "DELETE FROM chat_event WHERE session_id=? AND ts>=?",
                    (session_id, int(target["ts"])))
            removed_events += cur.rowcount or 0
        cur = conn.execute(
            "DELETE FROM chat_message WHERE session_id=? AND rowid > ?",
            (session_id, target["_rowid"]))
        removed_messages = cur.rowcount or 0
        for r in rows:
            r.pop("_rowid", None)
        return {"prior": prior, "target": target, "later": later,
                "removed_messages": removed_messages,
                "removed_events": removed_events}


def list_messages(session_id: str, limit: int = 0) -> list[dict[str, Any]]:
    """Messages oldest-first. limit>0 returns the most recent `limit` rows
    (still oldest-first) - the transcript endpoint's tail bound."""
    with db.read_connect() as conn:
        if limit and limit > 0:
            # Carry rowid through the subquery explicitly: ordering the
            # outer query by bare `rowid` used the subquery's synthetic
            # rowid and returned the tail REVERSED (assistant before
            # its user message), which edit/retry indexing cannot use.
            rows = conn.execute(
                "SELECT * FROM (SELECT rowid AS _rowid, * FROM chat_message "
                "WHERE session_id=? ORDER BY rowid DESC LIMIT ?) "
                "ORDER BY _rowid ASC",
                (session_id, limit)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d.pop("_rowid", None)
                out.append(d)
            return out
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

    Bounded to the newest rows: the duplicate this guards against (a
    retried turn persisting the same prompt twice) is always at the tail,
    so scanning the whole transcript after every turn was O(history) for
    no benefit. One extra row is fetched so a pair straddling the window
    edge is still seen.
    """
    removed = 0
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id, role, content FROM chat_message WHERE session_id=? "
            "ORDER BY rowid DESC LIMIT 51", (session_id,)).fetchall()
        prev_key = None
        for r in reversed(rows):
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
        text = (text or "")[:65536]
        meta = (meta or "")[:65536]
        conn.execute(
            "INSERT INTO chat_event (id,session_id,turn_id,kind,name,status,"
            "text,meta,seq,ts) SELECT ?,?,?,?,?,?,?,?,?,? "
            "WHERE EXISTS (SELECT 1 FROM chat_session WHERE id=?)",
            (eid, session_id, turn_id, kind, name, status, text, meta, seq,
             ts, session_id))
    return {"id": eid, "session_id": session_id, "turn_id": turn_id,
            "kind": kind, "name": name, "status": status, "text": text,
            "meta": meta, "seq": seq, "ts": ts}


def list_events(session_id: str, after_seq: int = 0,
                limit: int = 0) -> list[dict[str, Any]]:
    """Events oldest-first. With a cursor, the next ``limit`` after it;
    without one, the LATEST ``limit`` (still oldest-first) — returning the
    oldest 1000 hid the current turn of any long session."""
    limit = max(0, min(int(limit or 0), 5000))
    with db.read_connect() as conn:
        if limit and after_seq:
            rows = conn.execute(
                "SELECT * FROM chat_event WHERE session_id=? AND seq>? "
                "ORDER BY seq ASC LIMIT ?",
                (session_id, after_seq, limit)).fetchall()
        elif limit:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM chat_event WHERE session_id=? "
                "ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
                (session_id, limit)).fetchall()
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
    title = (title or "")[:300]
    body = (body or "")[:1000]
    with db.write_lock() as conn:
        # Dedupe: identical notification inside 10 minutes is the same
        # event re-emitted (reconnect/replay spam filled the bell with
        # 50 copies). Return the existing row; do not insert or re-badge.
        dup = conn.execute(
            "SELECT * FROM chat_notification WHERE kind=? AND agent=? "
            "AND session_id=? AND title=? AND body=? AND ts>=? "
            "ORDER BY ts DESC LIMIT 1",
            (kind, agent, session_id, title, body, ts - 600)).fetchone()
        if dup is not None:
            return dict(dup)
        conn.execute(
            "INSERT INTO chat_notification (id,kind,agent,session_id,title,body,"
            "ts,read) VALUES (?,?,?,?,?,?,?,0)",
            (nid, kind, agent, session_id, title, body, ts))
        # Prune: notifications were never deleted. Drop read rows older
        # than 30 days and cap the table at the newest 500.
        conn.execute(
            "DELETE FROM chat_notification WHERE read=1 AND ts < ?",
            (ts - 30 * 86400,))
        conn.execute(
            "DELETE FROM chat_notification WHERE id NOT IN "
            "(SELECT id FROM chat_notification ORDER BY ts DESC, rowid DESC "
            "LIMIT 500)")
    return {"id": nid, "kind": kind, "agent": agent, "session_id": session_id,
            "title": title, "body": body, "ts": ts, "read": 0}


def list_notifications(limit: int = 50) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit or 50), 200))
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_notification ORDER BY ts DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def mark_notifications_read(ids: list[str] | None = None) -> None:
    ids = list(ids)[:500] if ids else ids
    with db.connect() as conn:
        if ids:
            q = ",".join("?" for _ in ids)
            conn.execute(f"UPDATE chat_notification SET read=1 WHERE id IN ({q})",
                         tuple(ids))
        else:
            conn.execute("UPDATE chat_notification SET read=1")


# ---------------------------------------------------------------------------
# Web Push subscriptions + VAPID keypair (see push.py)
# ---------------------------------------------------------------------------
def push_subscribe(endpoint: str, p256dh: str, auth: str) -> None:
    now = _now()
    with db.write_lock() as conn:
        conn.execute(
            "INSERT INTO chat_push_subscription "
            "(endpoint,p256dh,auth,created_at,updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, "
            "auth=excluded.auth, updated_at=excluded.updated_at",
            (endpoint, p256dh, auth, now, now))
        # Single-admin dashboard: a handful of devices, never hundreds.
        # Cap so a buggy client cannot grow the table without bound.
        conn.execute(
            "DELETE FROM chat_push_subscription WHERE endpoint NOT IN "
            "(SELECT endpoint FROM chat_push_subscription "
            " ORDER BY updated_at DESC LIMIT 32)")


def push_subscriptions() -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT endpoint,p256dh,auth FROM chat_push_subscription "
            "ORDER BY updated_at DESC").fetchall()
    return [dict(r) for r in rows]


def push_unsubscribe(endpoint: str) -> None:
    with db.connect() as conn:
        conn.execute("DELETE FROM chat_push_subscription WHERE endpoint=?",
                     (endpoint,))


def push_vapid() -> dict[str, Any] | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT private_pem,public_b64 FROM chat_push_vapid WHERE id=1"
        ).fetchone()
    return dict(row) if row else None


def push_set_vapid(private_pem: str, public_b64: str) -> None:
    # INSERT OR IGNORE: first writer wins, the pair never rotates under
    # existing subscriptions.
    with db.write_lock() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO chat_push_vapid (id,private_pem,public_b64) "
            "VALUES (1,?,?)", (private_pem, public_b64))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
_SETTING_DEFAULTS = {
    "chat_default_agent": "claude",
    "chat_max_active": "8",
    "terminal_max": "6",
    "chat_session_retention_days": "30",
    "terminal_shell": "",
    # Default permission mode for NEW sessions: ask | approve_for_me |
    # full (legacy workspace/readonly still parse). approve_for_me is
    # each harness's modern default; full is never the shipped default.
    "chat_permission_mode": "approve_for_me",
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
        conn.execute("DELETE FROM chat_notification WHERE ts < ?", (cutoff,))
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id FROM chat_session WHERE updated_at < ?", (cutoff,)).fetchall()
        for r in rows:
            conn.execute("DELETE FROM chat_message WHERE session_id=?", (r["id"],))
            conn.execute("DELETE FROM chat_event WHERE session_id=?", (r["id"],))
            conn.execute("DELETE FROM chat_session WHERE id=?", (r["id"],))
            removed += 1
    return removed


def replace_discovered(agent: str, rows: list[dict[str, Any]],
                       limit: int | None = None) -> None:
    """Refresh the discovered-session index for one agent.

    A scan is bounded by ``limit``: when it comes back full it may have
    been truncated, so rows it did not reach must NOT be deleted —
    otherwise a page-1 refresh (small limit) shrinks the index and
    older past sessions intermittently vanish from the list until a
    deeper scan happens to run. Only a scan that returned fewer than
    its limit saw the whole store, so only then are missing rows
    pruned (genuinely deleted transcripts)."""
    complete = limit is None or len(rows) < limit
    with db.write_lock() as conn:
        if complete:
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


def count_discovered(agent: str) -> int:
    """Indexed discovered rows for one agent (cheap COUNT; the list
    endpoint only needs to know whether an index exists to serve)."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_discovered WHERE agent=?",
            (agent,)).fetchone()
    return int(row["n"]) if row else 0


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


# Settings are read on hot paths (permission default, caps) and
# written rarely. Short cache keyed by DB path (tests swap DB_PATH);
# set_settings invalidates immediately.
_settings_cache: tuple[str, float, dict[str, str]] | None = None
_SETTINGS_TTL = 5.0


def get_settings() -> dict[str, str]:
    global _settings_cache
    import time as _time
    key = str(db.DB_PATH)
    cached = _settings_cache
    if cached and cached[0] == key \
            and _time.monotonic() - cached[1] < _SETTINGS_TTL:
        return dict(cached[2])
    out = dict(_SETTING_DEFAULTS)
    with db.read_connect() as conn:
        for row in conn.execute("SELECT key,value FROM chat_setting").fetchall():
            if row["key"] == "terminal_require_reauth":
                continue  # legacy: reauth removed, never surface it again
            out[row["key"]] = row["value"]
    _settings_cache = (key, _time.monotonic(), dict(out))
    return out


_NUMERIC_SETTINGS = {"chat_max_active": (1, 64), "terminal_max": (0, 64),
                     "chat_session_retention_days": (0, 3650)}
_BOOL_SETTINGS = {"notifications_enabled"}


def set_settings(updates: dict[str, str]) -> dict[str, str]:
    clean: dict[str, str] = {}
    for k, v in updates.items():
        v = str(v)[:256]
        if k in _NUMERIC_SETTINGS:
            lo, hi = _NUMERIC_SETTINGS[k]
            try:
                v = str(max(lo, min(int(v), hi)))
            except (TypeError, ValueError):
                continue  # never persist a non-numeric cap
        elif k in _BOOL_SETTINGS:
            if v.strip().lower() not in ("true", "false"):
                continue
            v = v.strip().lower()
        clean[k] = v
    updates = clean
    with db.connect() as conn:
        for k, v in updates.items():
            conn.execute(
                "INSERT INTO chat_setting (key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    global _settings_cache
    _settings_cache = None
    return get_settings()
