"""Local dashboard API client for the Atlas TUI.

Talks to the dashboard HTTP API on loopback (default 127.0.0.1:8080) with
the same session cookie + CSRF double-submit the web UI uses. Loopback
needs no password, but it does need proof of local file access: the
dashboard mints a local session only for a direct loopback caller
presenting X-Atlas-Local-Token matching the 0600 token file in the
dashboard data dir (proxied/tunnelled requests are denied server-side).
Credentials (ATLAS_TUI_USERNAME / ATLAS_TUI_PASSWORD, else login form)
are only a fallback for a remote ATLAS_TUI_URL — the token is never
sent to a non-loopback URL.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx


def _local_token() -> str:
    """Read the dashboard's local-session token file, if present.

    Mirrors dashboard.api.config: DASHBOARD_LOCAL_TOKEN_FILE wins, then
    DASHBOARD_DATA_DIR/local_token, ATLAS_DATA_DIR/dashboard/local_token,
    else <repo>/data/dashboard/local_token (repo data/local_token also
    checked for hand-placed tokens).
    """
    candidates: list[Path] = []
    explicit = os.environ.get("DASHBOARD_LOCAL_TOKEN_FILE") or \
        os.environ.get("ATLAS_LOCAL_TOKEN_FILE")
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("DASHBOARD_DATA_DIR"):
        candidates.append(Path(os.environ["DASHBOARD_DATA_DIR"]) / "local_token")
    if os.environ.get("ATLAS_DATA_DIR"):
        candidates.append(
            Path(os.environ["ATLAS_DATA_DIR"]) / "dashboard" / "local_token")
    repo = Path(__file__).resolve().parent.parent
    candidates.append(repo / "data" / "dashboard" / "local_token")
    candidates.append(repo / "data" / "local_token")
    for path in candidates:
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if token:
            return token
    return ""


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("localhost", "::1") or host.startswith("127.") \
        or host.endswith(".localhost")


class AtlasClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url or os.environ.get(
            "ATLAS_TUI_URL", "http://127.0.0.1:8080")).rstrip("/")
        # trust_env=False: a stray http_proxy/NO_PROXY in the shell must not
        # route loopback dashboard traffic through a proxy (bit us before).
        self._http = httpx.Client(base_url=self.base_url, timeout=15.0,
                                  trust_env=False)
        self.csrf = ""
        self.username = ""

    # -- auth ------------------------------------------------------------
    def login(self, username: str, password: str) -> dict:
        r = self._http.post("/api/auth/login",
                            json={"username": username, "password": password})
        r.raise_for_status()
        data = r.json()
        self.csrf = data.get("csrf_token", "")
        self.username = username
        return data

    def local_login(self) -> bool:
        """Token-backed loopback session; False if server denies (remote)."""
        try:
            headers = {}
            if _is_loopback_url(getattr(self, "base_url", "")):
                token = _local_token()
                if token:
                    headers["X-Atlas-Local-Token"] = token
            r = self._http.post("/api/auth/local-session", json={},
                                headers=headers)
            if r.status_code != 200:
                return False
            data = r.json()
        except Exception:
            return False
        self.csrf = data.get("csrf_token", "")
        self.username = data.get("username", "")
        return bool(self.csrf)

    def login_from_env(self) -> bool:
        user = os.environ.get("ATLAS_TUI_USERNAME", "")
        pw = os.environ.get("ATLAS_TUI_PASSWORD", "")
        if not (user and pw):
            return False
        self.login(user, pw)
        return True

    # -- plumbing ----------------------------------------------------------
    def get(self, path: str) -> Any:
        r = self._http.get(path)
        if r.status_code == 401 and self.local_login():
            r = self._http.get(path)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, body: dict | None = None) -> Any:
        r = self._http.post(path, json=body or {},
                            headers={"X-CSRF-Token": self.csrf})
        r.raise_for_status()
        return r.json() if r.content else {}

    # -- dashboard surfaces --------------------------------------------------
    def overview(self) -> dict:
        return self.get("/api/overview")

    def harness_usage(self) -> dict:
        return self.get("/api/analytics/harness-usage")

    def live(self) -> dict:
        return self.get("/api/live")

    def logs(self) -> dict:
        return self.get("/api/logs")

    def sessions(self, agent: str, limit: int = 30) -> dict:
        return self.get(f"/api/chat/sessions?agent={agent}&limit={limit}")

    def session(self, sid: str) -> dict:
        return self.get(f"/api/chat/sessions/{sid}")

    def new_session(self, agent: str) -> dict:
        return self.post("/api/chat/sessions", {"agent": agent})

    def send_message(self, sid: str, content: str) -> dict:
        return self.post(f"/api/chat/sessions/{sid}/message",
                         {"content": content})

    def rooms(self) -> dict:
        return self.get("/api/room/rooms")

    def room_create(self, title: str, cwd: str = "") -> dict:
        return self.post("/api/room/rooms",
                         {"title": title, "cwd": cwd or None})

    def room_timeline(self, room_id: str) -> dict:
        return self.get(f"/api/room/rooms/{room_id}/timeline?limit=200")

    def room_detail(self, room_id: str) -> dict:
        return self.get(f"/api/room/rooms/{room_id}")

    def room_tasks(self, room_id: str) -> dict:
        return self.get(f"/api/room/rooms/{room_id}/tasks")

    def room_approvals(self, room_id: str) -> dict:
        return self.get(f"/api/room/rooms/{room_id}/approvals")

    def room_post(self, room_id: str, content: str) -> dict:
        return self.post(f"/api/room/rooms/{room_id}/messages",
                         {"content": content})

    def room_approval(self, room_id: str, approval_id: str,
                      decision: str) -> dict:
        return self.post(
            f"/api/room/rooms/{room_id}/approvals/{approval_id}",
            {"decision": decision})

    def room_stop_all(self, room_id: str) -> dict:
        return self.post(f"/api/room/rooms/{room_id}/stop-all", {})
