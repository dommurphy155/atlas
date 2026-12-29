"""Dashboard configuration — env-overridable, independent of the proxy config.

Reuses the proxy's on-disk state (key file, runtime_provider.json) via
services, but keeps its own listener/paths so the two processes are decoupled.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _normalise_no_proxy() -> None:
    """Strip bracketed IPv6 entries from NO_PROXY/no_proxy.

    Some environments export NO_PROXY with [::1]-style entries; httpx
    parses those as host:port and dies with "Invalid port: ':1]'",
    breaking catalogue fetches and loopback calls. Same normalisation
    the proxy applies at startup.
    """
    for name in ("NO_PROXY", "no_proxy"):
        raw = os.environ.get(name)
        if not raw:
            continue
        parts = [p.strip() for p in raw.split(",")]
        cleaned = [p[1:-1] if p.startswith("[") and p.endswith("]") else p
                   for p in parts if p]
        os.environ[name] = ",".join(cleaned)


_normalise_no_proxy()


def _env_int(name: str, default: str) -> int:
    """Parse an int env var with a named, actionable error (never a bare
    ValueError traceback at import)."""
    raw = os.environ.get(name, default)
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"Environment variable {name}={raw!r} must be an integer "
            f"(default {default}). Fix it in the service environment and restart."
        ) from None


def _env_bool(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")

# The dashboard is a local admin surface. It always binds to loopback — a
# wildcard or LAN bind would expose an RCE-capable console (chat agents and
# real terminals) to the network. nginx on the same host proxies to it.
# NOTE: _resolve_env_file() is defined further down this module; the port
# lookup below uses the same three-candidate rule inline (defined before
# use would require moving the helper — keep the rule identical).
def _env_file_int(key: str) -> int | None:
    explicit = os.environ.get("ATLAS_ENV_FILE")
    candidates = [Path(explicit)] if explicit else []
    if os.environ.get("ATLAS_DATA_DIR"):
        candidates.append(Path(os.environ["ATLAS_DATA_DIR"]) / ".env")
    candidates.append(REPO_ROOT / ".env")
    for cand in candidates:
        try:
            if cand.exists():
                for line in cand.read_text(
                        encoding="utf-8", errors="replace").splitlines():
                    s = line.strip()
                    if s.startswith(f"{key}="):
                        v = s.split("=", 1)[1].strip()
                        if v.isdigit() and 1 <= int(v) <= 65535:
                            return int(v)
        except OSError:
            continue
    return None


APP_HOST = "127.0.0.1"
_dash_port = _env_file_int("DASHBOARD_PORT")
APP_PORT = _dash_port if _dash_port is not None else _env_int("DASHBOARD_PORT", "8080")
# Canonical address the UI and CLI should print/use.
APP_URL = f"http://{APP_HOST}:{APP_PORT}"

# Set when nginx in front terminates TLS on this host (DASHBOARD_PUBLIC_TLS=1
# in the shipped unit). It only tightens cookie/boot policy — the app itself
# always binds loopback above and never terminates TLS.
PUBLIC_TLS = _env_bool("DASHBOARD_PUBLIC_TLS", "0")

DATA_DIR = Path(os.environ.get("DASHBOARD_DATA_DIR", str(Path(os.environ["ATLAS_DATA_DIR"]) / "dashboard" if os.environ.get("ATLAS_DATA_DIR") else REPO_ROOT / "data" / "dashboard")))
DB_PATH = Path(os.environ.get("DASHBOARD_DB", str(DATA_DIR / "atlas.db")))
# Passwordless local-session (TUI) token: generated on startup, 0600, in the
# dashboard data dir beside the DB (data/dashboard/local_token by default).
# Only a client that can read this file may mint a local session; loopback
# alone is NOT enough (a tunnel/nginx on this host also peers from loopback).
LOCAL_TOKEN_PATH = Path(os.environ.get(
    "DASHBOARD_LOCAL_TOKEN_FILE", str(DATA_DIR / "local_token")))

# Proxy base — the admin API reads live state from the running proxy over HTTP.
# ATLAS_PROXY_URL wins when set explicitly; otherwise derive from the same
# .env every other component reads, so the dashboard never talks to the
# compiled-in 8788 after the user selected a custom proxy port.
_proxy_port = _env_file_int("LISTEN_PORT")
PROXY_BASE = os.environ.get("ATLAS_PROXY_URL") or (
    f"http://127.0.0.1:{_proxy_port}" if _proxy_port is not None
    else "http://127.0.0.1:8788")

# Session policy
SESSION_COOKIE = "atlas_session"
SESSION_IDLE_SECONDS = _env_int("DASHBOARD_SESSION_IDLE", "1800")       # 30 min
SESSION_ABSOLUTE_SECONDS = _env_int("DASHBOARD_SESSION_ABS", "43200")   # 12 h

# How long a successful password verification is trusted for step-up actions.
# Sign in once, then ordinary administrative work does not re-prompt; changing
# the password or revealing a credential still demands it every time.
REAUTH_WINDOW_SECONDS = _env_int("DASHBOARD_REAUTH_WINDOW", "900")      # 15 min

# Frontend dist (served when built) — enables single-process prod deploy.
WEB_DIST = Path(os.environ.get("DASHBOARD_WEB_DIST", str(REPO_ROOT / "dashboard" / "web" / "dist")))

# --- Atlas installation paths (read-only integration points) ----------------
ATLAS_ROOT = REPO_ROOT
PROXY_LOG = Path(os.environ.get("ATLAS_PROXY_LOG", str(REPO_ROOT / "proxy" / "logs" / "atlas-proxy.log")))
PROXY_LOG_DIR = PROXY_LOG.parent
RUNTIME_LOG = Path(os.environ.get("ATLAS_RUNTIME_LOG", str(REPO_ROOT / "data" / "run.log")))
DASHBOARD_LOG = Path(os.environ.get("ATLAS_DASHBOARD_LOG", str(
    Path(os.environ["ATLAS_DATA_DIR"]) / "dashboard.log"
    if os.environ.get("ATLAS_DATA_DIR")
    else REPO_ROOT / "data" / "dashboard.log")))
def _resolve_env_file() -> Path:
    """ATLAS_ENV_FILE > ATLAS_DATA_DIR/.env (npm) > <repo>/.env (GitHub).

    Mirrors atlas/bin/runtime.env_file_path — keep the rule identical.
    """
    explicit = os.environ.get("ATLAS_ENV_FILE")
    if explicit:
        return Path(explicit)
    if os.environ.get("ATLAS_DATA_DIR"):
        return Path(os.environ["ATLAS_DATA_DIR"]) / ".env"
    return REPO_ROOT / ".env"


ENV_FILE = _resolve_env_file()
ENV_EXAMPLE = REPO_ROOT / "proxy" / ".env.example"
BACKUP_DIR = DATA_DIR / "backups"
try:
    sys.path.insert(0, str(REPO_ROOT))
    from proxy.config import VERSION as _PXY_VERSION
    VERSION = _PXY_VERSION
except Exception:
    VERSION = "0.6.0"  # synced with npm/package.json (tests assert)

# Trusted hosts (Host header allowlist). Defaults to loopback names derived
# from the bind address; set DASHBOARD_ALLOWED_HOSTS to a comma-separated
# list to restrict in production. Never allow-all: an empty value used to
# silently disable the Host check.
_ALLOWED_HOSTS_RAW = os.environ.get("DASHBOARD_ALLOWED_HOSTS", "")
ALLOWED_HOSTS = [h.strip().lower() for h in _ALLOWED_HOSTS_RAW.split(",") if h.strip()] or [
    "localhost", "127.0.0.1", "::1",
]

# --- Security hardening additions -------------------------------------------
# Session concurrency limit (revoke oldest when exceeded).
MAX_CONCURRENT_SESSIONS = _env_int("DASHBOARD_MAX_SESSIONS", "5")

# Password history: reject reuse of the last N passwords.
PASSWORD_HISTORY = _env_int("DASHBOARD_PASSWORD_HISTORY", "5")

# Lockout escalation: thresholds and durations (seconds).
LOCKOUT_THRESHOLDS = {
    1: _env_int("DASHBOARD_LOCKOUT_1", "60"),     #  5 fails → 60 sec
    2: _env_int("DASHBOARD_LOCKOUT_2", "180"),    # 10 fails →  3 min
    3: _env_int("DASHBOARD_LOCKOUT_3", "300"),    # 20 fails →  5 min (max)
}
LOCKOUT_LEVEL_COUNTS = {1: 5, 2: 10, 3: 20}

# Audit log HMAC chain key (separate from DB — if DB is stolen, chain is forgeable
# without this key; store in env, never in DB).
AUDIT_HMAC_KEY = os.environ.get("DASHBOARD_AUDIT_HMAC_KEY", "").encode()

# Request body limit (bytes).
MAX_BODY_BYTES = _env_int("DASHBOARD_MAX_BODY", str(1024 * 1024))

# Trusted proxy CIDRs for X-Forwarded-For / X-Real-IP validation.
#
# Loopback only by default: the shipped deployment puts nginx on the same host,
# and the dashboard binds to 127.0.0.1. A blanket private-range default meant
# *any* container or VM on the box could forge X-Real-IP and poison rate
# limiting, lockout and the audit trail. Add the real proxy ranges explicitly
# (comma-separated) when the proxy is on another host.
TRUSTED_PROXIES = [
    c.strip()
    for c in os.environ.get("DASHBOARD_TRUSTED_PROXIES", "127.0.0.1/32,::1/128")
    .split(",")
    if c.strip()
]

# Rate limiting (requests per minute, per IP).
RATE_LIMIT_LOGIN = _env_int("DASHBOARD_RATE_LOGIN", "5")       # per minute
RATE_LIMIT_API = _env_int("DASHBOARD_RATE_API", "120")         # per minute

# Security.txt contact.
SECURITY_CONTACT = os.environ.get("DASHBOARD_SECURITY_CONTACT", "security@atlas.local")


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
