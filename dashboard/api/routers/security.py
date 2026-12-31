"""Security & account routes — password, sessions, audit.

Single-admin, local-only deployment: password-only auth (Argon2id at
rest) with session + CSRF + rate limits on mutations (no reauth).
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .. import db, security
from ..config import SESSION_COOKIE
from ..deps import (
    client_ip,
    rate_limit,
    require_csrf,
    require_session,
)

router = APIRouter(prefix="/api", tags=["security"])


@router.get("/security")
def security_overview(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 30, window=60)
    chain = security.verify_audit_chain_detail()
    return {
        "sessions": security.list_sessions(),
        "audit": security.recent_audit(60),
        "current": security.session_digest_prefix(request.cookies.get(SESSION_COOKIE, "")),
        "audit_chain_ok": chain["ok"],
        "audit_chain_state": chain["state"],
        # legacy_unkeyed is not a break: no broken_at, but the
        # unverifiable prefix is named so the UI can say so plainly.
        "audit_chain_broken_at": (
            chain["broken_at"]
            if not chain["ok"] and chain["state"] == "broken" else None),
        "audit_chain_verified_from": chain["verified_from"],
        "audit_chain_legacy_until": chain["legacy_until"],
        "audit_chain_unkeyed_count": chain["unkeyed_count"],
    }


class PasswordBody(BaseModel):
    # Accepted for older clients, ignored: no reauth once logged in.
    current: str = ""
    new: str


@router.post("/security/password")
def change_password(body: PasswordBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 3, window=60)  # max 3 password changes/min
    admin = security.get_admin()
    if not admin:
        raise HTTPException(403, "No administrator configured")

    # No current-password reauth once logged in (operator decision).

    # Strength check
    ok, msg = security.password_strength_ok(body.new)
    if not ok:
        raise HTTPException(400, msg)

    # Reuse check — including the CURRENT password, which is not in the
    # history table until it is archived by a change, so history alone
    # let a "change" re-set the same password.
    same, _ = security.verify_password(body.new, admin["password_hash"])
    if same:
        raise HTTPException(400, "New password must differ from the current one.")
    if security.password_reused(body.new):
        raise HTTPException(400, "Password was used recently. Choose a different one.")

    new_hash = security.hash_password(body.new)
    security.record_password_history(admin["password_hash"])  # archive old
    ts = db.now()
    with db.connect() as conn:
        conn.execute(
            "UPDATE admin SET password_hash = ?, password_changed_at = ? WHERE id = 1",
            (new_hash, ts),
        )

    sid = request.cookies.get(SESSION_COOKIE)
    n = security.revoke_all_sessions(except_sid=sid or "")
    security.audit("password_changed", admin["username"], client_ip(request),
                   f"revoked={n}")
    return {"ok": True, "revoked_sessions": n}


class RevokeBody(BaseModel):
    session_id: str = ""


@router.post("/security/sessions/revoke")
def revoke(body: RevokeBody, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 10, window=60)  # max 10 revokes/min
    current = request.cookies.get(SESSION_COOKIE, "")
    if body.session_id:
        # The UI only ever sees the 8-char digest prefix from
        # list_sessions(); that prefix (not a raw token) is the identifier.
        if body.session_id == current or (
                current and body.session_id.strip().lower()
                == security.session_digest_prefix(current)):
            raise HTTPException(400, "Cannot revoke the current session; log out instead")
        result = security.revoke_session_by_prefix(body.session_id)
        if result == 0 and len(body.session_id.strip()) > 16:
            # Back-compat: a caller holding the raw token can still revoke
            # by it (it hashes to the full digest).
            result = 1 if security.revoke_session(body.session_id) else 0
        if result < 0:
            raise HTTPException(409, "Session id prefix is ambiguous")
        if result == 0:
            raise HTTPException(404, "Session not found")
        security.audit("session_revoked", "", client_ip(request), body.session_id[:8])
        return {"ok": True}
    n = security.revoke_all_sessions(except_sid=current)
    security.audit("sessions_revoked", "", client_ip(request), f"n={n}")
    return {"ok": True, "revoked": n}


@router.post("/auth/logout-all")
def logout_all(request: Request) -> dict:
    # Session + CSRF: this revokes the caller's session and writes an audit row,
    # so it must not be reachable cross-site or unauthenticated.
    require_session(request)
    require_csrf(request)
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        security.revoke_session(sid)
    security.audit("logout", "", client_ip(request))
    return {"ok": True}


# ---------------------------------------------------------------------------
# Audit chain verification
# ---------------------------------------------------------------------------
@router.get("/security/audit/verify")
def audit_verify(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 10, window=60)
    chain = security.verify_audit_chain_detail()
    return {
        "ok": chain["ok"],
        "state": chain["state"],
        "broken_at": (chain["broken_at"]
                      if not chain["ok"] and chain["state"] == "broken"
                      else None),
        "verified_from": chain["verified_from"],
        "legacy_until": chain["legacy_until"],
        "unkeyed_count": chain["unkeyed_count"],
        "rows": chain["rows"],
    }
