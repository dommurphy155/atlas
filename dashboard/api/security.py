"""Security primitives: password hashing, setup token, sessions, audit.

Password-only auth (local single-admin deployment): Argon2 upgrade path, password history,
session concurrency limits, exponential lockout, audit HMAC chain.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time

from . import db
from .config import (
    AUDIT_HMAC_KEY,
    DATA_DIR,
    LOCKOUT_LEVEL_COUNTS,
    LOCKOUT_THRESHOLDS,
    MAX_CONCURRENT_SESSIONS,
    PASSWORD_HISTORY,
    SESSION_ABSOLUTE_SECONDS,
    SESSION_IDLE_SECONDS,
)

# External anchor for the audit HMAC chain. Lives outside the SQLite file so
# that an attacker with write access to the DB cannot truncate the tail and
# re-forge a consistent chain without also touching this file.
AUDIT_ANCHOR_PATH = DATA_DIR / "audit_anchor.json"


# ---------------------------------------------------------------------------
# Lazy imports (so `atlas dashboard setup-token` works under system Python
# even when argon2 / pyotp aren't installed there)
# ---------------------------------------------------------------------------
def _ph():
    from argon2 import PasswordHasher
    return PasswordHasher(
        time_cost=3, memory_cost=65536, parallelism=4, hash_len=32, salt_len=16,
    )


# ---------------------------------------------------------------------------
# Password
# ---------------------------------------------------------------------------
def hash_password(pw: str) -> str:
    return _ph().hash(pw)


def verify_password(pw: str, hashed: str) -> tuple[bool, str | None]:
    """Verify password. Returns (ok, new_hash_if_rehash_needed).

    If the hash uses outdated parameters, returns a new hash to persist.
    """
    from argon2.exceptions import (
        InvalidHashError,
        VerificationError,
        VerifyMismatchError,
    )
    try:
        ph = _ph()
        ok = ph.verify(hashed, pw)
        if not ok:
            return False, None
        # Check if hash needs rehashing (stronger params available)
        try:
            needs_rehash = ph.check_needs_rehash(hashed)
        except Exception:
            needs_rehash = False
        return True, ph.hash(pw) if needs_rehash else None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False, None


MIN_PASSWORD_LENGTH = 8


def password_strength_ok(pw: str) -> tuple[bool, str]:
    """Password policy: minimum length only (no composition rules).

    The dashboard app binds loopback, but the shipped deployment puts
    same-host nginx TLS (port 443, /atlas/) in front of it — the login
    surface is therefore effectively internet-facing, and the previous
    any-non-empty policy was incoherent with that exposure. Length is
    the one requirement online guessing cannot shortcut; composition
    rules just push users to predictable patterns. Existing passwords
    are unaffected (this gates creation/changes only, never login).
    """
    if not pw:
        return False, "Password must not be empty."
    if len(pw) < MIN_PASSWORD_LENGTH:
        return False, f"Password must be at least {MIN_PASSWORD_LENGTH} characters long."
    return True, "ok"


def password_reused(pw: str) -> bool:
    """Check if password matches any of the last N in history."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT password_hash FROM password_history ORDER BY id DESC LIMIT ?",
            (PASSWORD_HISTORY,),
        ).fetchall()
    for row in rows:
        ok, _ = verify_password(pw, row["password_hash"])
        if ok:
            return True
    return False


def record_password_history(password_hash: str) -> None:
    """Store password hash in history (prune to last N)."""
    ts = db.now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO password_history (password_hash, created_at) VALUES (?, ?)",
            (password_hash, ts),
        )
        conn.execute(
            "DELETE FROM password_history WHERE id NOT IN "
            "(SELECT id FROM password_history ORDER BY id DESC LIMIT ?)",
            (PASSWORD_HISTORY,),
        )


# ---------------------------------------------------------------------------
# First-admin creation — wizard only (see setup/dashboard_setup.py).
#
# There is deliberately NO HTTP endpoint that accepts a first password:
# the setup wizard creates the admin in-process/on-console before the
# dashboard is ever started or exposed. The former setup-token HTTP flow
# was removed in the engineering cleanup — it had an inverted UI, burned
# tokens on bad passwords, and duplicated the wizard path. Recovering a
# forgotten first-admin password is a console operation (`atlas dashboard
# change-password` after deleting the admin row is NOT supported — the
# supported recovery is the CLI password change in dashboard_cli.py).
# ---------------------------------------------------------------------------
def admin_exists() -> bool:
    with db.connect() as conn:
        row = conn.execute("SELECT 1 FROM admin WHERE id = 1").fetchone()
    return row is not None


