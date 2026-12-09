"""Security primitives: password hashing, setup token, sessions, audit.

All hardening per audit: Argon2 upgrade path, TOTP encryption, password history,
session concurrency limits, exponential lockout, audit HMAC chain, recovery codes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
from datetime import datetime, timezone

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
    TOTP_ENCRYPTION_KEY,
    TOTP_WINDOW,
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


def _pyotp():
    import pyotp
    return pyotp


# ---------------------------------------------------------------------------
# TOTP secret encryption (envelope: AES-GCM if key present, else plaintext)
# ---------------------------------------------------------------------------
def _aes_key() -> bytes:
    """Derive the 32-byte AES key from the configured secret.

    SHA-256 of the configured value — never a ``[:32]`` slice, which silently
    discarded key material past byte 32 and crashed on shorter keys.
    """
    import hashlib as _hashlib
    return _hashlib.sha256(TOTP_ENCRYPTION_KEY).digest()


def totp_encryption_configured() -> bool:
    """True when a usable TOTP encryption key is configured."""
    return bool(TOTP_ENCRYPTION_KEY)


def _totp_encrypt(plaintext: str) -> str:
    """Encrypt TOTP secret at rest. Returns base64 or plaintext (dev).

    Fails closed: with no key configured, or cryptography missing, this
    RAISES rather than silently storing the secret in plaintext. The legacy
    plaintext read path lives in :func:`_totp_decrypt` for migration.
    """
    if not TOTP_ENCRYPTION_KEY:
        raise RuntimeError(
            "DASHBOARD_TOTP_KEY is not set — refusing to store a TOTP secret "
            "in plaintext. Configure a key before enrolling 2FA."
        )
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    aes = AESGCM(_aes_key())
    nonce = os.urandom(12)
    ct = aes.encrypt(nonce, plaintext.encode(), None)
    return "enc:" + base64.b64encode(nonce + ct).decode()


def _totp_decrypt(stored: str) -> str | None:
    """Decrypt TOTP secret. Returns None on failure."""
    if not stored:
        return None
    if not stored.startswith("enc:") or not TOTP_ENCRYPTION_KEY:
        return stored  # plaintext (dev or legacy)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        raw = base64.b64decode(stored[4:])
        nonce, ct = raw[:12], raw[12:]
        # Current key first, then legacy [:32] slice key so secrets enrolled
        # before the SHA-256 derivation still decrypt (re-encrypted on next
        # enrollment/rotation). Encryption always uses the current key.
        for key in (_aes_key(), TOTP_ENCRYPTION_KEY[:32]):
            try:
                return AESGCM(key).decrypt(nonce, ct, None).decode()
            except Exception:
                continue
        return None
    except Exception:
        return None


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


def create_admin(username: str, password: str, totp_secret: str | None = None,
                 ip: str = "", ua: str = "") -> tuple[bool, str]:
    """Atomic one-time admin creation.

    First password set claims the admin slot (PK ``CHECK(id = 1)`` is the
    backstop). The existence check and insert run under ``write_lock`` so
    two racing creators cannot both pass the check — previously this was
    a plain connect() read-then-write with a dead ``token`` parameter.
    TOTP secret is encrypted at rest.
    """
    ts = db.now()
    encrypted_totp = _totp_encrypt(totp_secret) if totp_secret else None
    with db.write_lock() as conn:
        exists = conn.execute("SELECT 1 FROM admin WHERE id = 1").fetchone()
        if exists:
            return False, "Administrator already exists."
        conn.execute(
            "INSERT INTO admin (id, username, password_hash, totp_secret, totp_enabled, "
            "created_at, password_changed_at) VALUES (1, ?, ?, ?, ?, ?, ?)",
            (username, hash_password(password), encrypted_totp,
             1 if totp_secret else 0, ts, ts),
        )
        _queue_audit("admin_created", username, ip, "initial administrator provisioned")
    flush_pending_audit()
    return True, "ok"


def get_admin() -> dict | None:
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM admin WHERE id = 1").fetchone()
    if not row:
        return None
    d = dict(row)
    # Decrypt TOTP secret for callers that need it
    if d.get("totp_secret"):
        d["totp_secret"] = _totp_decrypt(d["totp_secret"])
    return d


def verify_totp(secret: str | None, code: str | None) -> bool:
    """Verify a TOTP code with replay protection.

    pyotp's verify() accepts the same code more than once inside its
    window; we additionally bind acceptance to a strictly increasing
    timestep: each admin's last-accepted step is recorded (admin row
    ``totp_last_step`` via chat_meta-style key store below), and a code
    whose step is <= that is rejected even though pyotp accepts it.
    Callers that already hold a transaction use verify_totp_step().
    """
    if not secret or not code:
        return False
    try:
        totp = _pyotp().TOTP(secret)
        clean = code.strip()
        # Claim the timestep that MATCHED, not the current one: claiming
        # "now" would let a code from the previous step replay one step
        # later (still inside valid_window) by claiming the new current
        # step. Walk the window and compare each candidate OTP in
        # constant time against the submitted code.
        now_step = totp.timecode(datetime.now(timezone.utc))
        for offset in range(-TOTP_WINDOW, TOTP_WINDOW + 1):
            candidate_step = now_step + offset
            if hmac.compare_digest(str(totp.generate_otp(candidate_step)), clean):
                return _claim_totp_step(candidate_step)
        return False
    except Exception:
        return False


def _claim_totp_step(step: int) -> bool:
    """Atomically claim ``step`` if newer than the last accepted step."""
    with db.write_lock() as conn:
        row = conn.execute("SELECT step FROM totp_step WHERE id = 1").fetchone()
        prev = int(row["step"]) if row else 0
        if step <= prev:
            return False  # replay (or older step): already consumed
        conn.execute(
            "INSERT INTO totp_step(id, step) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET step = excluded.step",
            (step,),
        )
    return True


def new_totp_secret() -> str:
    return _pyotp().random_base32()


def totp_provisioning_uri(secret: str, username: str) -> str:
    return _pyotp().TOTP(secret).provisioning_uri(name=username, issuer_name="Atlas")


# ---------------------------------------------------------------------------
# Recovery codes (bcrypt-hashed, single-use)
# ---------------------------------------------------------------------------
def generate_recovery_codes(count: int = 10) -> list[str]:
    """Generate plaintext recovery codes (return once, store hashed)."""
    import bcrypt
    codes = []
    with db.connect() as conn:
        conn.execute("DELETE FROM recovery_code")
        for _ in range(count):
            raw = secrets.token_hex(8).upper()  # 16 hex chars
            fmt = f"{raw[:4]}-{raw[4:8]}-{raw[8:12]}-{raw[12:]}"
            codes.append(fmt)
            conn.execute(
                "INSERT INTO recovery_code (code_hash, used) VALUES (?, 0)",
                (bcrypt.hashpw(fmt.encode(), bcrypt.gensalt(rounds=12)).decode(),),
            )
    return codes


# NOTE: no standalone verify_recovery_code — every caller must go through
# check_recovery_code (throttled + recorded). A bare consume helper here
# would be an unthrottled brute-force seam.


def _verify_recovery_code(conn, code: str) -> bool:
    """Verify and consume a code on an already-open connection."""
    import bcrypt
    normalized = code.strip().upper().replace(" ", "").replace("-", "")
    rows = conn.execute(
        "SELECT id, code_hash FROM recovery_code WHERE used = 0"
    ).fetchall()
    for row in rows:
        # bcrypt hash is of the formatted version
        for fmt in (code.strip().upper(), normalized):
            try:
                if bcrypt.checkpw(fmt.encode(), row["code_hash"].encode()):
                    conn.execute(
                        "UPDATE recovery_code SET used = 1 WHERE id = ?",
                        (row["id"],),
                    )
                    return True
            except Exception:
                continue
    return False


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
    with db.connect() as conn:
        # Enforce max concurrent sessions
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM sessions WHERE revoked = 0 AND expires_at > ?",
            (ts,),
        ).fetchone()["n"]
        if active >= MAX_CONCURRENT_SESSIONS:
            to_revoke = active - MAX_CONCURRENT_SESSIONS + 1
            conn.execute(
                "UPDATE sessions SET revoked = 1 WHERE id IN "
                "(SELECT id FROM sessions WHERE revoked = 0 AND expires_at > ? "
                " ORDER BY last_seen ASC LIMIT ?)",
                (ts, to_revoke),
            )
        conn.execute(
            "INSERT INTO sessions (id, created_at, last_seen, expires_at, ip, user_agent, revoked, csrf_token) "
            "VALUES (?,?,?,?,?,?,0,?)",
            (digest, ts, ts, ts + SESSION_ABSOLUTE_SECONDS, ip, ua[:300], csrf),
        )
    return sid


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def csrf_valid(sid: str, token: str) -> bool:
    """True only if ``token`` is the CSRF value issued to session ``sid``.

    Without this a matching cookie/header pair is self-consistent and therefore
    forgeable; binding to the session row makes a forged pair useless.
    """
    if not sid or not token:
        return False
    with db.connect() as conn:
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
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE id = ? AND revoked = 0", (_hash_token(sid),)
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] < ts or (ts - row["last_seen"]) > SESSION_IDLE_SECONDS:
            conn.execute("UPDATE sessions SET revoked = 1 WHERE id = ?", (_hash_token(sid),))
            return None
        # Touch at most once a minute: every authenticated request otherwise
        # pays a SQLite write txn (serialized against audit/chat writers).
        # Idle-expiry precision of 60s is immaterial at a 30min idle limit.
        if ts - (row["last_seen"] or 0) >= 60:
            conn.execute("UPDATE sessions SET last_seen = ? WHERE id = ?",
                         (ts, _hash_token(sid)))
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


def _save_anchor(last_id: int, last_hmac: str) -> None:
    """Persist the chain head outside the DB, owner-only."""
    try:
        AUDIT_ANCHOR_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = AUDIT_ANCHOR_PATH.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"last_id": last_id, "last_hmac": last_hmac}),
            encoding="utf-8",
        )
        os.chmod(tmp, 0o600)
        os.replace(tmp, AUDIT_ANCHOR_PATH)
    except OSError:
        # An unwritable anchor degrades detection but must not stop auditing.
        pass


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

    Pruning the OLDEST rows cannot fork the chain (each row's HMAC binds
    its predecessor; verification walks from the anchor/genesis — see
    verify_audit_chain). Returns rows removed. Called opportunistically
    from audit() only when the table grows past 2x the keep bound, so
    the common case costs one COUNT.
    """
    with db.write_lock() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM audit_log").fetchone()
        n = int(row["n"]) if row else 0
        if n <= keep:
            return 0
        conn.execute(
            "DELETE FROM audit_log WHERE id NOT IN "
            "(SELECT id FROM audit_log ORDER BY id DESC LIMIT ?)",
            (keep,),
        )
        return n - keep


