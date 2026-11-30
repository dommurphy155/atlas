"""Chat routes — multi-agent sessions, terminals, notifications, WebSocket.

Every REST endpoint requires a session and (for mutations) CSRF. Terminal
creation and session deletion additionally require password re-auth, matching
how Atlas treats other destructive surfaces. The WebSocket upgrade validates
the session cookie and Origin before subscribing.
"""
from __future__ import annotations

import asyncio
import json
import os

from fastapi import APIRouter, Request, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from ..deps import require_session, require_csrf, require_reauth, rate_limit
from ..services.chat import store
from ..services.chat import agent as agent_svc
from ..services.chat import terminal as term_svc
from ..services.chat.events import hub, Client
from ..services import harness_service
from .. import security

router = APIRouter(prefix="/api/chat", tags=["chat"])

REVALIDATE_SECONDS = 30  # how often a live WS re-checks its session cookie


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
class NewSession(BaseModel):
    agent: str
    model: str = ""
    cwd: str = ""
    title: str = ""


class Message(BaseModel):
    content: str


class Rename(BaseModel):
    title: str


class NewTerminal(BaseModel):
    cwd: str = ""
    shell: str = ""


class ReadNotes(BaseModel):
    ids: list[str] | None = None


class SettingsUpdate(BaseModel):
    values: dict[str, str]