def create_admin(username: str, password: str,
                 ip: str = "", ua: str = "", email: str = "") -> tuple[bool, str]:
    """Atomic one-time admin creation.

    First password set claims the admin slot (PK ``CHECK(id = 1)`` is the
    backstop). The existence check and insert run under ``write_lock`` so
    two racing creators cannot both pass the check — previously this was
    a plain connect() read-then-write with a dead ``token`` parameter.
    """
    ts = db.now()
    pw_hash = hash_password(password)
    with db.write_lock() as conn:
        exists = conn.execute("SELECT 1 FROM admin WHERE id = 1").fetchone()
        if exists:
            return False, "Administrator already exists."
        # The owner key is minted once here and never derived from the
        # (mutable) password hash again — see owner_key() below.
        conn.execute(
            "INSERT INTO admin (id, username, email, password_hash, owner_key, "
            "created_at, password_changed_at) VALUES (1, ?, ?, ?, ?, ?, ?)",
            (username, (email or "").strip().lower() or None, pw_hash,
             _mint_owner_key(username, pw_hash), ts, ts),
        )
        _queue_audit("admin_created", username, ip, "initial administrator provisioned")
    flush_pending_audit()
    return True, "ok"


def set_admin_identity(username: str = "", email: str = "") -> bool:
    """Set/update the stored login identity (username and/or email) on the
    existing admin row. Used by onboarding (account email) and console setup."""
    sets, vals = [], []
    if username.strip():
        sets.append("username = ?"); vals.append(username.strip())
    if email.strip():
        sets.append("email = ?"); vals.append(email.strip().lower())
    if not sets:
        return False
    with db.write_lock() as conn:
        cur = conn.execute(f"UPDATE admin SET {', '.join(sets)} WHERE id = 1", vals)
        return cur.rowcount > 0


def set_admin_password(password: str, email: str = "") -> tuple[bool, str]:
    """Create the admin, or replace its password+email (onboarding setup:
    the account password becomes the dashboard password). Console/agent
    only — never exposed over HTTP."""
    if not admin_exists():
        return create_admin("admin", password, email=email)
    ts = db.now()
    with db.write_lock() as conn:
        conn.execute(
            "UPDATE admin SET password_hash = ?, password_changed_at = ?, "
            "email = COALESCE(NULLIF(?, ''), email) WHERE id = 1",
            (hash_password(password), ts, (email or "").strip().lower()),
        )
    return True, "ok"


def get_admin() -> dict | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM admin WHERE id = 1").fetchone()
    if not row:
        return None
    return dict(row)


def _mint_owner_key(username: str, password_hash: str) -> str:
    """One-time owner-key material: random secret, stored directly.

    The owner key is a random 256-bit secret persisted on the admin row —
    NOT HMAC(password_hash, ...). Deriving it from the password hash meant
    every password change (and every silent Argon2 rehash on login) changed
    the key and orphaned all chat rows/PTYs stamped with the old one.
    A DB leak yields an already-hashed digest that cannot be replayed as a
    credential, exactly as HMAC derivation guaranteed.
    """
    return secrets.token_urlsafe(32)


def rotate_owner_key() -> str:
    """Mint a fresh owner key and re-stamp chat rows + live PTYs.

    The production rotation path for restamp_owner: persists the new
    key, then moves every chat_session row and live terminal from the
    old key to the new one. Returns the new key ("" if it could not be
    persisted, in which case nothing is re-stamped).
    """
    _owner_key_cache_clear()
    new_key = _mint_owner_key("", "")
    with db.write_lock() as conn:
        row = conn.execute("SELECT owner_key FROM admin WHERE id = 1").fetchone()
        old_key = (row["owner_key"] or "").strip() if row else ""
        if not row:
            return ""
        conn.execute("UPDATE admin SET owner_key = ? WHERE id = 1", (new_key,))
    if old_key and old_key != new_key:
        from .services.chat import store as _store
        from .services.chat import terminal as _term
        _store.restamp_owner(old_key, new_key)
        _term.restamp_owner(old_key, new_key)
    return new_key


# owner_key is read several times per chat request (owner derivation
# + legacy-row predicate) and each read was a DB connect. The key is
# stable until rotation; cache it keyed by DB path (tests swap
# DB_PATH) and clear on rotate/create.
_owner_key_cache: tuple[str, float, str] | None = None
_OWNER_KEY_TTL = 10.0


def _owner_key_cache_clear() -> None:
    global _owner_key_cache
    _owner_key_cache = None


