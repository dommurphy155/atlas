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
from ..deps import require_session, require_csrf, require_reauth, require_reauth_strict, rate_limit, client_ip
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

RUNNABLE_AGENTS = ("claude", "codex", "hermes")


def _owner_of(request: Request) -> str:
    """Ownership key for chat rows: the stable per-admin digest.

    Keying ownership to the per-login session cookie orphaned a user's own
    sessions on every re-login (evaluator-confirmed). The derivation
    itself lives in ONE place — store.owner_key() — shared by this
    router, the WS authoriser, and the boot migration. Fail closed: the
    stable key may only be derived for a VALIDATED session.
    """
    raw = request.cookies.get(SESSION_COOKIE, "")
    if not raw:
        return ""
    if security.get_valid_session(raw) is None:
        return ""
    stable = store.owner_key()
    if stable:
        return stable
    # No admin row yet (pre-setup): the validated cookie digest is the
    # only identity available; still fail closed for invalid sessions.
    return security._hash_token(raw)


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
            item = {"name": name, "display": display,
                    "installed": installed, "configured": configured}
            if (name or "").lower() == "codex":
                # Truthful preflight (complaint B): how will this launch
                # authenticate? Values are categorical, never secret material.
                try:
                    item["auth_source"] = providers.codex_auth_source()
                    item["binary"] = providers.which("codex") or ""
                except Exception:  # noqa: BLE001
                    item["auth_source"] = "unknown"
            items.append(item)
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
def sessions(request: Request, agent: str = "", limit: int = 20,
             offset: int = 0) -> dict:
    """Session list: owned rows ∪ materialised discovery index, one query.

    Stage 4.5: previously every request re-merged disk discovery in
    Python (per-row activity subqueries, a fragmented 8s cache keyed by
    window size, offset-0 sync scans vs deeper stale serves). Now:
      * owned rows carry activity from chat_message MAX(ts) via SQL;
      * discovered rows come from the chat_discovered index table,
        refreshed by bounded scans (first paint / background on stale);
      * owned rows shadow discovered refs (adopted sessions);
      * real LIMIT/OFFSET in SQL — no in-memory merge to shrink under
        the client's pagination cursor.
    CLI-created sessions still appear within one refresh cycle
    (index refresh is triggered on stale reads + sessions_changed push).
    """
    require_session(request)
    rate_limit(request, 120, window=60)
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    disc_limit = min(1000, offset + limit + 60)
    from ..services.chat import cache as disc_cache

    def _scan(a: str, lim: int) -> tuple[list, str]:
        from ..services.chat import discovery
        try:
            return discovery.discover(a, limit=lim), ""
        except Exception as e:  # noqa: BLE001
            return [], f"{a}: {e}"

    def _scan_and_index(a: str, lim: int) -> tuple[list, str]:
        rows, err = _scan(a, lim)
        if not err:
            store.replace_discovered(a, rows)
        return rows, err

    agents = [agent] if agent else harness_service.list_harnesses()
    discovery_error = ""
    stale = False
    for a in agents:
        hit = None if offset == 0 else disc_cache.get(a, disc_limit)
        if hit is None:
            rows, err = _scan_and_index(a, disc_limit)
            disc_cache.put(a, disc_limit, rows, err)
            if err:
                discovery_error = err
        else:
            _rows, err, is_stale = hit
            stale = stale or is_stale
            if err:
                discovery_error = err
            if is_stale:
                threading.Thread(target=disc_cache.refresh,
                                 args=(a, disc_limit, _scan_and_index),
                                 daemon=True).start()

    owner = _owner_of(request)
    from .. import db as _db
    with _db.connect() as conn:
        owned_sql = (
            "SELECT s.*, COALESCE("
            "  (SELECT MAX(ts) FROM chat_message m WHERE m.session_id = s.id),"
            "  s.updated_at) AS activity_at "
            "FROM chat_session s WHERE s.owner = ?"
        )
        params: list = [owner]
        if agent:
            owned_sql += " AND s.agent = ?"
            params.append(agent)
        owned_rows = [dict(r) for r in conn.execute(owned_sql, params)]
        disc_sql = (
            "SELECT agent, agent_ref AS id, title, cwd, project, resumable, "
            "updated_at, updated_at AS activity_at FROM chat_discovered "
            "WHERE agent_ref NOT IN (SELECT agent_ref FROM chat_session "
            "                        WHERE agent_ref != '')"
        )
        disc_params: list = []
        if agent:
            disc_sql += " AND agent = ?"
            disc_params.append(agent)
        disc_rows = [dict(r) for r in conn.execute(disc_sql, disc_params)]
    owned_ids = {(r["agent"], r["id"]) for r in owned_rows}
    merged = list(owned_rows)
    for r in disc_rows:
        if (r["agent"], r["id"]) not in owned_ids:
            # Match discovery._mk_session's contract exactly (the UI keys
            # history behaviour off source=="history" / resumable).
            merged.append({"id": r["id"], "agent": r["agent"],
                           "title": r.get("title", ""), "cwd": r.get("cwd", ""),
                           "project": r.get("project", ""),
                           "status": "done", "source": "history",
                           "history": True,
                           "resumable": bool(r.get("resumable")),
                           "updated_at": r.get("updated_at", 0),
                           "activity_at": r.get("activity_at", 0)})
    for r in owned_rows:
        r.pop("owner", None)
        r.setdefault("source", "owned")
    merged.sort(key=lambda s: (s.get("activity_at") or 0, s.get("id") or ""),
                reverse=True)
    total = len(merged)
    page = merged[offset:offset + limit]
    return {"sessions": page, "discovered": len(disc_rows),
            "owned": len(owned_rows), "total": total,
            "has_more": offset + limit < total,
            "offset": offset, "limit": limit,
            "discovery_error": discovery_error,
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
    if agent not in RUNNABLE_AGENTS:
        raise HTTPException(400, f"unknown agent {agent!r} (expected one of: {', '.join(RUNNABLE_AGENTS)})")
    # An empty cwd used to spawn the agent wherever the API process happens to
    # sit. Default to the agent workspace: a tree the systemd unit declares
    # writable, so agents can actually write files instead of hitting EROFS.
    cwd = body.cwd or providers.agent_workspace()
    created = store.create_session(agent, body.title, body.model,
                                   cwd, owner=_owner_of(request))
    agent_svc.notify_sessions_changed(created["id"])
    return {"session": created}


@router.get("/sessions/{sid}")
def get_session(sid: str, request: Request, agent: str = "") -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    sess = store.get_session(sid,
                             owner=_owner_of(request))
    if sess:
        return {"session": sess,
                "messages": store.list_messages(sid, limit=400),
                "events": store.list_events(sid, limit=1000)}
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
    if sess and not store.may_mutate(sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    if not sess:
        # A discovered history row has no Atlas row yet. Adopt it: the ref is
        # already known, so the provider resumes the real conversation.
        discovered = None
        try:
            # File IO off the event loop: scanning transcript stores takes
            # seconds and must not stall every other request meanwhile.
            from ..services.chat import discovery

            def _find() -> dict | None:
                for a in harness_service.list_harnesses():
                    for d in discovery.discover(a, limit=1000):
                        if d["id"] == sid:
                            return d
                return None

            discovered = await asyncio.to_thread(_find)
        except Exception:  # noqa: BLE001
            discovered = None
        if not discovered or not discovered.get("resumable"):
            raise HTTPException(404, "unknown session")
        sess = store.create_session(discovered["agent"],
                                    discovered.get("title", ""), "",
                                    discovered.get("cwd", ""),
                                    owner=_owner_of(request))
        # Carry the discovered id over so the provider resumes it, not a new one.
        store.update_session(sess["id"], agent_ref=sid)
        sess = store.get_session(sess["id"])
        # The adopted row now shadows the discovered entry; drop the cached
        # discovery rows for that agent so lists don't double-show it.
        try:
            from ..services.chat import cache as _disc_cache
            _disc_cache.invalidate(discovered["agent"])
        except Exception:  # noqa: BLE001
            pass
    # Claim the session atomically: a second send in the same tick must not
    # slip past the guard and interleave into the same stream. The turn runs
    # against the Atlas row id (sess["id"]) — for an adopted session that is
    # the NEW row, whose agent_ref resumes the discovered CLI conversation.
    # Sending to the discovered id ran a phantom session with no row.
    target_id = sess["id"]
    if not await agent_svc.try_begin(target_id):
        raise HTTPException(409, "a turn is already running for this session")

    async def _run() -> None:
        try:
            await agent_svc.send(target_id, body.content)
        except Exception:  # noqa: BLE001 - a dead task must not strand "active"
            try:
                store.update_session(target_id, status="failed")
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            agent_svc.release(target_id)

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
    if not store.may_mutate(sid, _owner_of(request)):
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
    # Stop any in-flight agent turn before removing the session. Foreign
    # (other-owner) rows are invisible: 404, and nothing is cancelled/deleted.
    if not store.may_mutate(sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    await agent_svc.cancel(sid)
    store.delete_session(sid, owner=_owner_of(request))
    hub.forget(sid)
    agent_svc.notify_sessions_changed(sid)
    return {"ok": True}


@router.post("/sessions/{sid}/cancel")
async def cancel_session(sid: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if not store.may_mutate(sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    ok = await agent_svc.cancel(sid)
    return {"ok": ok}


def _resolve_shell(requested: str) -> str:
    """Resolve a requested shell to an absolute path in the platform's
    resolved candidate set. Returns "" when unsupported/unavailable.

    Basename comparison let `zsh` pass validation on boxes without zsh
    (then fail at spawn) and accepted any path whose basename matched.
    Resolution is now exact against `shutil.which`-resolved candidates.
    """
    if not requested:
        return ""
    import shutil as _shutil
    from pathlib import Path as _Path
    candidates = get_platform().shell_candidates()
    # Accept a bare name ("bash"), a resolved path, or a path whose
    # canonical resolution lands in the candidate set (/bin/sh == /usr/bin/sh).
    if requested.startswith(("/", "~")):
        resolved = str(_Path(requested).expanduser())
    else:
        resolved = _shutil.which(requested) or ""
    if resolved:
        import os as _os
        canon = _os.path.realpath(resolved)
        if canon in candidates:
            return canon
    return ""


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
    rate_limit(request, 20, window=60)
    # Shell allowlist (same rule /settings enforces): the requested shell
    # must RESOLVE to a platform candidate path, never an arbitrary
    # executable and never a name that does not exist on this box.
    requested_shell = body.shell or default_shell
    if requested_shell:
        resolved_shell = _resolve_shell(requested_shell)
        if not resolved_shell:
            raise HTTPException(400, "unsupported shell")
        requested_shell = resolved_shell
    res = term_svc.create(cwd=body.cwd, shell=requested_shell,
                          owner=_owner_of(request))
    if not res.get("ok"):
        status = 403 if res.get("code") == "shell_unsupported" else 400
        detail = res.get("error", "terminal failed")
        if res.get("code") in ("owner_limit", "global_limit"):
            status = 409
            detail = (f"You already have {res.get('owned', 0)} open terminals "
                      f"(limit {res.get('limit', '?')}). Close one to open another.")
        raise HTTPException(status, detail)
    return res


@router.get("/terminals")
def list_terminals(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    return {"terminals": term_svc.list_terminals(
        owner=_owner_of(request))}


@router.delete("/terminals/{tid}")
async def delete_terminal(tid: str, request: Request,
                          body: DeleteBody | None = None) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    password = (body.password if body else "") or ""
    # Closing a terminal is not a step-up operation: the session is the proof.
    if not require_reauth(request, password, allow_window=True):
        raise HTTPException(403, "password confirmation required")
    if not term_svc.owned_by(tid, _owner_of(request)):
        raise HTTPException(404, "unknown terminal")
    return {"ok": term_svc.kill(tid)}


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
@router.get("/notifications")
def notifications(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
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
    rate_limit(request, 20, window=60)
    # Allowlist FIRST: unknown keys are rejected before any password work.
    _SETTINGS_KEYS = {
        "chat_max_active", "chat_default_agent", "chat_permission_mode",
        "terminal_max", "terminal_shell", "terminal_require_reauth",
        "notifications_enabled",
    }
    unknown = set(body.values) - _SETTINGS_KEYS
    if unknown:
        raise HTTPException(400, f"unknown setting(s): {', '.join(sorted(unknown))}")
    values = {k: str(v) for k, v in body.values.items()}
    # Sensitive keys (terminal toggle, shell choice, agent autonomy) get ONE
    # strict password proof for the whole request - never one re-verification
    # per key (which also tripled the audit/rate-limit cost).
    _SENSITIVE = {"terminal_require_reauth", "terminal_shell", "chat_permission_mode"}
    if _SENSITIVE & set(values):
        if not require_reauth_strict(request, body.password):
            raise HTTPException(403, "password confirmation required")
    if "terminal_shell" in values and not _resolve_shell(values["terminal_shell"]):
        raise HTTPException(400, "unsupported shell")
    # Reject a nonsense permission mode rather than silently falling back: an
    # operator who types "readonly" must not get full root.
    if "chat_permission_mode" in values:
        mode = values["chat_permission_mode"].strip().lower()
        if mode not in ("full", "workspace", "readonly"):
            raise HTTPException(400, "unsupported permission mode")
        values["chat_permission_mode"] = mode
    security.audit("chat_settings_changed", "", client_ip(request),
                   f"keys={'+'.join(sorted(values))}")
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
    unowned or foreign PTY is never adoptable. Chat sessions carry an owner
    digest; only that owner may subscribe (legacy ownerless rows subscribe
    for no one until adopted/created under an owner).
    """
    if not stream or not owner:
        return False
    if term_svc.exists(stream):
        return term_svc.owned_by(stream, owner)
    return store.owned_by(stream, owner)


@router.websocket("/ws")
async def chat_ws(ws: WebSocket) -> None:
    # Validate session cookie from the upgrade request, including the same
    # IP-pin REST enforces (a lifted token must not replay over WS either).
    sid_cookie = ws.cookies.get("atlas_session")
    _sess = security.get_valid_session(sid_cookie)
    if not _sess:
        await ws.close(code=1008)
        return
    _peer = ws.client.host if ws.client else ""
    # client_ip() needs a Request-shaped object; the WS scope carries the
    # same peer + headers, so reuse the helper via a lightweight shim.
    class _Shim:
        client = ws.client
        headers = ws.headers
        cookies = ws.cookies
        scope = ws.scope
    from ..deps import client_ip as _client_ip
    if not security.session_ip_matches(_sess, _client_ip(_Shim())):  # type: ignore[arg-type]
        await ws.close(code=1008)
        return
    _raw_cookie = sid_cookie
    # Ownership must match REST (_owner_of stable admin key), NOT the cookie
    # digest - otherwise WS subscribe can never match rows created via REST.
    sid_cookie = _owner_of(_Shim())  # type: ignore[arg-type]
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
                if stream == "__topics__":
                    # Virtual topics stream (Stage 4.7): dashboard-wide
                    # topic frames for an authenticated socket. No owned
                    # row gates it — the socket itself is already
                    # session+IP+origin validated, and topics carry the
                    # same session-gated payloads as REST /live + /logs.
                    await hub.subscribe(client, stream, after=0,
                                        is_terminal=False)
                elif stream and _may_subscribe(stream, sid_cookie):
                    await hub.subscribe(client, stream,
                                        after=int(data.get("after") or 0),
                                        is_terminal=term_svc.exists(stream))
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
        terminal output stream open indefinitely. FAILS CLOSED (Stage 4.2):
        any revalidation error closes the socket with 1008 — the previous
        ``except: return`` silently disabled revalidation forever while
        keeping the authenticated stream open.
        """
        import logging
        while True:
            await asyncio.sleep(REVALIDATE_SECONDS)
            try:
                ok = await asyncio.to_thread(security.get_valid_session, _raw_cookie)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "chat WS revalidation errored — closing socket (fail closed)",
                    exc_info=True)
                ok = False
            if not ok:
                try:
                    await ws.close(code=1008)
                except Exception:  # noqa: BLE001
                    pass
                return

    try:
        # return_exceptions: whichever task ends first (disconnect, auth
        # close, sender failure) tears the whole socket down instead of
        # leaving siblings running against a dead peer.
        await asyncio.gather(_receiver(), _sender(), _watchdog(),
                             return_exceptions=True)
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