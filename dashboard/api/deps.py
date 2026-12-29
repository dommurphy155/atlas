"""Request dependencies: session auth, CSRF, client IP, rate limiting."""
from __future__ import annotations

import hmac
import ipaddress
import os
import secrets
import stat
import tempfile
from pathlib import Path

from fastapi import HTTPException, Request

from . import security
from .config import LOCAL_TOKEN_PATH, REAUTH_WINDOW_SECONDS, SESSION_COOKIE, TRUSTED_PROXIES

CSRF_COOKIE = "atlas_csrf"
CSRF_HEADER = "x-csrf-token"
LOCAL_TOKEN_HEADER = "x-atlas-local-token"


def _is_trusted_proxy(ip_str: str) -> bool:
    """Check if an IP is in the trusted proxy CIDR list."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for cidr in TRUSTED_PROXIES:
        try:
            if ip in ipaddress.ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _is_loopback_peer(peer: str) -> bool:
    try:
        return ipaddress.ip_address(peer).is_loopback
    except ValueError:
        return False


def client_ip(request: Request) -> str:
    """Real client IP, validated against the trusted proxy chain.

    X-Real-IP is set by nginx from $remote_addr and is only trusted when the
    direct peer is itself a trusted proxy. Trusting it unconditionally let any
    local client forge the header, which defeated lockout, rate limiting and
    audit integrity. X-Forwarded-For is walked right-to-left and only trusted
    when every hop closer than the real client is a known proxy.

    X-Atlas-Client-IP is stamped by the Atlas tunnel process on this host,
    so it is honoured ONLY from a loopback peer — a remote caller setting
    it directly gets their socket address. It is also ignored when generic
    forwarding headers are present: that is the nginx path, where nginx
    overwrites X-Forwarded-For/X-Real-IP but would pass a client-supplied
    X-Atlas-* header through untouched, so the generic chain (which nginx
    does control) wins there. The tunnel must strip inbound X-Atlas-*
    headers before stamping its own.
    """
    peer = request.client.host if request.client else "unknown"
    peer_trusted = _is_trusted_proxy(peer)

    forwarded = request.headers.get("x-forwarded-for", "").strip()
    real = request.headers.get("x-real-ip", "").strip()
    atlas_ip = request.headers.get("x-atlas-client-ip", "").strip()
    if atlas_ip and not forwarded and not real and _is_loopback_peer(peer):
        try:
            if "%" not in atlas_ip:  # no zone ids in a session identity
                return str(ipaddress.ip_address(atlas_ip))
        except ValueError:
            pass  # malformed: fall through to the socket peer

    if forwarded and peer_trusted:
        chain = [h.strip() for h in forwarded.split(",") if h.strip()]
        for hop in reversed(chain):
            if not _is_trusted_proxy(hop):
                return hop
        return chain[0] if chain else peer

    if real and peer_trusted:
        return real

    # Direct connection, or an untrusted peer: the socket address is the only
    # value we can actually vouch for.
    return peer


PROXY_HEADERS = (
    "x-forwarded-for", "x-real-ip", "forwarded", "via",
    "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
    "x-forwarded-server", "x-original-forwarded-for", "x-client-ip",
    "true-client-ip", "cf-connecting-ip", "x-cluster-client-ip",
    # Atlas tunnel markers: the tunnel peers from loopback like nginx,
    # so its stamps must deny local trust exactly like forwarding headers.
    "x-atlas-tunnel", "x-atlas-client-ip",
)


def _has_proxy_header(request: Request) -> bool:
    try:
        names = {str(k).lower() for k in request.headers.keys()}
    except Exception:  # noqa: BLE001 — odd test doubles: fall back to get()
        names = set()
    if names:
        return any(n in PROXY_HEADERS or n.startswith("x-forwarded-")
                   for n in names)
    return any(request.headers.get(h) for h in PROXY_HEADERS)


def is_direct_loopback(request: Request) -> bool:
    """True only for a direct loopback connection, never a proxied one.

    The public dashboard is served by nginx / the Atlas tunnel on this
    same host proxying to 127.0.0.1 — those requests also arrive from a
    loopback peer. They are distinguishable: nginx stamps forwarding
    headers, the tunnel stamps X-Atlas-Tunnel / X-Atlas-Client-IP.
    Presence of ANY such header therefore denies local trust, even from
    loopback. A remote attacker cannot remove headers the proxy adds.
    NOTE: this alone no longer mints a session — see local_session_allowed.
    """
    peer = request.client.host if request.client else ""
    return _is_loopback_peer(peer) and not _has_proxy_header(request)


# ---------------------------------------------------------------------------
# Local-session token (TUI bootstrap)
#
# Loopback peer alone used to be enough. That is not a credential: any
# local process (sandboxed agent, SSRF in another local service, a tunnel
# that forgets a marker header) could mint a full admin session. Now the
# caller must also prove it can read a 0600 token file in the dashboard
# data dir (generated on startup; the TUI reads it), OR the operator has
# explicitly opted back into loopback-only trust with
# ATLAS_ALLOW_LOCAL_SESSION=1 in the DASHBOARD's environment (default
# off; never enable it when the dashboard is served via a tunnel).
# Tunnel/forwarding markers deny unconditionally, token or not.
# ---------------------------------------------------------------------------
def ensure_local_token(path: Path | None = None) -> str:
    """Return the local-session token, generating it 0600 if absent.

    An existing token (>=32 chars) is kept and re-tightened to 0600; a
    missing/empty/short one is replaced atomically. A symlinked token
    path is refused outright (fail closed) rather than followed.
    """
    token_path = Path(path) if path is not None else LOCAL_TOKEN_PATH
    token_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(token_path.parent, 0o700)
    except OSError:
        pass
    try:
        st = token_path.lstat()
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError(f"local token path is not a regular file: {token_path}")
        existing = token_path.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            try:
                os.chmod(token_path, 0o600)
            except OSError:
                pass
            return existing
    token = secrets.token_urlsafe(32)
    fd, tmp = tempfile.mkstemp(dir=str(token_path.parent),
                               prefix=".local_token.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, token_path)
        try:
            os.chmod(token_path, 0o600)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return token


def local_token_valid(request: Request) -> bool:
    supplied = (request.headers.get(LOCAL_TOKEN_HEADER) or "").strip()
    if not supplied:
        return False
    try:
        expected = ensure_local_token()
    except Exception:  # noqa: BLE001 — unreadable token file: fail closed
        return False
    return hmac.compare_digest(supplied.encode(), expected.encode())


def local_session_allowed(request: Request) -> bool:
    """Direct loopback, no tunnel/proxy markers, AND (token | opt-in)."""
    if not is_direct_loopback(request):
        return False
    if local_token_valid(request):
        return True
    return os.environ.get("ATLAS_ALLOW_LOCAL_SESSION", "").strip().lower() \
        in ("1", "true", "yes", "on")


def csrf_token_for(request: Request) -> str:
    """Read existing CSRF cookie or mint one."""
    return request.cookies.get(CSRF_COOKIE) or secrets.token_urlsafe(24)


def require_session(request: Request) -> dict:
    """Validate the session cookie. Called directly by route handlers.

    The session must also belong to the device that created it. A session token
    lifted from the database (or from a backup, log, or XSS-adjacent leak) is
    useless from anywhere else, because the IP the session was minted for has to
    match the caller. ``X-Forwarded-For`` is deliberately ignored: the proxy is
    local and the header is client-controlled.
    """
    sid = request.cookies.get(SESSION_COOKIE)
    sess = security.get_valid_session(sid)
    if not sess:
        raise HTTPException(status_code=401, detail="Authentication required")
    if not security.session_ip_matches(sess, client_ip(request)):
        security.audit("session_ip_mismatch", "", client_ip(request))
        raise HTTPException(status_code=401, detail="Authentication required")
    return sess


def require_csrf(request: Request) -> None:
    """Double-submit CSRF check for mutating requests.

    The cookie and header must be non-empty, identical, AND the value must be a
    token this server minted for this session. Plain "both values match" is not
    a defence: an attacker who can set a cookie (a sibling subdomain, a
    mis-set SameSite, any cookie-write primitive) can set both halves to a
    value of their choosing and walk straight through. Binding the value to the
    server-side session row means a forged pair is rejected even when the two
    halves agree.
    """
    cookie = request.cookies.get(CSRF_COOKIE, "")
    header = request.headers.get(CSRF_HEADER, "")
    if not cookie or not header:
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
    try:
        matches = hmac.compare_digest(cookie.encode("utf-8"), header.encode("utf-8"))
    except (UnicodeEncodeError, AttributeError):
        matches = False
    if not matches:
        raise HTTPException(status_code=403, detail="Invalid CSRF token")
    # The value must be the one issued to THIS session, not merely self-consistent.
    sid = request.cookies.get(SESSION_COOKIE, "")
    if not security.csrf_valid(sid, cookie):
        raise HTTPException(status_code=403, detail="Invalid CSRF token")


def _verify_admin_password(password: str) -> bool:
    """Argon2 check against the admin row, with hash upgrade on success."""
    admin = security.get_admin()
    if not admin:
        return False
    ok, new_hash = security.verify_password(password, admin["password_hash"])
    if not ok:
        return False
    if new_hash:
        from . import db
        with db.connect() as conn:
            conn.execute(
                "UPDATE admin SET password_hash = ? WHERE id = 1", (new_hash,)
            )
    return True


def require_reauth(request: Request, password: str,
                   allow_window: bool = False) -> bool:
    """Step-up authentication for a sensitive operation. Fails closed.

    The password is required unless the call site opts in with
    ``allow_window=True``, which is reserved for genuinely low-risk actions: a
    recent verification inside ``REAUTH_WINDOW_SECONDS`` then satisfies the
    check, so an administrator who just signed in is not re-prompted. The
    timestamp lives in the server-side session row, never in the client.

    Each call is rate limited and audited, so this is not an unthrottled
    password oracle.
    """
    if not password:
        # Fail closed unless the call site explicitly opted into the window.
        return allow_window and _reauth_recent(request)
    return _verify_and_stamp(request, password)


def require_reauth_strict(request: Request, password: str) -> bool:
    """Always demand the password — for changing it, or revealing secrets.

    The step-up window is deliberately ignored here: these are the operations
    where a stolen session must not be enough on its own.
    """
    if not password:
        return False
    return _verify_and_stamp(request, password)


def _verify_and_stamp(request: Request, password: str) -> bool:
    rate_limit(request, 10, window=60)
    ok = _verify_admin_password(password)
    security.audit("reauth_ok" if ok else "reauth_failed", "",
                   client_ip(request))
    if not ok:
        return False
    _stamp_reauth(request)
    return True


def _stamp_reauth(request: Request) -> None:
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return
    from . import db
    with db.connect() as conn:
        # Ids are stored as digests, so the lookup has to hash the cookie too.
        conn.execute("UPDATE sessions SET reauth_at = ? WHERE id = ?",
                     (db.now(), security._hash_token(sid)))


def _reauth_recent(request: Request) -> bool:
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid:
        return False
    from . import db
    with db.connect() as conn:
        row = conn.execute("SELECT reauth_at FROM sessions WHERE id = ?",
                           (security._hash_token(sid),)).fetchone()
    if not row or not row["reauth_at"]:
        return False
    return (db.now() - row["reauth_at"]) <= REAUTH_WINDOW_SECONDS


def rate_bucket(request: Request, limit: int, window: int = 60,
                route_key: str | None = None) -> str:
    ip = client_ip(request)
    scope = getattr(request, "scope", {}) or {}
    route = scope.get("route")
    rk = route_key or getattr(route, "path", None) or scope.get("path", "") or ""
    return f"rl:{ip}:{rk}:{limit}:{window}"


def rate_limit(request: Request, limit: int, window: int = 60) -> None:
    """Enforce per-IP rate limit. Raises 429 if exceeded.

    Buckets are keyed per route + limit + window, NOT per-IP alone: a single
    shared counter let polling reads (60/min) exhaust the budget a strict
    mutation (login 5/min) was then compared against, 429-ing the first
    legitimate login of the minute.
    """
    ip = client_ip(request)
    # Bucket by route TEMPLATE ("/api/chat/sessions/{sid}") when available so
    # parameterized routes share one honest budget instead of minting a fresh
    # bucket per id; fall back to the concrete path pre-routing.
    bucket = rate_bucket(request, limit, window)
    allowed, remaining = security.rate_limit_check(bucket, limit, window)
    request.state.rate_remaining = remaining
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Try again later.",
            headers={
                "Retry-After": str(
                    security.rate_limit_peek(bucket, limit, window) or window),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
            },
        )
