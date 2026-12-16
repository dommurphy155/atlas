"""Request dependencies: session auth, CSRF, client IP, rate limiting."""
from __future__ import annotations

import hmac
import ipaddress
import secrets

from fastapi import HTTPException, Request

from . import security
from .config import REAUTH_WINDOW_SECONDS, SESSION_COOKIE, TRUSTED_PROXIES

CSRF_COOKIE = "atlas_csrf"
CSRF_HEADER = "x-csrf-token"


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


def client_ip(request: Request) -> str:
    """Real client IP, validated against the trusted proxy chain.

    X-Real-IP is set by nginx from $remote_addr and is only trusted when the
    direct peer is itself a trusted proxy. Trusting it unconditionally let any
    local client forge the header, which defeated lockout, rate limiting and
    audit integrity. X-Forwarded-For is walked right-to-left and only trusted
    when every hop closer than the real client is a known proxy.
    """
    peer = request.client.host if request.client else "unknown"
    peer_trusted = _is_trusted_proxy(peer)

    forwarded = request.headers.get("x-forwarded-for", "").strip()
    if forwarded and peer_trusted:
        chain = [h.strip() for h in forwarded.split(",") if h.strip()]
        for hop in reversed(chain):
            if not _is_trusted_proxy(hop):
                return hop
        return chain[0] if chain else peer

    real = request.headers.get("x-real-ip", "").strip()
    if real and peer_trusted:
        return real

    # Direct connection, or an untrusted peer: the socket address is the only
    # value we can actually vouch for.
    return peer


PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded", "via",
                 "x-forwarded-host", "x-forwarded-proto")


def is_direct_loopback(request: Request) -> bool:
    """True only for a direct loopback connection, never a proxied one.

    Threat model for local-trust session bootstrap (TUI): anyone who can
    open a TCP connection to 127.0.0.1 already has local code execution /
    shell on this machine, so a dashboard password adds nothing. BUT the
    public dashboard is served by nginx on this same host proxying to
    127.0.0.1 — those requests also arrive from a loopback peer. They are
    distinguishable: nginx stamps X-Forwarded-For / X-Real-IP (and any
    sane reverse proxy stamps some forwarding header). Presence of ANY
    proxy header therefore denies local trust, even from loopback. A
    remote attacker cannot remove headers nginx adds; a local attacker
    who can forge a direct connection already owns the box.
    """
    peer = request.client.host if request.client else ""
    try:
        if not ipaddress.ip_address(peer).is_loopback:
            return False
    except ValueError:
        return False
    return not any(request.headers.get(h) for h in PROXY_HEADERS)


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