def owner_key() -> str:
    """The single stable ownership key for chat rows (single-admin).

    Reads the persisted ``admin.owner_key`` column. Legacy rows (created
    before the column existed) are backfilled ONCE here from the legacy
    HMAC(password_hash) derivation, under the write lock, so existing
    installations keep their current ownership stamps bit-for-bit. The
    backfill runs only when the column is empty, so after a password
    change the stored random key wins and ownership is stable forever.
    Returns "" when no admin exists yet — callers fail closed on "".
    """
    global _owner_key_cache
    cache_key = str(db.DB_PATH)
    cached = _owner_key_cache
    if cached and cached[0] == cache_key and cached[2] \
            and time.monotonic() - cached[1] < _OWNER_KEY_TTL:
        return cached[2]
    try:
        admin = get_admin() or {}
    except Exception:  # noqa: BLE001 — no DB yet: fail closed
        return ""
    if not admin.get("id"):
        return ""
    stored = (admin.get("owner_key") or "").strip()
    if stored:
        _owner_key_cache = (cache_key, time.monotonic(), stored)
        return stored
    # Legacy backfill: derive the old HMAC key once, persist it, reuse it.
    try:
        pw_hash = admin.get("password_hash") or ""
        if not pw_hash:
            return ""
        import hashlib as _hl
        import hmac as _hmac
        secret = _hl.sha256(pw_hash.encode()).digest()
        msg = f"chat-owner:{admin.get('username', 'admin')}".encode()
        legacy = _hmac.new(secret, msg, _hl.sha256).hexdigest()
        with db.write_lock() as conn:
            row = conn.execute(
                "SELECT owner_key FROM admin WHERE id = 1").fetchone()
            current = (row["owner_key"] or "").strip() if row else ""
            if current:
                return current
            conn.execute(
                "UPDATE admin SET owner_key = ? WHERE id = 1", (legacy,))
        return legacy
    except Exception:  # noqa: BLE001 — fail closed, never raise into a request
        return ""


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
def create_session(ip: str = "", ua: str = "") -> str:
    """Create session, enforcing concurrency limit (revoke oldest if needed).

    The raw token is returned to the caller and stored only as a SHA-256 digest.
    A database leak therefore does not yield usable session cookies: an attacker
    with the file gets hashes, not credentials, and cannot replay them.
    """
    sid = secrets.token_urlsafe(32)
    digest = _hash_token(sid)
    csrf = secrets.token_urlsafe(32)
    ts = db.now()
    # write_lock: the count-then-revoke-then-insert sequence must be atomic,
    # or two concurrent logins can both pass the cap check and exceed it.
    with db.write_lock() as conn:
        # Prune dead sessions first: expired OR idle past the idle
        # limit. They previously counted toward the cap forever (only
        # expiry was checked), so stale/sandbox logins filled the cap
        # and the next login revoked the oldest REAL session.
        conn.execute(
            "UPDATE sessions SET revoked = 1 WHERE revoked = 0 AND "
            "(expires_at <= ? OR last_seen <= ?)",
            (ts, ts - SESSION_IDLE_SECONDS),
        )
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE revoked = 0",
        ).fetchone()["n"]
        if active >= MAX_CONCURRENT_SESSIONS:
            to_revoke = active - MAX_CONCURRENT_SESSIONS + 1
            # Eviction order: (1) sessions from the same IP+UA as this
            # login (a client re-logging in replaces its own stale
            # rows, e.g. sandbox/test churn), then (2) oldest sessions
            # idle at least 10 minutes. A session seen in the last
            # 10 minutes is actively in use and is NEVER evicted to
            # satisfy the cap; if nothing is evictable the cap is
            # exceeded temporarily rather than kicking the active user.
            rows = conn.execute(
                "SELECT id FROM sessions WHERE revoked = 0 AND "
                "(ip = ? AND user_agent = ? OR last_seen <= ?) "
                "ORDER BY (ip = ? AND user_agent = ?) DESC, "
                "last_seen ASC LIMIT ?",
                (ip, ua[:300], ts - 600, ip, ua[:300], to_revoke),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE sessions SET revoked = 1 WHERE id = ?",
                    (row["id"],))
        conn.execute(
            "INSERT INTO sessions (id, created_at, last_seen, expires_at, ip, user_agent, revoked, csrf_token) "
            "VALUES (?,?,?,?,?,?,0,?)",
            (digest, ts, ts, ts + SESSION_ABSOLUTE_SECONDS, ip, ua[:300], csrf),
        )
    return sid


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_for_session(sid: str) -> str:
    """The CSRF token bound to session ``sid``, minting+persisting
    one if the row has none.

    Sessions minted before the v3 migration carry csrf_token=NULL:
    still valid for reads, but every mutation failed "Invalid CSRF
    token" forever, with no recovery short of logging out. The same
    healing covers a lost/overwritten CSRF cookie (iOS PWA storage
    eviction, Secure-flag flip across a deploy/tunnel change, a
    second Atlas origin on the same host): /auth/me re-issues the
    session's real token so the frontend can refresh + retry once
    instead of surfacing the raw error mid-call. Returns "" for an
    unknown/revoked session — never mints for a dead session.
    """
    if not sid:
        return ""
    digest = _hash_token(sid)
    with db.write_lock() as conn:
        row = conn.execute(
            "SELECT csrf_token FROM sessions WHERE id = ? AND revoked = 0",
            (digest,),
        ).fetchone()
        if row is None:
            return ""
        if row["csrf_token"]:
            return str(row["csrf_token"])
        token = secrets.token_urlsafe(32)
        conn.execute(
            "UPDATE sessions SET csrf_token = ? WHERE id = ?",
            (token, digest))
        return token


def csrf_valid(sid: str, token: str) -> bool:
    """True only if ``token`` is the CSRF value issued to session ``sid``.

    Without this a matching cookie/header pair is self-consistent and therefore
    forgeable; binding to the session row makes a forged pair useless.
    """
    if not sid or not token:
        return False
    with db.read_connect() as conn:
        row = conn.execute(
            "SELECT csrf_token FROM sessions WHERE id = ? AND revoked = 0",
            (_hash_token(sid),),
        ).fetchone()
    if not row or not row["csrf_token"]:
        return False
    try:
        return hmac.compare_digest(str(row["csrf_token"]).encode("utf-8"),
                                   token.encode("utf-8"))
    except (UnicodeEncodeError, AttributeError):
        return False