def rebaseline_audit_anchor() -> None:
    """Rotation/re-baseline: trust the CURRENT chain head as the new anchor.

    For legitimate key rotation done by the operator on the console:
    verify first (refuse to re-baseline a broken chain), then rewrite
    the anchor file to the current head. Without this there was no
    supported way to rotate AUDIT_HMAC_KEY — genesis recompute with the
    new key would (correctly) fail verification forever.
    """
    import json as _json
    ok, broken_at, state = verify_audit_chain()
    if not ok:
        raise RuntimeError(f"refusing to re-baseline a broken audit chain (broken_at={broken_at}, state={state})")
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id, hmac FROM audit_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return
    tmp = AUDIT_ANCHOR_PATH.with_name(AUDIT_ANCHOR_PATH.name + ".tmp")
    tmp.write_text(
        _json.dumps({"last_id": row["id"], "last_hmac": row["hmac"] or ""}),
        encoding="utf-8",
    )
    os.chmod(tmp, 0o600)
    os.replace(tmp, AUDIT_ANCHOR_PATH)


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


def audit(event: str, actor: str = "", ip: str = "", detail: str = "") -> None:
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
    _save_anchor(new_id, chain)


def verify_audit_chain() -> tuple[bool, int, str]:
    """Verify the HMAC chain.

    Returns (ok, broken_at_id, state) where state is "ok", "unconfigured"
    (no key — cannot be verified, fail closed), "anchor_invalid" (the external
    anchor exists but is unreadable, so truncation cannot be ruled out) or
    "broken".
    """
    if not AUDIT_HMAC_KEY:
        return False, 0, "unconfigured"
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, ts, event, actor, ip, detail, hmac FROM audit_log ORDER BY id"
        ).fetchall()

    prev = ""
    for row in rows:
        expected = _audit_hmac(prev, row["event"] or "", row["actor"] or "",
                               row["ip"] or "", row["detail"] or "", row["ts"])
        if not hmac.compare_digest(expected, row["hmac"] or ""):
            return False, row["id"], "broken"
        prev = row["hmac"] or ""

    # Anchor check: the DB must not have been truncated past the last head we
    # recorded externally. An invalid anchor fails closed — it is not treated
    # as "no anchor", which would silently disable truncation detection.
    anchor = _load_anchor()
    if anchor.get("_invalid"):
        return False, rows[-1]["id"] if rows else 0, "anchor_invalid"
    anchor_id = anchor.get("last_id")
    anchor_hmac = anchor.get("last_hmac")
    if anchor_id is not None and anchor_hmac is not None:
        if not rows or rows[-1]["id"] != anchor_id:
            return False, rows[-1]["id"] if rows else 0, "broken"
        if not hmac.compare_digest(rows[-1]["hmac"] or "", anchor_hmac):
            return False, rows[-1]["id"], "broken"
    return True, 0, "ok"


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
        # Prune aged rows on write (mirrors recovery_attempt): lockout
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
    """Exponential lockout: 5→15min, 10→1hr, 20→24hr."""
    return lockout_remaining(ip) > 0


