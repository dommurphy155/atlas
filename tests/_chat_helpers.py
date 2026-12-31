"""Shared chat-test helpers (extracted verbatim from
``test_chat_backend_extra.py`` so other modules stop copying them).

The TestClient's socket peer is the literal ``"testclient"``, and sessions
are pinned to the IP they were minted for — hence ``CLIENT_IP`` below.
"""
from __future__ import annotations

CLIENT_IP = "testclient"


def signed_in_client(password: str, step_up: bool):
    """A TestClient holding a real session minted by the server.

    The CSRF value is the one bound to the session row: a self-consistent
    cookie/header pair is no longer enough, so a fixture cannot invent one.
    """
    from fastapi.testclient import TestClient

    from dashboard.api import db as _db
    from dashboard.api import security
    from dashboard.api.main import app

    security.create_admin("admin", password)
    # Sessions are IP-pinned and the TestClient's socket peer is the literal
    # "testclient", so mint for the address the caller will actually present.
    sid = security.create_session(CLIENT_IP, "pytest")
    with _db.connect() as conn:
        csrf = conn.execute(
            "SELECT csrf_token FROM sessions WHERE id = ?",
            (security._hash_token(sid),),
        ).fetchone()["csrf_token"]
        if step_up:
            # A real sign-in stamps the step-up window; the session here is
            # minted directly, so stamp it in its place.
            conn.execute("UPDATE sessions SET reauth_at = ? WHERE id = ?",
                         (_db.now(), security._hash_token(sid)))
    # Use testserver.local base_url so cookies match the server's expected domain
    client = TestClient(app, base_url="http://testserver.local")
    client.cookies.set("atlas_session", sid, domain="testserver.local")
    client.cookies.set("atlas_csrf", csrf, domain="testserver.local")
    client.headers["x-csrf-token"] = csrf
    return client