def session_ip_matches(sess: dict, caller_ip: str) -> bool:
    """True when the caller's IP is the one this session was minted for.

    Sessions are IP-pinned so a token read out of the database cannot be
    replayed from another host. A genuine client whose IP changes (mobile
    network handoff, ISP reassignment) fails closed and simply logs in again.
    """
    bound = (sess.get("ip") or "").strip()
    if not bound or not caller_ip:
        # Rows with no recorded IP predate pinning; do not lock those out.
        return True
    return bound == caller_ip


def get_valid_session(sid: str | None) -> dict | None:
    if not sid:
        return None
    ts = db.now()
    digest = _hash_token(sid)
    # Read first, on a read-only connection, and CLOSE it before any
    # write. The old shape SELECTed then UPDATEed on one deferred
    # transaction: if a streaming chat/audit writer committed in
    # between, the snapshot upgrade raised "database is locked"
    # immediately (busy_timeout does not retry SQLITE_BUSY_SNAPSHOT),
    # 500-ing an ordinary session GET. The writes below take
    # BEGIN IMMEDIATE via write_lock, so they queue properly instead.
    with db.read_connect() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE id = ? AND revoked = 0", (digest,)
        ).fetchone()
    if not row:
        return None
    if row["expires_at"] < ts or (ts - row["last_seen"]) > SESSION_IDLE_SECONDS:
        try:
            with db.write_lock() as conn:
                conn.execute(
                    "UPDATE sessions SET revoked = 1 WHERE id = ?", (digest,))
        except Exception:  # noqa: BLE001 — expired is expired either way
            pass
        return None
    # Touch at most once a minute: every authenticated request otherwise
    # pays a SQLite write txn (serialized against audit/chat writers).
    # Idle-expiry precision of 60s is immaterial at a 30min idle limit.
    # Best-effort: a locked DB must not fail an otherwise-valid read —
    # the next request retries the touch.
    if ts - (row["last_seen"] or 0) >= 60:
        try:
            with db.write_lock() as conn:
                conn.execute(
                    "UPDATE sessions SET last_seen = ? WHERE id = ? "
                    "AND revoked = 0 AND last_seen <= ?",
                    (ts, digest, ts - 60))
        except Exception:  # noqa: BLE001 — touch is housekeeping
            pass
    return dict(row)


def revoke_session(sid: str) -> bool:
    """Revoke one session. Returns True when a live row was actually revoked."""
    if not sid:
        return False
    with db.connect() as conn:
        cur = conn.execute(
            "UPDATE sessions SET revoked = 1 WHERE id = ? AND revoked = 0",
            (_hash_token(sid),),
        )
        return (cur.rowcount or 0) > 0


def revoke_session_by_prefix(prefix: str) -> int:
    """Revoke the live session whose stored digest starts with ``prefix``.

    ``list_sessions`` only ever exposes an 8-char digest prefix, so that
    prefix is the identifier the UI can send back — re-hashing it (the old
    revoke path) could never match a row. Returns 1 when exactly one live
    session matched and was revoked, 0 when none matched, and -1 when the
    prefix is ambiguous (more than one live match — nothing is revoked).
    Prefixes shorter than the exposed 8 chars, or non-hex, match nothing:
    a 1-char prefix must not be a guessing oracle for killing sessions.
    """
    prefix = (prefix or "").strip().lower()
    if len(prefix) < 8 or len(prefix) > 64 or any(
            c not in "0123456789abcdef" for c in prefix):
        return 0
    with db.write_lock() as conn:
        rows = conn.execute(
            "SELECT id FROM sessions WHERE revoked = 0 "
            "AND substr(id, 1, ?) = ? LIMIT 2",
            (len(prefix), prefix),
        ).fetchall()
        if not rows:
            return 0
        if len(rows) > 1:
            return -1
        cur = conn.execute(
            "UPDATE sessions SET revoked = 1 WHERE id = ? AND revoked = 0",
            (rows[0]["id"],),
        )
        return 1 if (cur.rowcount or 0) > 0 else 0


def session_digest_prefix(sid: str) -> str:
    """The 8-char digest prefix identifying ``sid`` in list_sessions()."""
    return _hash_token(sid)[:8] if sid else ""


def revoke_all_sessions(except_sid: str = "") -> int:
    with db.connect() as conn:
        if except_sid:
            cur = conn.execute(
                "UPDATE sessions SET revoked = 1 WHERE id != ? AND revoked = 0",
                (_hash_token(except_sid),),
            )
        else:
            cur = conn.execute("UPDATE sessions SET revoked = 1 WHERE revoked = 0")
        return cur.rowcount


