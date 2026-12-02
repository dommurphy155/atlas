"""Chat routes — multi-agent sessions, terminals, notifications, WebSocket.

Every REST endpoint requires a session and (for mutations) CSRF. Genuinely
sensitive surfaces (deleting a session, opening or closing a PTY, flipping the
terminal security toggle) call :func:`require_reauth`, which honours a recent
password verification — so an administrator who signed in is not re-prompted
for ordinary work. The WebSocket upgrade validates the session cookie and
Origin, and each subscription is authorised against the session registry.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading

from fastapi import APIRouter, Request, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from ..config import SESSION_COOKIE
from ..deps import require_session, require_csrf, require_reauth, require_reauth_strict, rate_limit
from ..services.chat import store
from ..services.chat import runtime as agent_svc
from ..services.chat import terminal as term_svc
from ..services.chat import providers
from ..services.chat.platform import get_platform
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
    password: str = ""


class DeleteBody(BaseModel):
    password: str = ""


class ReadNotes(BaseModel):
    ids: list[str] | None = None


class SettingsUpdate(BaseModel):
    values: dict[str, str]
    password: str = ""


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
# Slash commands — what "/" can offer in the composer
# ---------------------------------------------------------------------------
def _skill_names() -> list:
    """Skill directory names, one level deep, sorted. Read straight off disk:
    a skill is a directory with a SKILL.md, nothing more."""
    out = []
    for root in (os.path.expanduser("~/.hermes/skills"),):
        for dirpath, dirnames, filenames in os.walk(root):
            if "SKILL.md" in filenames:
                out.append(os.path.basename(dirpath))
            # Only descend a couple of levels; skills are shallow by convention.
            if dirpath.count(os.sep) - root.count(os.sep) >= 2:
                dirnames[:] = []
    return sorted(set(out))


def _plugin_names() -> list:
    root = os.path.expanduser("~/.hermes/plugins")
    try:
        return sorted(d for d in os.listdir(root)
                      if os.path.isdir(os.path.join(root, d)))
    except OSError:
        return []


@router.get("/commands")
def commands(request: Request) -> dict:
    """Everything the composer's "/" menu can insert.

    Agents come from the harness registry (only installed ones are offered —
    a command that cannot run is worse than no command). Skills and plugins are
    read from the profile directory, so a newly dropped-in skill appears on the
    next keystroke without a restart.
    """
    require_session(request)
    # Only installed agents are offered: a command that cannot run is worse
    # than no command at all. Same cheap presence check the /agents picker uses
    # — no `--version` probing, which can block for tens of seconds.
    import shutil
    from pathlib import Path

    agents = []
    try:
        for name in harness_service.list_harnesses():
            adapter = harness_service._adapter(name)
            installed = False
            for exe in getattr(adapter, "executables", lambda: [name])():
                if shutil.which(exe) or (Path.home() / ".local" / "bin" / exe).exists():
                    installed = True
                    break
            if installed:
                agents.append({"name": name,
                               "display": getattr(adapter, "display", name)})
    except Exception:  # noqa: BLE001
        agents = []
    return {
        "agents": agents,
        "skills": _skill_names(),
        "plugins": _plugin_names(),
    }


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
@router.get("/sessions")
def sessions(request: Request, agent: str = "", limit: int = 200) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    owned = store.list_sessions(agent or None,
                                owner=request.cookies.get(SESSION_COOKIE, ""))
    # Discover existing local harness sessions (read-only) and merge, deduped by
    # (agent, id). Owned sessions take precedence. Discovery runs off the event
    # loop because scanning a real home directory takes seconds; failures are
    # reported, not hidden.
    limit = max(1, min(int(limit), 1000))
    from ..services.chat import cache as disc_cache

    def _scan(a: str, lim: int) -> tuple[list, str]:
        from ..services.chat import discovery
        try:
            return discovery.discover(a, limit=lim), ""
        except Exception as e:  # noqa: BLE001
            return [], f"{a}: {e}"

    agents = [agent] if agent else harness_service.list_harnesses()
    discovered: list = []
    discovery_error = ""
    stale = False
    for a in agents:
        hit = disc_cache.get(a, limit)
        if hit is None:
            # Nothing cached yet: pay for one scan so the first open is correct.
            rows, err = _scan(a, limit)
            disc_cache.refresh(a, limit, _scan)
            discovered.extend(rows)
            if err:
                discovery_error = err
        else:
            rows, err, is_stale = hit
            discovered.extend(rows)
            stale = stale or is_stale
            if err:
                discovery_error = err
            if is_stale:
                # Serve the stale rows now, refresh behind the caller's back.
                threading.Thread(target=disc_cache.refresh,
                                 args=(a, limit, _scan), daemon=True).start()
    # Activity across every source: an owned row carries the timestamp of its
    # newest stored message (a CLI turn included, once adopted), and a
    # discovered row carries its transcript's own last-record time. Merge by
    # real activity, newest first, so a session used anywhere rises to the top.
    activity: dict = {}
    for s in owned:
        activity[(s["agent"], s["id"])] = store.last_activity(s["id"]) or s.get(
            "updated_at", 0)
    for d in discovered:
        activity[(d["agent"], d["id"])] = d.get("updated_at", 0)
    seen = {(s["agent"], s["id"]) for s in owned}
    merged = list(owned)
    for d in discovered:
        if (d["agent"], d["id"]) not in seen:
            merged.append(d)
            seen.add((d["agent"], d["id"]))
    for s in merged:
        s["activity_at"] = activity.get((s["agent"], s["id"]),
                                        s.get("updated_at", 0))
    merged.sort(key=lambda s: (s.get("activity_at") or 0, s.get("id") or ""),
                reverse=True)
    return {"sessions": merged, "discovered": len(discovered),
            "owned": len(owned), "discovery_error": discovery_error,
            "stale": stale, "busy": agent_svc.busy_ids()}


@router.post("/sessions")
def new_session(body: NewSession, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    # Cap concurrent *live* sessions, not every row ever created — otherwise
    # the limit is reached permanently after enough history accumulates.
    active = len(agent_svc.busy_ids())
    try:
        cap = int(store.get_settings().get("chat_max_active", "8"))
    except Exception:
        cap = 8
    if active >= cap:
        raise HTTPException(429, "session limit reached")
    try:
        default_agent = store.get_settings().get("chat_default_agent", "")
    except Exception:  # noqa: BLE001
        default_agent = ""
    agent = body.agent or default_agent
    if not agent:
        raise HTTPException(400, "no agent selected")
    # An empty cwd used to spawn the agent wherever the API process happens to
    # sit. Default to the agent workspace: a tree the systemd unit declares
    # writable, so agents can actually write files instead of hitting EROFS.
    cwd = body.cwd or providers.agent_workspace()
    return {"session": store.create_session(agent, body.title, body.model,
                                            cwd,
                                            owner=request.cookies.get(SESSION_COOKIE, ""))}


@router.get("/sessions/{sid}")
def get_session(sid: str, request: Request, agent: str = "") -> dict:
    require_session(request)
    sess = store.get_session(sid,
                             owner=request.cookies.get(SESSION_COOKIE, ""))
    if sess:
        return {"session": sess, "messages": store.list_messages(sid),
                "events": store.list_events(sid)}
    # Not one of ours — try to read it as a discovered harness transcript.
    if agent:
        try:
            from ..services.chat import discovery
            hist = discovery.read_history(agent, sid)[:2000]
            return {
                "session": {"id": sid, "agent": agent, "title": "",
                            "model": "", "status": "done", "history": True,
                            "resumable": True},
                "messages": hist,
                "events": [],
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
    sess = store.get_session(sid)
    if not sess:
        # A discovered history row has no Atlas row yet. Adopt it: the ref is
        # already known, so the provider resumes the real conversation.
        discovered = None
        try:
            from ..services.chat import discovery
            for a in harness_service.list_harnesses():
                for d in discovery.discover(a, limit=1000):
                    if d["id"] == sid:
                        discovered = d
                        break
                if discovered:
                    break
        except Exception:  # noqa: BLE001
            discovered = None
        if not discovered or not discovered.get("resumable"):
            raise HTTPException(404, "unknown session")
        sess = store.create_session(discovered["agent"],
                                    discovered.get("title", ""), "",
                                    discovered.get("cwd", ""))
        # Carry the discovered id over so the provider resumes it, not a new one.
        store.update_session(sess["id"], agent_ref=sid)
        sess = store.get_session(sess["id"])
    # Claim the session atomically: a second send in the same tick must not
    # slip past the guard and interleave into the same stream.
    if not await agent_svc.try_begin(sid):
        raise HTTPException(409, "a turn is already running for this session")

    async def _run() -> None:
        try:
            await agent_svc.send(sid, body.content)
        finally:
            agent_svc.release(sid)

    # The turn runs in the background; output arrives over the WebSocket. The
    # task is tracked so a crash cannot leave the row stuck at "active".
    task = asyncio.create_task(_run())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    # When a history row was adopted, hand back the owned id so the client can
    # switch to it instead of posting to an id that only exists on disk.
    return {"ok": True, "queued": True, "session_id": sess["id"],
            "adopted": sess["id"] != sid}


_TASKS: set = set()


@router.patch("/sessions/{sid}")
def rename_session(sid: str, body: Rename, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if not store.get_session(sid):
        raise HTTPException(404, "unknown session")
    store.update_session(sid, title=body.title)
    return {"ok": True}


@router.delete("/sessions/{sid}")
async def delete_session(sid: str, request: Request,
                         body: DeleteBody | None = None) -> dict:
    require_session(request)
    require_csrf(request)
    password = (body.password if body else "") or ""
    # A signed-in administrator is not re-prompted: the session is the proof.
    # The password is still accepted for callers that have it.
    if not require_reauth(request, password, allow_window=True):
        raise HTTPException(403, "password confirmation required")
    # Stop any in-flight agent turn before removing the session.
    await agent_svc.cancel(sid)
    store.delete_session(sid)
    hub.forget(sid)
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
async def new_terminal(body: NewTerminal, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    try:
        # Fail closed: an unreadable settings row must not silently open a root
        # shell. The flag defaults to True and only an explicit "false" disables.
        require_reauth_flag = store.get_settings().get("terminal_require_reauth",
                                                       "true") != "false"
    except Exception:  # noqa: BLE001
        require_reauth_flag = True
    if require_reauth_flag and not require_reauth(request, body.password,
                                                  allow_window=True):
        raise HTTPException(403, "password confirmation required")
    try:
        default_shell = store.get_settings().get("terminal_shell", "")
    except Exception:  # noqa: BLE001
        default_shell = ""
    res = term_svc.create(cwd=body.cwd, shell=body.shell or default_shell,
                          owner=request.cookies.get(SESSION_COOKIE, ""))
    if not res.get("ok"):
        raise HTTPException(400, res.get("error", "terminal failed"))
    return res


@router.get("/terminals")
def list_terminals(request: Request) -> dict:
    require_session(request)
    return {"terminals": term_svc.list_terminals(
        owner=request.cookies.get(SESSION_COOKIE, ""))}


@router.delete("/terminals/{tid}")
async def delete_terminal(tid: str, request: Request,
                          body: DeleteBody | None = None) -> dict:
    require_session(request)
    require_csrf(request)
    password = (body.password if body else "") or ""
    # Closing a terminal is not a step-up operation: the session is the proof.
    if not require_reauth(request, password, allow_window=True):
        raise HTTPException(403, "password confirmation required")
    if not term_svc.owned_by(tid, request.cookies.get(SESSION_COOKIE, "")):
        raise HTTPException(404, "unknown terminal")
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
def set_settings(body: SettingsUpdate, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    # Flipping the terminal security toggle weakens re-auth, so it must be
    # confirmed with the password — rejecting it outright was both a lockout
    # (the UI could never turn it back on) and no proof of intent.
    if "terminal_require_reauth" in body.values:
        # Weakening the terminal security toggle must always be proven, never
        # inferred from a recent sign-in.
        if not require_reauth_strict(request, body.password):
            raise HTTPException(403, "password confirmation required")
    # The shell is executed as root via Popen([shell]); only allow-list the
    # platform's own candidates and demand re-auth for any terminal setting.
    if "terminal_shell" in body.values:
        if not require_reauth_strict(request, body.password):
            raise HTTPException(403, "password confirmation required")
        allowed = {os.path.basename(c) for c in get_platform().shell_candidates() if c}
        if os.path.basename(body.values["terminal_shell"]) not in allowed:
            raise HTTPException(400, "unsupported shell")
    values = {k: str(v) for k, v in body.values.items()}
    # Reject a nonsense permission mode rather than silently falling back: an
    # operator who types "readonly" must not get full root.
    if "chat_permission_mode" in values:
        mode = values["chat_permission_mode"].strip().lower()
        if mode not in ("full", "workspace", "readonly"):
            raise HTTPException(400, "unsupported permission mode")
        values["chat_permission_mode"] = mode
    return {"settings": store.set_settings(values)}


# ---------------------------------------------------------------------------
# WebSocket — multiplexed live stream
# ---------------------------------------------------------------------------
def _origin_ok(ws: WebSocket) -> bool:
    """Accept only same-origin upgrades.

    An absent Origin is accepted because non-browser clients (and the tests)
    omit it; a present Origin must match the Host the client addressed, which
    is the same check the REST security-headers middleware applies. Deferring
    to an empty ALLOWED_HOSTS list failed open, so the Host header is the
    fallback authority.
    """
    origin = ws.headers.get("origin", "")
    if not origin:
        return True
    try:
        from urllib.parse import urlparse
        from ..config import ALLOWED_HOSTS
        host = (urlparse(origin).hostname or "").lower()
        if not host:
            return False
        allowed = {h.lower() for h in ALLOWED_HOSTS}
        allowed.update({"localhost", "127.0.0.1", "::1"})
        if host not in allowed:
            return False
        # Same-origin: the Host the browser addressed must be the origin's host.
        ws_host = (ws.headers.get("host") or "").split(":")[0].lower()
        return bool(ws_host) and ws_host == host
    except Exception:  # noqa: BLE001
        return False


def _may_subscribe(stream: str, owner: str) -> bool:
    """Authorise one stream subscription.

    Terminals are PTYs and always require an unforgeable owner match: an
    unowned or foreign PTY is never adoptable. Chat sessions are single-operator
    rows with no per-row owner column, so any authenticated session may read one.
    """
    if not stream or not owner:
        return False
    if term_svc.exists(stream):
        return term_svc.owned_by(stream, owner)
    return store.owned_by(stream, owner)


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
                if stream and _may_subscribe(stream, sid_cookie):
                    await hub.subscribe(client, stream,
                                        after=int(data.get("after") or 0))
            elif t == "unsubscribe":
                stream = data.get("sid") or data.get("tid")
                if stream:
                    hub.unsubscribe(client, stream)
            elif t == "terminal_input":
                tid = data.get("tid", "")
                if term_svc.owned_by(tid, sid_cookie):
                    term_svc.write(tid, data.get("data", ""))
            elif t == "terminal_resize":
                tid = data.get("tid", "")
                if term_svc.owned_by(tid, sid_cookie):
                    term_svc.resize(tid, int(data.get("cols", 80)),
                                    int(data.get("rows", 24)))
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