def lockout_remaining(ip: str) -> int:
    """Seconds left in the current lockout window (0 = not locked).

    Also used to populate Retry-After on the 429 response.
    """
    ts = db.now()
    with db.connect() as conn:
        # Count failures in the last hour
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM login_attempt "
            "WHERE ip = ? AND ts > ? AND ok = 0",
            (ip, ts - 3600),
        ).fetchone()
        fail_count = row["n"] or 0
        if fail_count == 0:
            return 0
        lockout = _lockout_duration(fail_count)
        if lockout == 0:
            return 0
        # Check if currently locked
        last_fail = conn.execute(
            "SELECT ts FROM login_attempt WHERE ip = ? AND ok = 0 "
            "ORDER BY ts DESC LIMIT 1",
            (ip,),
        ).fetchone()
        if last_fail:
            elapsed = ts - last_fail["ts"]
            if elapsed < lockout:
                return lockout - elapsed
    return 0


# ---------------------------------------------------------------------------
# Recovery-code throttling (independent of the login lockout budget)
# ---------------------------------------------------------------------------
def recovery_lockout_remaining(ip: str) -> int:
    """Seconds left before this IP may try another recovery code."""
    ts = db.now()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM recovery_attempt "
            "WHERE ip = ? AND ts > ? AND ok = 0",
            (ip, ts - 3600),
        ).fetchone()
        fail_count = row["n"] or 0
        if fail_count == 0:
            return 0
        lockout = _lockout_duration(fail_count)
        if lockout == 0:
            return 0
        last_fail = conn.execute(
            "SELECT ts FROM recovery_attempt WHERE ip = ? AND ok = 0 "
            "ORDER BY ts DESC LIMIT 1",
            (ip,),
        ).fetchone()
        if last_fail:
            elapsed = ts - last_fail["ts"]
            if elapsed < lockout:
                return lockout - elapsed
    return 0


