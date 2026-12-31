"""SQLite persistence for dashboard-owned state only.

Tables: admin, sessions, audit_log, login_attempt, metric_samples,
        password_history, rate_limit.

Schema is versioned with ``PRAGMA user_version`` (see _MIGRATIONS below);
init_db() applies any pending migrations in order. Fresh installs run the
base schema then all migrations; legacy DBs (user_version 0) migrate in
place. The historical ``setup_token`` table is intentionally not created
anymore — first-admin creation happens only in the setup wizard — but an
existing table in an old DB is left harmlessly in place.
Proxy keys/config live in their existing files — never duplicated here.
"""
from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager

from .config import DB_PATH, ensure_data_dir

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS admin (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    username      TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    owner_key     TEXT NOT NULL DEFAULT '',
    created_at    INTEGER NOT NULL,
    password_changed_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id            TEXT PRIMARY KEY,
    created_at    INTEGER NOT NULL,
    last_seen     INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL,
    ip            TEXT,
    user_agent    TEXT,
    revoked       INTEGER NOT NULL DEFAULT 0,
    reauth_at     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,
    event         TEXT NOT NULL,
    actor         TEXT,
    ip            TEXT,
    detail        TEXT,
    hmac          TEXT
);

CREATE TABLE IF NOT EXISTS login_attempt (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,
    ip            TEXT,
    username      TEXT,
    ok            INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS metric_samples (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER NOT NULL,
    active_reqs   INTEGER,
    total_keys    INTEGER,
    healthy_keys  INTEGER,
    avg_latency_ms REAL,
    error_rate    REAL,
    throughput    REAL
);


CREATE TABLE IF NOT EXISTS password_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    password_hash TEXT NOT NULL,
    created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS rate_limit (
    key           TEXT NOT NULL,
    window_start  INTEGER NOT NULL,
    count         INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, window_start)
);

"""


# Ordered, versioned migrations. Each entry upgrades user_version N-1 -> N.
# Migrations must be idempotent-friendly for the legacy path: a pre-versioning
# DB has user_version 0 but may already carry some columns (the old ad-hoc
# ALTERs ran every boot), so column adds check existence first.
_MIGRATIONS: list[str] = [
    # v1: audit HMAC chain column (was an ad-hoc ALTER every boot)
    "ALTER TABLE audit_log ADD COLUMN hmac TEXT",
    # v2: step-up re-auth timestamp on sessions
    "ALTER TABLE sessions ADD COLUMN reauth_at INTEGER NOT NULL DEFAULT 0",
    # v3: per-session CSRF token bound to the session row
    "ALTER TABLE sessions ADD COLUMN csrf_token TEXT",
    # v4: stable chat ownership key. Decouples chat_session.owner from the
    # mutable password_hash (see store.owner_key) so password changes and
    # Argon2 rehashes can never orphan chat rows.
    "ALTER TABLE admin ADD COLUMN owner_key TEXT NOT NULL DEFAULT ''",
    # v5: admin email identity — login accepts email OR username.
    "ALTER TABLE admin ADD COLUMN email TEXT",
]


def _column_exists(conn, table: str, column: str) -> bool:
    return any(r["name"] == column for r in conn.execute(f"PRAGMA table_info({table})"))


def init_db() -> None:
    ensure_data_dir()
    with connect() as conn:
        conn.executescript(_SCHEMA)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        for step, ddl in enumerate(_MIGRATIONS, start=1):
            if version >= step:
                continue
            table, _, rest = ddl.split(" ", 2)[2].partition(" ADD COLUMN ")
            column = rest.split(" ")[0]
            if not _column_exists(conn, table, column):
                conn.execute(ddl)
            conn.execute(f"PRAGMA user_version = {step}")
        # v4 cleanup: password-only auth — drop the retired 2FA schema.
        conn.execute("DROP TABLE IF EXISTS recovery_code")
        conn.execute("DROP TABLE IF EXISTS recovery_attempt")
        conn.execute("DROP TABLE IF EXISTS totp_step")
        for col in ("totp_secret", "totp_enabled"):
            if _column_exists(conn, "admin", col):
                try:
                    conn.execute(f"ALTER TABLE admin DROP COLUMN {col}")
                except Exception:
                    pass  # ancient SQLite: leftover columns are inert
        # Attempt-history indexes (hot lockout/rate-limit lookups).
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_login_attempt_ip_ts "
            "ON login_attempt(ip, ts)"
        )

    # Lock down the DB file and its directory every boot: SQLite creates 0644,
    # which would expose the admin hash and session tokens to local accounts.
    harden_permissions()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    # timeout= only sets the busy handler for lock waits; state it (and
    # FK enforcement, previously only in the init script's connection)
    # on every connection so behaviour does not depend on which
    # connection happened to create the file.
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


@contextmanager
def read_connect() -> Iterator[sqlite3.Connection]:
    """Read-only connection for hot GET paths.

    query_only makes accidental writes fail loudly instead of silently
    upgrading a read snapshot to a write transaction — the upgrade is
    what raised "database is locked" (SQLITE_BUSY_SNAPSHOT ignores
    busy_timeout) when a streaming writer committed between a GET's
    SELECT and its incidental UPDATE. No commit on exit: a read
    transaction has nothing to commit, and ending it promptly frees
    the WAL snapshot for checkpointing.
    """
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA query_only = ON")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_lock() -> Iterator[sqlite3.Connection]:
    """Serialize a read-check-write sequence against other writers.

    A plain connect() only takes its lock at the first write, so a caller that
    reads a counter, decides, then inserts can race another caller doing the
    same. BEGIN IMMEDIATE takes the write lock up front, making the whole
    sequence atomic. Readers are unaffected (WAL).
    """
    conn = sqlite3.connect(str(DB_PATH), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def harden_permissions() -> None:
    """Restrict the DB, WAL, SHM, and its directory to the owner.

    The database holds the admin Argon2 hash and live session tokens. SQLite
    creates it 0644 by default, which is world-readable on a shared box — any
    local account could lift a session cookie and skip authentication
    entirely. Directories need the execute bit to be traversable, so 0700.
    WAL and SHM files inherit the DB's permissions but are created
    separately — harden them too.
    """
    try:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(DB_PATH.parent, 0o700)
        # Harden main DB + WAL + SHM
        for suffix in ("", "-wal", "-shm"):
            p = DB_PATH.with_name(DB_PATH.name + suffix) if suffix else DB_PATH
            if p.exists():
                os.chmod(p, 0o600)
    except OSError:
        # A read-only or foreign filesystem must not stop the app booting;
        # the next successful write retries via init_db().
        pass


def now() -> int:
    return int(time.time())