def list_sessions() -> list[dict]:
    """Session metadata for the UI — never the session token itself.

    Only a short prefix is returned, enough to identify a row and to match the
    caller's own session against ``current`` without handing every live token
    to whoever can read this endpoint.
    """
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, created_at, last_seen, expires_at, ip, user_agent, revoked "
            "FROM sessions ORDER BY last_seen DESC LIMIT 50"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["id"] = (d.get("id") or "")[:8]
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# Audit (HMAC-chained for tamper evidence)
# ---------------------------------------------------------------------------
def audit_chain_configured() -> bool:
    """True when a key is present, so the chain can actually be verified."""
    return bool(AUDIT_HMAC_KEY)


def _audit_hmac(prev_hmac: str, event: str, actor: str, ip: str, detail: str, ts: int) -> str:
    if not AUDIT_HMAC_KEY:
        return ""
    msg = f"{prev_hmac}{ts}{event}{actor}{ip}{detail}".encode()
    return hmac.new(AUDIT_HMAC_KEY, msg, "sha256").hexdigest()


def _load_anchor() -> dict:
    """Read the external chain anchor.

    Returns {} only when the anchor file does not exist at all (first run).
    A file that exists but cannot be parsed is a corruption signal, not an
    absence: callers must treat it as a broken chain rather than re-baselining.
    """
    try:
        raw = AUDIT_ANCHOR_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError:
        return {"_invalid": True}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"_invalid": True}
    if not isinstance(data, dict) or "last_id" not in data or "last_hmac" not in data:
        return {"_invalid": True}
    return data


_ANCHOR_LOCK = threading.Lock()