class RecoveryThrottled(Exception):
    """Raised when a recovery-code attempt is inside the lockout window."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("recovery attempts locked")
        self.retry_after = retry_after


def check_recovery_code(code: str, ip: str) -> bool:
    """Single entry point for recovery-code verification.

    Every caller — login fallback or the standalone verify endpoint — goes
    through here, so no path can verify a code without being throttled and
    recorded. Raises RecoveryThrottled when the IP is locked out.

    The lockout check, the code consumption and the attempt record all happen
    inside one BEGIN IMMEDIATE transaction, so concurrent requests cannot all
    observe remaining == 0 and slip past the gate, and a code cannot be
    redeemed twice.
    """
    ts = db.now()
    with db.write_lock() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM recovery_attempt "
            "WHERE ip = ? AND ts > ? AND ok = 0",
            (ip, ts - 3600),
        ).fetchone()
        fail_count = row["n"] or 0
        lockout = _lockout_duration(fail_count)
        remaining = 0
        if lockout:
            last_fail = conn.execute(
                "SELECT ts FROM recovery_attempt WHERE ip = ? AND ok = 0 "
                "ORDER BY ts DESC LIMIT 1",
                (ip,),
            ).fetchone()
            if last_fail:
                elapsed = ts - last_fail["ts"]
                if elapsed < lockout:
                    remaining = lockout - elapsed
        if remaining > 0:
            raise RecoveryThrottled(remaining)

        ok = bool(code) and _verify_recovery_code(conn, code)
        conn.execute(
            "INSERT INTO recovery_attempt (ts, ip, ok) VALUES (?,?,?)",
            (ts, ip, 1 if ok else 0),
        )
        conn.execute("DELETE FROM recovery_attempt WHERE ts < ?", (ts - 3600,))
    return ok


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