# ---------------------------------------------------------------------------
# Agents
# ---------------------------------------------------------------------------
@router.get("/agents")
def agents(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    # Fast path: do NOT call harness_service.overview() — that runs each
    # adapter's detect(), which shells out to `<agent> --version` and can block
    # the request for tens of seconds (Hermes loads plugins first). The picker
    # only needs name/display/installed/configured, so use the harness
    # registry + a cheap presence check and skip the slow version probe.
    import shutil
    from pathlib import Path
    items = []
    try:
        for name in harness_service.list_harnesses():
            adapter = harness_service._adapter(name)
            display = getattr(adapter, "display", name)
            installed = False
            for exe in getattr(adapter, "executables", lambda: [name])():
                if shutil.which(exe) or (Path.home() / ".local" / "bin" / exe).exists():
                    installed = True
                    break
            configured = False
            try:
                configured = bool(adapter.config_state().get("points_at_proxy"))
            except Exception:  # noqa: BLE001
                configured = False
            items.append({"name": name, "display": display,
                          "installed": installed, "configured": configured})
    except Exception:  # noqa: BLE001
        items = []
    return {"agents": items}


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
@router.get("/sessions")
def sessions(request: Request, agent: str = "") -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    owned = store.list_sessions(agent or None)
    # Discover existing local harness sessions (read-only) and merge, deduped by
    # (agent, id). Owned sessions take precedence. Discovery failures are
    # reported, not hidden.
    discovered = []
    discovery_error = ""
    try:
        from ..services.chat import discovery
        agents = [agent] if agent else harness_service.list_harnesses()
        for a in agents:
            try:
                discovered.extend(discovery.discover(a))
            except Exception as e:  # noqa: BLE001
                discovery_error = f"{a}: {e}"
    except Exception as e:  # noqa: BLE001
        discovery_error = str(e)
    seen = {(s["agent"], s["id"]) for s in owned}
    merged = list(owned)
    for d in discovered:
        if (d["agent"], d["id"]) not in seen:
            merged.append(d)
            seen.add((d["agent"], d["id"]))
    merged.sort(key=lambda s: s.get("updated_at", 0), reverse=True)
    return {"sessions": merged, "discovered": len(discovered),
            "owned": len(owned), "discovery_error": discovery_error}


@router.post("/sessions")
def new_session(body: NewSession, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    active = len(store.list_sessions())
    try:
        cap = int(store.get_settings().get("chat_max_active", "8"))
    except Exception:
        cap = 8
    if active >= cap:
        raise HTTPException(429, "session limit reached")
    return {"session": store.create_session(body.agent, body.title,
                                            body.model, body.cwd)}


@router.get("/sessions/{sid}")
def get_session(sid: str, request: Request, agent: str = "") -> dict:
    require_session(request)
    sess = store.get_session(sid)
    if sess:
        return {"session": sess, "messages": store.list_messages(sid)}
    # Not one of ours — try to read it as a discovered harness transcript.
    if agent:
        try:
            from ..services.chat import discovery
            hist = discovery.read_history(agent, sid)
            return {
                "session": {"id": sid, "agent": agent, "title": "",
                            "model": "", "status": "done", "history": True,
                            "resumable": True},
                "messages": hist,
            }
        except Exception:  # noqa: BLE001
            pass
    raise HTTPException(404, "unknown session")


@router.post("/sessions/{sid}/message")
async def send_message(sid: str, body: Message, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    if not body.content.strip():
        raise HTTPException(400, "empty message")
    # Fire the agent turn as a background task so the HTTP reply is instant and
    # output arrives over the WebSocket.
    asyncio.create_task(agent_svc.send(sid, body.content))
    return {"ok": True, "queued": True}


@router.patch("/sessions/{sid}")
def rename_session(sid: str, body: Rename, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if not store.get_session(sid):
        raise HTTPException(404, "unknown session")
    store.update_session(sid, title=body.title)
    return {"ok": True}


@router.delete("/sessions/{sid}")
async def delete_session(sid: str, request: Request, password: str = "") -> dict:
    require_session(request)
    require_csrf(request)
    if not require_reauth(request, password):
        raise HTTPException(403, "password confirmation required")
    # Stop any in-flight agent turn before removing the session.
    await agent_svc.cancel(sid)
    store.delete_session(sid)
    return {"ok": True}


@router.post("/sessions/{sid}/cancel")
async def cancel_session(sid: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    ok = await agent_svc.cancel(sid)
    return {"ok": ok}


# ---------------------------------------------------------------------------
# Terminals
# ---------------------------------------------------------------------------
@router.post("/terminals")
async def new_terminal(body: NewTerminal, request: Request,
                       password: str = "") -> dict:
    require_session(request)
    require_csrf(request)
    try:
        require_reauth_flag = store.get_settings().get("terminal_require_reauth",
                                                       "true") == "true"
    except Exception:
        require_reauth_flag = True
    if require_reauth_flag and not require_reauth(request, password):
        raise HTTPException(403, "password confirmation required")
    res = term_svc.create(cwd=body.cwd, shell=body.shell)
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "terminal failed"))
    return res


@router.get("/terminals")
def list_terminals(request: Request) -> dict:
    require_session(request)
    return {"terminals": term_svc.list_terminals()}


@router.delete("/terminals/{tid}")
def delete_terminal(tid: str, request: Request, password: str = "") -> dict:
    require_session(request)
    require_csrf(request)
    if not require_reauth(request, password):
        raise HTTPException(403, "password confirmation required")
    return {"ok": term_svc.kill(tid)}


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
@router.get("/notifications")
def notifications(request: Request) -> dict:
    require_session(request)
    notes = store.list_notifications()
    unread = sum(1 for n in notes if not n["read"])
    return {"notifications": notes, "unread": unread}


@router.post("/notifications/read")
def notifications_read(body: ReadNotes, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    store.mark_notifications_read(body.ids)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@router.get("/settings")
def get_settings(request: Request) -> dict:
    require_session(request)
    return {"settings": store.get_settings()}


@router.post("/settings")
def set_settings(body: SettingsUpdate, request: Request, password: str = "") -> dict:
    require_session(request)
    require_csrf(request)
    # Flipping the terminal security toggle weakens re-auth, so it must be
    # confirmed with the password — rejecting it outright was both a lockout
    # (the UI could never turn it back on) and no proof of intent.
    if "terminal_require_reauth" in body.values:
        if not require_reauth(request, password):
            raise HTTPException(403, "password confirmation required")
    return {"settings": store.set_settings(body.values)}


# ---------------------------------------------------------------------------
# WebSocket — multiplexed live stream
# ---------------------------------------------------------------------------
def _origin_ok(ws: WebSocket) -> bool:
    origin = ws.headers.get("origin", "")
    if not origin:
        return True  # non-browser (tests) / same-origin sometimes omits
    try:
        from urllib.parse import urlparse
        from ..config import ALLOWED_HOSTS
        host = urlparse(origin).hostname or ""
        if not ALLOWED_HOSTS:
            return True
        return host in ALLOWED_HOSTS or host in ("localhost", "127.0.0.1")
    except Exception:  # noqa: BLE001
        return False


@router.websocket("/ws")
async def chat_ws(ws: WebSocket) -> None:
    # Validate session cookie from the upgrade request.
    sid_cookie = ws.cookies.get("atlas_session")
    if not security.get_valid_session(sid_cookie):
        await ws.close(code=1008)
        return
    if not _origin_ok(ws):
        await ws.close(code=1008)
        return

    await ws.accept()
    client = Client()
    hub.register(client)

    async def _receiver() -> None:
        while True:
            msg = await ws.receive_text()
            try:
                data = json.loads(msg)
            except Exception:  # noqa: BLE001
                continue
            t = data.get("t")
            if t == "subscribe":
                stream = data.get("sid") or data.get("tid")
                if stream:
                    await hub.subscribe(client, stream)
            elif t == "terminal_input":
                term_svc.write(data.get("tid", ""), data.get("data", ""))
            elif t == "terminal_resize":
                term_svc.resize(data.get("tid", ""),
                                int(data.get("cols", 80)), int(data.get("rows", 24)))
            elif t == "ping":
                await ws.send_text('{"t":"pong"}')

    async def _sender() -> None:
        while True:
            frame = await client.queue.get()
            if frame is None:
                break
            try:
                await ws.send_text(json.dumps(frame))
            except Exception:  # noqa: BLE001
                break

    async def _watchdog() -> None:
        """Drop the stream when the session behind it stops being valid.

        The cookie is only checked at upgrade time; without this an expired or
        revoked session (logout, revoke-all) would keep an authenticated live
        terminal output stream open indefinitely.
        """
        while True:
            await asyncio.sleep(REVALIDATE_SECONDS)
            try:
                ok = await asyncio.to_thread(security.get_valid_session, sid_cookie)
            except Exception:  # noqa: BLE001
                return
            if not ok:
                try:
                    await ws.close(code=1008)
                except Exception:  # noqa: BLE001
                    pass
                return

    try:
        await asyncio.gather(_receiver(), _sender(), _watchdog())
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        hub.unregister(client)
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