def _write_anchor_file(payload: dict) -> None:
    """Atomically replace the anchor file (unique tmp per writer). Caller
    must hold _ANCHOR_LOCK. Raises OSError to the caller."""
    AUDIT_ANCHOR_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = AUDIT_ANCHOR_PATH.with_name(
        f"{AUDIT_ANCHOR_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, AUDIT_ANCHOR_PATH)


def _save_anchor(last_id: int, last_hmac: str) -> None:
    """Persist the chain head outside the DB, owner-only.

    Preserves any prune checkpoint already in the anchor: rewriting the
    file with only (last_id, last_hmac) on every audit() would silently
    discard the checkpoint and make a legitimately-pruned chain read
    as broken. Serialized by _ANCHOR_LOCK with per-thread tmp names so
    concurrent writers cannot interleave/corrupt the anchor.
    """
    with _ANCHOR_LOCK:
        try:
            existing = _load_anchor()
            # Never move the anchor backwards: concurrent audit() calls can
            # reach here out of id order, and an older head overwriting a
            # newer one makes verify_audit_chain() report a false break.
            existing_id = existing.get("last_id")
            if isinstance(existing_id, int) and existing_id > last_id:
                return
            merged = {"last_id": last_id, "last_hmac": last_hmac}
            if not existing.get("_invalid"):
                for key in ("prune_checkpoint_id", "prune_checkpoint_hmac"):
                    if key in existing:
                        merged[key] = existing[key]
            _write_anchor_file(merged)
        except OSError:
            # An unwritable anchor degrades detection but must not stop auditing.
            # Log it: a silently-unwritable anchor means truncation detection
            # is off, and that must be visible, not discovered after the fact.
            import logging
            logging.warning(
                "audit anchor write failed (%s); tamper-evidence degraded",
                AUDIT_ANCHOR_PATH, exc_info=True)


# Events queued by a helper that is itself inside a write transaction. The
# audit insert would otherwise deadlock on the same SQLite connection, so the
# caller flushes them once its own transaction has committed.
_PENDING_AUDIT: list[tuple[str, str, str, str]] = []
_PENDING_AUDIT_LOCK = threading.Lock()


def _queue_audit(event: str, actor: str, ip: str, detail: str) -> None:
    with _PENDING_AUDIT_LOCK:
        _PENDING_AUDIT.append((event, actor, ip, detail))


def flush_pending_audit() -> None:
    """Write any events queued inside a transaction, then clear the queue."""
    with _PENDING_AUDIT_LOCK:
        pending, _PENDING_AUDIT[:] = list(_PENDING_AUDIT), []
    for event, actor, ip, detail in pending:
        audit(event, actor, ip, detail)


def prune_audit_log(keep: int = 10000) -> int:
    """Bound audit_log growth: delete all but the newest ``keep`` rows.

    Deleting the oldest rows is safe ONLY because the external anchor
    records the chain head (last_id/last_hmac): verify_audit_chain()
    requires the newest retained row's HMAC to bind its retained
    predecessor, and the walk starts from a KNOWN-GOOD retained row —
    specifically the row immediately after the deleted prefix, whose
    own HMAC still chains to its (now-deleted) predecessor. To make
    that honest, pruning records the HMAC of the last deleted row as
    the walk's starting ``prev`` (persisted in the anchor file as
    ``prune_checkpoint``) BEFORE deleting; verification seeds from it.
    Without the checkpoint the first retained row would be checked
    against prev="" and (correctly) reported broken — which is why
    nobody dared call this. Returns rows removed. Called
    opportunistically from audit() so the table cannot grow unbounded.
    """
    with db.write_lock() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()
        n = int(row["n"]) if row else 0
        if n <= keep:
            return 0
        # Checkpoint = HMAC of the last row about to be deleted, i.e.
        # the retained head's PREDECESSOR: the (keep+1)-th newest row
        # (OFFSET keep from the top). Persist BEFORE the delete, INSIDE
        # the same write transaction, and abort (rollback) if the
        # checkpoint cannot be persisted — deleting first and saving
        # after leaves an unverifiable chain if the save fails.
        # (OFFSET keep-1 would name the retained head itself and the
        # DELETE below would remove it too — verified by test.)
        keep_row = conn.execute(
            "SELECT id, hmac FROM audit_log ORDER BY id DESC LIMIT 1 OFFSET ?",
            (keep,),
        ).fetchone()
        if keep_row is None:
            return 0
        _save_prune_checkpoint(keep_row["id"], keep_row["hmac"] or "")
        conn.execute(
            "DELETE FROM audit_log WHERE id <= ?", (keep_row["id"],))
        return n - keep


def _save_prune_checkpoint(last_id: int, last_hmac: str) -> None:
    """Persist the prune checkpoint into the anchor file (owner-only).

    Merged into the existing anchor dict so the head anchor and the
    checkpoint travel together; a truncated/corrupt anchor still fails
    closed in _load_anchor. RAISES OSError on failure: prune_audit_log
    calls this inside its write transaction before DELETE, so a failed
    checkpoint must abort the prune (rollback), never be swallowed.
    """
    with _ANCHOR_LOCK:
        anchor = _load_anchor()
        if anchor.get("_invalid"):
            raise OSError(f"audit anchor invalid: {AUDIT_ANCHOR_PATH}")
        anchor["prune_checkpoint_id"] = last_id
        anchor["prune_checkpoint_hmac"] = last_hmac
        _write_anchor_file(anchor)


def rebaseline_audit_anchor() -> None:
    """Rotation/re-baseline: trust the CURRENT chain head as the new anchor.

    For legitimate key rotation done by the operator on the console:
    verify first (refuse to re-baseline a broken chain), then rewrite
    the anchor file to the current head. Without this there was no
    supported way to rotate AUDIT_HMAC_KEY — genesis recompute with the
    new key would (correctly) fail verification forever.
    """
    ok, broken_at, state = verify_audit_chain()
    if not ok:
        raise RuntimeError(f"refusing to re-baseline a broken audit chain (broken_at={broken_at}, state={state})")
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, hmac FROM audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return
    with _ANCHOR_LOCK:
        _write_anchor_file({"last_id": row["id"], "last_hmac": row["hmac"] or ""})


def anchor_audit_chain() -> None:
    """Record the current chain head externally if no anchor exists yet.

    Called at startup so rows written before the anchor file existed become the
    trusted baseline. An anchor file that exists but is unreadable/corrupt is
    never re-baselined — that would let an attacker who damaged the anchor
    silently restore truncation detection.
    """
    if AUDIT_ANCHOR_PATH.exists():
        return
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, hmac FROM audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row:
        _save_anchor(row["id"], row["hmac"] or "")


_UNKEYED_AUDIT_WARNED = False


def audit(event: str, actor: str = "", ip: str = "", detail: str = "") -> None:
    global _UNKEYED_AUDIT_WARNED
    if not AUDIT_HMAC_KEY and not _UNKEYED_AUDIT_WARNED:
        _UNKEYED_AUDIT_WARNED = True
        import logging
        logging.warning(
            "audit entries are being written UNSEALED "
            "(DASHBOARD_AUDIT_HMAC_KEY not set); once a key is "
            "configured they will read as legacy_unkeyed — recorded, "
            "but not tamper-evident")
    ts = db.now()
    # write_lock serializes head-read + insert: two concurrent audits must
    # not fork the HMAC chain by both reading the same prev head.
    with db.write_lock() as conn:
        last = conn.execute(
            "SELECT id, hmac FROM audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        prev = last["hmac"] if last and last["hmac"] else ""
        chain = _audit_hmac(prev, event, actor, ip, detail, ts)
        cur = conn.execute(
            "INSERT INTO audit_log (ts, event, actor, ip, detail, hmac) VALUES (?,?,?,?,?,?)",
            (ts, event, actor, ip, detail, chain),
        )
        new_id = cur.lastrowid or 0
        # Save the anchor while still holding write_lock so anchors land in
        # id order (releasing first let a later audit anchor first, then an
        # earlier one overwrite it — a false chain-broken). _save_anchor
        # also ignores stale ids as a second line of defence. This mirrors
        # prune_audit_log saving its checkpoint inside its transaction.
        _save_anchor(new_id, chain)
    # Opportunistic prune so the table cannot grow without bound. Cheap
    # when under the bound (one COUNT); the checkpoint makes pruning
    # verification-safe (see prune_audit_log).
    try:
        prune_audit_log()
    except Exception:  # noqa: BLE001 — pruning must never break auditing
        import logging
        logging.warning("audit prune failed; log will grow until fixed", exc_info=True)


def verify_audit_chain_detail() -> dict:
    """Verify the HMAC chain, with the legacy-unkeyed case named honestly.

    States: "ok", "unconfigured" (no key), "anchor_invalid" (external
    anchor unreadable), "broken" (a sealed segment does not verify, or
    the anchor disagrees with the head), and "legacy_unkeyed".

    legacy_unkeyed is the lane-I root cause, proven on the live DB:
    rows written before DASHBOARD_AUDIT_HMAC_KEY was configured carry
    hmac="" (audit() seals with "" when no key is set). Once a key
    exists, a genesis walk fails at row 1 forever and the UI reported
    tampering — while the sealed segment from the last keyless row to
    the head verified perfectly and the anchor matched the head.
    That history is NOT rewritten or re-sealed here: the prefix stays
    unverifiable, the sealed segment is verified, and the state says
    exactly that. A mismatch inside the current sealed segment, or an
    anchor/head disagreement, is still "broken" — the legacy label
    never masks either.
    """
    detail = {"ok": False, "broken_at": 0, "state": "broken",
              "verified_from": None, "legacy_until": None,
              "unkeyed_count": 0, "rows": 0}
    if not AUDIT_HMAC_KEY:
        detail["state"] = "unconfigured"
        return detail
    anchor = _load_anchor()
    with db.read_connect() as conn:
        rows = conn.execute(
            "SELECT id, ts, event, actor, ip, detail, hmac FROM audit_log ORDER BY id"
        ).fetchall()
    detail["rows"] = len(rows)
    detail["unkeyed_count"] = sum(1 for r in rows if not r["hmac"])

    # Prune checkpoint seed (see prune_audit_log): the walk starts
    # from the deleted predecessor's HMAC instead of genesis.
    genesis_prev = ""
    if rows and not anchor.get("_invalid"):
        ck_id = anchor.get("prune_checkpoint_id")
        ck_hmac = anchor.get("prune_checkpoint_hmac")
        if isinstance(ck_id, int) and isinstance(ck_hmac, str) \
                and 0 < ck_id < rows[0]["id"]:
            genesis_prev = ck_hmac

    def first_bad(segment, prev):
        for row in segment:
            expected = _audit_hmac(prev, row["event"] or "", row["actor"] or "",
                                   row["ip"] or "", row["detail"] or "",
                                   row["ts"])
            if not hmac.compare_digest(expected, row["hmac"] or ""):
                return row["id"]
            prev = row["hmac"] or ""
        return None

    def anchor_verdict():
        """None if the anchor agrees (or is absent), else a state."""
        if anchor.get("_invalid"):
            return "anchor_invalid"
        anchor_id = anchor.get("last_id")
        anchor_hmac = anchor.get("last_hmac")
        if anchor_id is not None and anchor_hmac is not None:
            if not rows or rows[-1]["id"] != anchor_id:
                return "broken"
            if not hmac.compare_digest(rows[-1]["hmac"] or "", anchor_hmac):
                return "broken"
        return None

    if not detail["unkeyed_count"]:
        bad = first_bad(rows, genesis_prev)
        if bad is not None:
            detail.update(broken_at=bad, state="broken")
            return detail
        verdict = anchor_verdict()
        if verdict:
            detail.update(broken_at=rows[-1]["id"] if rows else 0,
                          state=verdict)
            return detail
        detail.update(ok=True, state="ok",
                      verified_from=rows[0]["id"] if rows else None)
        return detail

    # Some rows are unsealed. Find the last sealed run: a maximal run
    # of keyed rows. It restarts from prev="" when the row before it
    # is unsealed (that is what audit() chained from), or from the
    # genesis/checkpoint seed when it starts the table.
    runs = []
    i = 0
    while i < len(rows):
        if not rows[i]["hmac"]:
            i += 1
            continue
        j = i
        while j < len(rows) and rows[j]["hmac"]:
            j += 1
        runs.append((i, j))
        i = j
    first_unkeyed = next(r["id"] for r in rows if not r["hmac"])
    if not runs:
        verdict = anchor_verdict()
        detail.update(
            broken_at=first_unkeyed,
            state=verdict or "legacy_unkeyed",
            legacy_until=rows[-1]["id"] if rows else None)
        return detail
    start_i, end_i = runs[-1]
    prev = genesis_prev if start_i == 0 else ""
    bad = first_bad(rows[start_i:end_i], prev)
    if bad is not None:
        # Tamper/corruption inside the current sealed segment: the
        # legacy prefix does not excuse it.
        detail.update(broken_at=bad, state="broken",
                      verified_from=None, legacy_until=first_unkeyed - 1)
        return detail
    verdict = anchor_verdict()
    if verdict:
        detail.update(broken_at=rows[-1]["id"] if rows else 0,
                      state=verdict,
                      verified_from=rows[start_i]["id"],
                      legacy_until=rows[start_i - 1]["id"] if start_i else None)
        return detail
    detail.update(
        broken_at=first_unkeyed,
        state="legacy_unkeyed",
        verified_from=rows[start_i]["id"],
        # Everything before the verified segment is unverifiable,
        # including any earlier sealed run the key was absent around;
        # trailing unsealed rows (key removed again) extend it to head.
        legacy_until=(rows[-1]["id"] if end_i < len(rows)
                      else rows[start_i - 1]["id"] if start_i else None))
    return detail


def verify_audit_chain() -> tuple[bool, int, str]:
    """(ok, broken_at_id, state) — see verify_audit_chain_detail()."""
    d = verify_audit_chain_detail()
    return d["ok"], d["broken_at"], d["state"]

def recent_audit(limit: int = 50) -> list[dict]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT ts, event, actor, ip, detail, hmac FROM audit_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Login rate limiting (exponential backoff)
# ---------------------------------------------------------------------------
def record_login(ip: str, username: str, ok: bool) -> None:
    ts = db.now()
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO login_attempt (ts, ip, username, ok) VALUES (?,?,?,?)",
            (ts, ip, username, 1 if ok else 0),
        )
        # Prune aged rows on write: lockout
        # windows are hours, so anything older than a day is dead weight
        # that would otherwise grow the table without bound.
        conn.execute("DELETE FROM login_attempt WHERE ts < ?", (ts - 86400,))


def _lockout_duration(fail_count: int) -> int:
    """Return lockout duration in seconds based on failure count."""
    level = 0
    for lvl, threshold in LOCKOUT_LEVEL_COUNTS.items():
        if fail_count >= threshold:
            level = lvl
    if level == 0:
        return 0
    return LOCKOUT_THRESHOLDS.get(level, LOCKOUT_THRESHOLDS[max(LOCKOUT_THRESHOLDS)])


def login_locked(ip: str) -> bool:
    """Escalating lockout: 5→60s, 10→3min, 20→5min max."""
    return lockout_remaining(ip) > 0


def lockout_remaining(ip: str) -> int:
    """Seconds left in the current lockout window (0 = not locked).

    Also used to populate Retry-After on the 429 response.
    """
    ts = db.now()
    with db.connect() as conn:
        # A successful login resets the failure streak: only failures after
        # the most recent success (by row id, so same-second ordering is
        # exact) count toward lockout. Without this, old failures kept
        # locking out a user who had since signed in fine.
        last_ok = conn.execute(
            "SELECT MAX(id) AS id FROM login_attempt WHERE ip = ? AND ok = 1",
            (ip,),
        ).fetchone()
        after_id = last_ok["id"] or 0 if last_ok else 0
        # Count failures in the last hour, since the last success
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM login_attempt "
            "WHERE ip = ? AND ts > ? AND ok = 0 AND id > ?",
            (ip, ts - 3600, after_id),
        ).fetchone()
        fail_count = row["n"] or 0
        if fail_count == 0:
            return 0
        lockout = _lockout_duration(fail_count)
        if lockout == 0:
            return 0
        # Check if currently locked
        last_fail = conn.execute(
            "SELECT ts FROM login_attempt WHERE ip = ? AND ok = 0 AND id > ? "
            "ORDER BY ts DESC LIMIT 1",
            (ip, after_id),
        ).fetchone()
        if last_fail:
            elapsed = ts - last_fail["ts"]
            if elapsed < lockout:
                return lockout - elapsed
    return 0


