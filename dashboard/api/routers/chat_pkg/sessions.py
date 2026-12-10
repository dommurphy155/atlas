"""Chat session routes."""
from __future__ import annotations

import asyncio
import threading

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ... import security
from ...config import SESSION_COOKIE
from ...deps import (
    rate_limit,
    require_csrf,
    require_reauth,
    require_session,
)
from ...services import harness_service
from ...services.chat import providers, store
from ...services.chat import runtime as agent_svc
from ...services.chat.events import hub

REVALIDATE_SECONDS = 30
RUNNABLE_AGENTS = ("claude", "codex", "hermes")


router = APIRouter(prefix="/api/chat", tags=["chat-sessions"])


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




class DeleteBody(BaseModel):
    password: str = ""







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
    from ...services.chat import cache as disc_cache

    def _scan(a: str, lim: int) -> tuple[list, str]:
        from ...services.chat import discovery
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
    from ... import db as _db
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
    # Cap OWNED session rows (created sessions), enforced atomically at
    # insert time in store.create_session(max_active=...) below. The old
    # busy-only pre-check raced (TOCTOU) and never bounded creation.
    try:
        cap = int(store.get_settings().get("chat_max_active", "8"))
    except Exception:
        cap = 8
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
    try:
        created = store.create_session(agent, body.title, body.model,
                                       cwd, owner=_owner_of(request),
                                       max_active=cap)
    except ValueError:
        raise HTTPException(429, "session limit reached") from None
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
            from ...services.chat import discovery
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
    owner = _owner_of(request)
    # Sync SQLite off the event loop: get/may_mutate can take the write
    # lock (up to the 10s sqlite timeout under contention), which would
    # stall every other tab/WS frame on this loop.
    sess = await asyncio.to_thread(store.get_session, sid)
    if sess and not await asyncio.to_thread(store.may_mutate, sid, owner):
        raise HTTPException(404, "unknown session")
    if not sess:
        # A discovered history row has no Atlas row yet. Adopt it: the ref is
        # already known, so the provider resumes the real conversation.
        discovered = None
        try:
            # File IO off the event loop: scanning transcript stores takes
            # seconds and must not stall every other request meanwhile.
            from ...services.chat import discovery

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
        try:
            _cap = int(store.get_settings().get("chat_max_active", "8"))
        except Exception:
            _cap = 8

        def _adopt() -> dict:
            # Same atomic owned-row cap as new_session — adoption must
            # not bypass chat_max_active.
            created = store.create_session(discovered["agent"],
                                           discovered.get("title", ""), "",
                                           discovered.get("cwd", ""),
                                           owner=owner, max_active=_cap)
            # Carry the discovered id over so the provider resumes it, not a new one.
            store.update_session(created["id"], agent_ref=sid)
            return store.get_session(created["id"]) or created

        try:
            sess = await asyncio.to_thread(_adopt)
        except ValueError:
            raise HTTPException(429, "session limit reached") from None
        # The adopted row now shadows the discovered entry; drop the cached
        # discovery rows for that agent so lists don't double-show it.
        try:
            from ...services.chat import cache as _disc_cache
            _disc_cache.invalidate(discovered["agent"])
        except Exception:  # noqa: BLE001
            pass
    # Claim the session atomically: a second send in the same tick must not
    # slip past the guard and interleave into the same stream. The turn runs
    # against the Atlas row id (sess["id"]) — for an adopted session that is
    # the NEW row, whose agent_ref resumes the discovered CLI conversation.
    # Sending to the discovered id ran a phantom session with no row.
    sess_row = sess
    if sess_row is None:
        raise HTTPException(404, "unknown session")
    target_id = sess_row["id"]
    if not await agent_svc.try_begin(target_id):
        raise HTTPException(409, "a turn is already running for this session")

    async def _run() -> None:
        try:
            await agent_svc.send(target_id, body.content)
        except Exception:  # noqa: BLE001 - a dead task must not strand "active"
            try:
                await asyncio.to_thread(store.update_session, target_id, status="failed")
            except Exception:  # noqa: BLE001
                import logging
                logging.getLogger(__name__).warning(
                    "failed to mark session %s failed after task death", target_id,
                    exc_info=True)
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
    return {"ok": True, "queued": True, "session_id": sess_row["id"],
            "adopted": sess_row["id"] != sid}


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
    owner = _owner_of(request)
    if not await asyncio.to_thread(store.may_mutate, sid, owner):
        raise HTTPException(404, "unknown session")
    await agent_svc.cancel(sid)
    deleted = await asyncio.to_thread(store.delete_session, sid, owner)
    if deleted:
        await agent_svc.forget(sid)
    hub.forget(sid)
    agent_svc.notify_sessions_changed(sid)
    return {"ok": True}


@router.post("/sessions/{sid}/cancel")
async def cancel_session(sid: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if not await asyncio.to_thread(store.may_mutate, sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    ok = await agent_svc.cancel(sid)
    return {"ok": ok}


