"""Setup + auth routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from .. import db, security
from ..config import (
    PUBLIC_TLS,
    RATE_LIMIT_LOGIN,
    SESSION_ABSOLUTE_SECONDS,
    SESSION_COOKIE,
)
from ..http_cache import cached_json
from ..deps import (
    CSRF_COOKIE,
    client_ip,
    local_session_allowed,
    rate_bucket,
    rate_limit,
    require_session,
)

router = APIRouter(prefix="/api", tags=["auth"])

COOKIE_SECURE = PUBLIC_TLS  # Secure flag when served over TLS


# ---------------------------------------------------------------------------
# Status (public — used to determine setup vs login vs app)
# ---------------------------------------------------------------------------
@router.get("/auth/status")
def auth_status(request: Request):
    admin = security.admin_exists()
    sess = None
    if admin:
        sid = request.cookies.get(SESSION_COOKIE)
        sess = security.get_valid_session(sid) if sid else None
        # Same IP pinning require_session enforces: status must not report
        # authenticated for a session replayed from another address.
        if sess and not security.session_ip_matches(sess, client_ip(request)):
            sess = None
    # Lockout state on load, so the login page shows the countdown
    # after a reload instead of a clean form that bounces (swarm4).
    retry = 0
    if admin and not sess:
        bucket = rate_bucket(request, RATE_LIMIT_LOGIN, 60,
                             route_key="/api/auth/login")
        retry = max(security.lockout_remaining(client_ip(request)),
                    security.rate_limit_peek(bucket, RATE_LIMIT_LOGIN, 60))
    return cached_json(request, {
        "configured": admin,
        "authenticated": bool(sess),
        "login_retry_after": retry,
    }, max_age=0)


# ---------------------------------------------------------------------------
# First-run setup — wizard only, never over HTTP.
#
# The first administrator is created by the setup wizard
# (setup/dashboard_setup.ensure_admin) on the local console BEFORE the
# dashboard is started or exposed. This endpoint therefore accepts no
# password ever: it returns 410 with instructions instead of offering a
# first-come-first-served admin claim to anyone who can reach the port.
# (The former setup-token flow was removed in the engineering cleanup.)
# ---------------------------------------------------------------------------
@router.post("/setup/complete")
def setup_complete(request: Request) -> dict:
    rate_limit(request, 3, window=60)
    raise HTTPException(
        410,
        "Atlas is not configured yet. Run the setup wizard on this machine "
        "(`atlas install` or `./install.sh`) to create the administrator, "
        "then reload this page.",
    )


# ---------------------------------------------------------------------------
# Login / logout
# ---------------------------------------------------------------------------
class LoginBody(BaseModel):
    # Login identifier: email OR username (username/email aliases for
    # older clients, e.g. the TUI sends username).
    identifier: str = ""
    username: str = ""
    email: str = ""
    password: str


@router.post("/auth/login")
def login(body: LoginBody, request: Request, response: Response) -> dict:
    ip = client_ip(request)

    # Rate limiting (stricter than lockout — per-IP, per-minute).
    # Peek first, count only FAILURES below: successful sign-ins by
    # the legit admin (phone+laptop+TUI) must not burn the budget
    # that then locks them out (swarm4).
    bucket = rate_bucket(request, RATE_LIMIT_LOGIN, 60)
    wait = security.rate_limit_peek(bucket, RATE_LIMIT_LOGIN, 60)
    if wait > 0:
        raise HTTPException(
            429, "Too many attempts. Try again later.",
            headers={"Retry-After": str(wait)},
        )

    # Escalating lockout for password attempts (5→60s, 10→3m, 20→5m max).
    remaining = security.lockout_remaining(ip)
    if remaining > 0:
        raise HTTPException(
            429,
            "Too many attempts. Try again later.",
            headers={"Retry-After": str(remaining)},
        )

    admin = security.get_admin()
    if not admin:
        raise HTTPException(409, "Not configured")

    ident = (body.identifier or body.username or body.email or "").strip().lower()
    ident_ok = bool(ident) and ident in {
        (admin.get("username") or "").strip().lower(),
        (admin.get("email") or "").strip().lower(),
    }
    ok, new_hash = security.verify_password(body.password, admin["password_hash"])
    ok = ok and ident_ok
    security.record_login(ip, ident[:120], ok)
    if not ok:
        security.rate_limit_check(bucket, RATE_LIMIT_LOGIN, 60)
        security.audit("login_failed", "", ip)
        raise HTTPException(401, "Invalid credentials")

    # Upgrade hash if params changed
    if new_hash:
        with db.connect() as conn:
            conn.execute(
                "UPDATE admin SET password_hash = ? WHERE id = 1", (new_hash,)
            )

    # Rotate: revoke old cookie's session if any, mint fresh
    old = request.cookies.get(SESSION_COOKIE)
    if old:
        security.revoke_session(old)
    sid = security.create_session(ip, request.headers.get("user-agent", ""))
    # The CSRF value is minted inside create_session and bound to the session
    # row; reading it back keeps cookie, header, and stored value identical.
    # MINTING A NEW ONE HERE would break every mutating request.
    with db.connect() as conn:
        row = conn.execute("SELECT csrf_token FROM sessions WHERE id = ?",
                           (security._hash_token(sid),)).fetchone()
        csrf = row["csrf_token"]
    _set_cookies(response, sid, csrf)
    security.audit("login_success", admin["username"], ip)
    return {"ok": True, "csrf_token": csrf}


@router.post("/auth/local-session")
def local_session(request: Request, response: Response) -> dict:
    """Passwordless session for local clients holding the token (the TUI).

    Loopback alone is not a credential: nginx and the Atlas tunnel also
    peer from 127.0.0.1, and any local process could reach this port.
    The caller must be direct loopback with NO tunnel/forwarding markers
    AND present X-Atlas-Local-Token matching the 0600 token file in the
    dashboard data dir (or the operator opted into loopback-only trust
    via ATLAS_ALLOW_LOCAL_SESSION=1) — see deps.local_session_allowed.
    Like every session, it needs no password reauth for any action.
    """
    if not local_session_allowed(request):
        security.audit("local_session_denied", "", client_ip(request))
        raise HTTPException(403, "Local session denied")
    rate_limit(request, 10, window=60)
    admin = security.get_admin()
    if not admin:
        raise HTTPException(409, "Not configured")
    peer = request.client.host if request.client else "127.0.0.1"
    old = request.cookies.get(SESSION_COOKIE)
    if old:
        security.revoke_session(old)
    sid = security.create_session(peer, request.headers.get("user-agent", ""))
    with db.connect() as conn:
        row = conn.execute("SELECT csrf_token FROM sessions WHERE id = ?",
                           (security._hash_token(sid),)).fetchone()
        csrf = row["csrf_token"]
    # secure=False: this session is minted over plain-HTTP loopback, and a
    # Secure cookie would never be sent back over http://127.0.0.1 (httpx
    # and browsers both refuse) — every TUI request 401'd when
    # DASHBOARD_PUBLIC_TLS=1. Safe here: only direct loopback can mint it,
    # and the cookie is host-scoped to 127.0.0.1, never the public name.
    _set_cookies(response, sid, csrf, secure=False)
    security.audit("local_session", admin["username"], peer)
    return {"ok": True, "csrf_token": csrf, "local": True,
            "username": admin["username"]}


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict:
    # Rate-limited, and the revoke+audit only happen for a session that
    # actually existed: previously any unauthenticated caller could flood
    # the audit log with logout rows for arbitrary strings. Cookies are
    # always cleared so an expired-session logout still works from the UI.
    rate_limit(request, 10, window=60)
    sid = request.cookies.get(SESSION_COOKIE)
    if sid and security.revoke_session(sid):
        security.audit("logout", "", client_ip(request))
    response.delete_cookie(SESSION_COOKIE, secure=COOKIE_SECURE,
                           samesite="strict", httponly=True)
    response.delete_cookie(CSRF_COOKIE, secure=COOKIE_SECURE,
                           samesite="strict", httponly=False)
    return {"ok": True}


@router.get("/auth/me")
def me(request: Request):
    sess = require_session(request)
    admin = security.get_admin() or {}
    # Heal CSRF desync: return the token bound to THIS session (minting
    # one for pre-v3 rows that have none) and re-set the cookie, rather
    # than echoing whatever stale/missing cookie arrived. This is the
    # frontend's refresh endpoint after an "Invalid CSRF token" 403 —
    # echoing the cookie made recovery impossible. Safe to disclose to
    # the authenticated same-origin caller: the cookie is JS-readable
    # by design (double-submit), and a cross-origin caller cannot read
    # this response.
    csrf = security.csrf_for_session(
        request.cookies.get(SESSION_COOKIE, ""))
    # The healed cookie rides the 304 too (cached_json merges headers
    # into both) — a revalidation must not lose the CSRF heal.
    headers = {}
    if csrf:
        from starlette.responses import Response as _Resp
        _probe = _Resp()
        _probe.set_cookie(
            CSRF_COOKIE, csrf, httponly=False, secure=COOKIE_SECURE,
            samesite="strict", max_age=SESSION_ABSOLUTE_SECONDS, path="/",
        )
        headers["set-cookie"] = _probe.headers["set-cookie"]
    return cached_json(request, {
        "username": admin.get("username", "admin"),
        "email": admin.get("email") or "",
        # session_id intentionally omitted — no info leak to frontend
        "session": {
            k: sess[k] for k in ("created_at", "expires_at", "ip") if k in sess
        },
        "csrf_token": csrf,
    }, max_age=0, headers=headers)


def _set_cookies(response: Response, sid: str, csrf: str,
                 secure: bool = COOKIE_SECURE) -> None:
    response.set_cookie(
        SESSION_COOKIE, sid, httponly=True, secure=secure,
        samesite="strict", max_age=SESSION_ABSOLUTE_SECONDS, path="/",
    )
    # CSRF cookie is readable by JS (double-submit pattern).
    response.set_cookie(
        CSRF_COOKIE, csrf, httponly=False, secure=secure,
        samesite="strict", max_age=SESSION_ABSOLUTE_SECONDS, path="/",
    )