# ---------------------------------------------------------------------------
# Rate limiting (in-memory + DB-backed)
# ---------------------------------------------------------------------------
def rate_limit_check(key: str, limit: int, window: int = 60) -> tuple[bool, int]:
    """Check rate limit. Returns (allowed, remaining).

    Uses DB-backed counter for persistence across restarts.
    """
    ts = db.now()
    window_start = ts - (ts % window)
    # write_lock makes check-and-increment atomic: concurrent first-in-window
    # requests can no longer both read "no row" and both write count=1.
    with db.write_lock() as conn:
        row = conn.execute(
            "SELECT count FROM rate_limit WHERE key = ? AND window_start = ?",
            (key, window_start),
        ).fetchone()
        if row:
            count = row["count"] + 1
            conn.execute(
                "UPDATE rate_limit SET count = ? WHERE key = ? AND window_start = ?",
                (count, key, window_start),
            )
        else:
            count = 1
            conn.execute(
                "INSERT OR REPLACE INTO rate_limit (key, window_start, count) VALUES (?,?,?)",
                (key, window_start, count),
            )
            # Cleanup old entries
            conn.execute("DELETE FROM rate_limit WHERE window_start < ?", (ts - 3600,))
    return count <= limit, max(0, limit - count)


def rate_limit_peek(key: str, limit: int, window: int = 60) -> int:
    """Seconds until this bucket frees up (0 = under the limit).

    Read-only: checking must not consume budget. Retry-After used to
    be the full window regardless of position in it, so the login
    countdown hit zero while still limited and "lied" (swarm4).
    """
    ts = db.now()
    window_start = ts - (ts % window)
    with db.read_connect() as conn:
        row = conn.execute(
            "SELECT count FROM rate_limit WHERE key = ? AND window_start = ?",
            (key, window_start),
        ).fetchone()
    if row and row["count"] >= limit:
        return max(1, window_start + window - ts)
    return 0
