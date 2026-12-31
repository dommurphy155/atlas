"""Chat session routes."""
from __future__ import annotations

import asyncio
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ... import security
from ...config import SESSION_COOKIE
from ...http_cache import cached_json
from ...deps import (
    rate_limit,
    rate_limit_memory,
    require_csrf,
    require_session,
)
from ...services import config_service, harness_service, model_service, proxy_client
from ...services.chat import attachments as attach_svc
from ...services.chat import folders, providers, rewind, store
from ...services.chat import runtime as agent_svc
from ...services.chat.agents import RUNNABLE_AGENTS, valid_atlas_model
from ...services.chat.events import hub

REVALIDATE_SECONDS = 30


router = APIRouter(prefix="/api/chat", tags=["chat-sessions"])

# Consecutive empty discovery scans per agent (see _scan_and_index).
_empty_scans: dict[str, int] = {}
_empty_scan_lock = threading.Lock()
# Empty-session pruning takes the DB write lock; doing it on every
# list read serialised agent switches behind streaming writers.
# The list already filters empties out, so pruning is housekeeping:
# at most once a minute per process.
_prune_lock = threading.Lock()
_last_prune_at = 0.0


def _prune_empty_throttled() -> None:
    global _last_prune_at
    now = time.monotonic()
    with _prune_lock:
        if now - _last_prune_at < 60.0:
            return
        _last_prune_at = now
    try:
        store.prune_empty_sessions()
    except Exception:  # noqa: BLE001 - cleanup must not break listing
        pass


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
    agent: str = Field(max_length=32)
    model: str = Field(default="", max_length=200)
    cwd: str = Field(default="", max_length=4096)
    title: str = Field(default="", max_length=300)
    # Draft chats carry their chosen mode locally until first send;
    # materialising sends it here so it lands on the real row.
    permission_mode: str = Field(default="", max_length=32)
    effort: str = Field(default="", max_length=16)


class Message(BaseModel):
    content: str = Field(max_length=100000)
    # Optional: mode chosen before the session had a row (draft /
    # discovered history). Applied to the row before the turn runs.
    permission_mode: str = Field(default="", max_length=32)
    # Folder picked before the session had a row (draft/history).
    cwd: str = Field(default="", max_length=4096)
    # Composer attachments uploaded via POST /chat/attachments.
    # Ids only — the server resolves + owner-checks them.
    attachment_ids: list[str] = Field(default_factory=list, max_length=8)
    effort: str = Field(default="", max_length=16)
    # Native lane picked while draft/history ("" = leave as-is).
    # For Atlas sessions this is the brain pin ("" = auto, or
    # "provider/model-id"); see _valid_atlas_model.
    model: str = Field(default="", max_length=200)
    # Atlas brain lane for this turn: "" (planner) | voice | planner.
    lane: str = Field(default="", max_length=16)


class Rename(BaseModel):
    # PATCH is title and/or permission_mode; both optional, at least
    # one applied. Title stays for the rename callers.
    title: str | None = Field(default=None, max_length=300)
    permission_mode: str | None = Field(default=None, max_length=32)
    cwd: str | None = Field(default=None, max_length=4096)
    effort: str | None = Field(default=None, max_length=16)
    # Per-session model lane: "" = Atlas routing, or
    # "native:<provider>/<id>" for the agent's own free models.
    model: str | None = Field(default=None, max_length=200)


class ApprovalDecision(BaseModel):
    decision: str = Field(max_length=16)  # allow | always | deny


def _valid_mode(raw: str) -> str:
    """Normalise a client-supplied mode or 400. Legacy values map."""
    mode = (raw or "").strip().lower()
    mode = store._LEGACY_PERMISSION_MODES.get(mode, mode)
    if mode not in store.PERMISSION_MODES:
        raise HTTPException(400, "unsupported permission mode")
    return mode


def _valid_atlas_model(raw: str) -> str:
    """Atlas model lane: "" = smart/auto, or "provider/model-id" pinned.

    The provider must be a registered one (keypool providers + local);
    the model id itself is not catalogue-checked here — a pin to a
    model the catalogue has not seen yet is honoured by the brain
    router as an unknown-pricing candidate (paid boundary asks)."""
    model = (raw or "").strip()
    if not valid_atlas_model(model):
        raise HTTPException(
            400, "Atlas model must be '' (auto) or 'provider/model-id'")
    if model:
        provider = model.split("/", 1)[0].lower()
        try:
            from ...services import key_service
            known = set(key_service.allowed_providers()) | {"local"}
        except Exception:  # noqa: BLE001
            known = set()
        if known and provider not in known:
            raise HTTPException(400, f"unknown Atlas brain provider {provider!r}")
    return model


def _valid_cwd(raw: str) -> str:
    """Canonical picked folder or 400 (exists, is a dir, symlinks resolved)."""
    try:
        return folders.validate_folder(raw)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None




class DeleteBody(BaseModel):
    password: str = ""







# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------
@router.get("/sessions")
def sessions(request: Request, agent: str = "", limit: int = 20,
             offset: int = 0):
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

    Empty sessions never appear: an owned row with no messages and no
    agent_ref is not a real chat yet (the dashboard keeps unsent chats
    as local drafts and only creates the row on first send; rows left
    by older clients are filtered here and pruned once stale).
    Adopted history rows carry an agent_ref and stay listed.
    """
    require_session(request)
    rate_limit_memory(request, 600, window=60)  # 4 split panes + prefetch/switch bursts
    _prune_empty_throttled()
    if agent and agent not in RUNNABLE_AGENTS:
        raise HTTPException(400, f"unknown agent {agent!r}")
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    # Only scan as deep as the requested page (+ small slack for
    # adopted rows shadowing discovered ones). This was +60, and the
    # scan limit doubled as the cache key, so load-more rescanned
    # synchronously at every step (lane B profile: 400-960ms).
    disc_limit = min(1000, offset + limit + 10)
    from ...services.chat import cache as disc_cache

    def _scan(a: str, lim: int) -> tuple[list, str]:
        from ...services.chat import discovery
        try:
            return discovery.discover(a, limit=lim), ""
        except Exception as e:  # noqa: BLE001
            return [], f"{a}: {e}"

    def _scan_and_index(a: str, lim: int) -> tuple[list, str]:
        rows, err = _scan(a, lim)
        if err:
            return rows, err
        if not rows and store.list_discovered(a):
            # One empty scan against a non-empty index is far more
            # likely a transient store failure (locked sqlite, a
            # directory mid-rotation, wrong HOME for one restart) than
            # the user deleting every past session at once — and
            # wiping the index is exactly the "past sessions sometimes
            # not detected" bug. Require a second consecutive empty
            # scan before believing it; a genuine clear-out lands one
            # refresh cycle later.
            with _empty_scan_lock:
                seen = _empty_scans.get(a, 0) + 1
                _empty_scans[a] = seen
            if seen < 2:
                return rows, f"{a}: empty scan ignored (index kept)"
        else:
            with _empty_scan_lock:
                _empty_scans.pop(a, None)
        before = {r["agent_ref"] for r in store.list_discovered(a)}
        store.replace_discovered(a, rows, limit=lim)
        after = {r["agent_ref"] for r in store.list_discovered(a)}
        if after != before:
            # A background refresh landed new/removed past sessions:
            # push so an open list updates without waiting for the
            # 60s poll. Id-set only: title/activity touches would
            # otherwise push a duplicate list fetch after most
            # switches for no visible change.
            try:
                agent_svc.notify_sessions_changed()
            except Exception:  # noqa: BLE001
                pass
        return rows, err

    # Atlas sessions are owned rows only — never on-disk discovery.
    agents = ([agent] if agent and agent != "atlas" else
              [] if agent == "atlas" else
              [a for a in harness_service.list_harnesses()
               if a in RUNNABLE_AGENTS])
    discovery_error = ""
    stale = False
    for a in agents:
        hit = disc_cache.get(a, disc_limit)
        if hit is not None and not hit[2]:
            if hit[1]:
                discovery_error = hit[1]
            continue
        # Stale, shallower than this page, or never scanned in this
        # process. If the materialised index already has rows (the
        # normal case after any previous run) serve it NOW and
        # refresh behind — an agent switch must never wait on a
        # transcript scan. A synchronous scan is only for the true
        # first paint: no index and no prior scan to serve.
        indexed = store.count_discovered(a)
        if hit is not None or indexed or disc_cache.peek(a) is not None:
            stale = True
            if hit is not None and hit[1]:
                discovery_error = hit[1]
            # Delayed: the scan must not compete for CPU/GIL with
            # the switch response it is refreshing behind.
            timer = threading.Timer(0.3, disc_cache.refresh,
                                    args=(a, disc_limit, _scan_and_index))
            timer.daemon = True
            timer.start()
        else:
            _rows, err = disc_cache.scan_once(a, disc_limit,
                                              _scan_and_index)
            if err:
                discovery_error = err

    owner = _owner_of(request)
    from ... import db as _db
    _owner_pred = ("(s.owner = ? OR s.owner = '')"
                   if store._is_owner("", owner) else "s.owner = ?")
    with _db.connect() as conn:
        owned_sql = (
            "SELECT s.*, COALESCE("
            "  (SELECT MAX(ts) FROM chat_message m WHERE m.session_id = s.id),"
            "  s.updated_at) AS activity_at "
            f"FROM chat_session s WHERE {_owner_pred} "
            # Not a real chat until the first message: hide message-less
            # owned rows (adopted history rows have an agent_ref).
            "AND (s.agent_ref != '' OR EXISTS ("
            "  SELECT 1 FROM chat_message m WHERE m.session_id = s.id))"
        )
        params: list = [owner]
        if agent:
            owned_sql += " AND s.agent = ?"
            params.append(agent)
        # Bounded page: the merged page needs at most offset+limit
        # rows from each side; totals come from COUNTs, not from
        # fetching 1000 rows to slice 15 in Python.
        page_bound = offset + limit
        owned_total = conn.execute(
            f"SELECT COUNT(*) AS n FROM chat_session s WHERE {_owner_pred} "
            "AND (s.agent_ref != '' OR EXISTS ("
            "  SELECT 1 FROM chat_message m WHERE m.session_id = s.id))"
            + (" AND s.agent = ?" if agent else ""),
            params).fetchone()["n"]
        owned_sql += " ORDER BY activity_at DESC LIMIT ?"
        owned_rows = [dict(r) for r in
                      conn.execute(owned_sql, [*params, page_bound])]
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
        disc_total = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_discovered "
            "WHERE agent_ref NOT IN (SELECT agent_ref FROM chat_session "
            "                        WHERE agent_ref != '')"
            + (" AND agent = ?" if agent else ""),
            disc_params).fetchone()["n"]
        disc_sql += " ORDER BY updated_at DESC LIMIT ?"
        disc_rows = [dict(r) for r in
                     conn.execute(disc_sql, [*disc_params, page_bound])]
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
    _default_mode = store.default_permission_mode()
    for r in owned_rows:
        r.pop("owner", None)
        r.setdefault("source", "owned")
        r["permission_mode"] = store.session_permission_mode(
            r, default=_default_mode)
    merged.sort(key=lambda s: (s.get("activity_at") or 0, s.get("id") or ""),
                reverse=True)
    total = owned_total + disc_total
    page = merged[offset:offset + limit]
    return cached_json(request, {"sessions": page,
            "discovered": disc_total,
            "owned": owned_total, "total": total,
            # A full page while a deeper refresh is still landing may
            # have more behind it than the index knows yet.
            "has_more": offset + limit < total
                        or (stale and len(page) == limit),
            "offset": offset, "limit": limit,
            "discovery_error": discovery_error,
            "stale": stale, "busy": agent_svc.busy_ids()},
            max_age=2, swr=30)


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
    # chat_max_active = concurrent ACTIVE turns (busy), not history size.
    if len(agent_svc.busy_ids()) >= max(1, cap):
        raise HTTPException(429, "session limit reached")
    agent = body.agent or default_agent
    if not agent:
        raise HTTPException(400, "no agent selected")
    if agent not in RUNNABLE_AGENTS:
        raise HTTPException(400, f"unknown agent {agent!r} (expected one of: {', '.join(RUNNABLE_AGENTS)})")
    if agent == "atlas":
        body.model = _valid_atlas_model(body.model)
    elif body.model and not providers._safe_arg(body.model):
        raise HTTPException(400, "invalid model")
    # Working folder: the picked one (validated), else the last folder
    # worked in, else home. Empty/root used to spawn agents at /.
    owner = _owner_of(request)
    cwd = _valid_cwd(body.cwd) if body.cwd.strip() else folders.default_folder(owner)
    mode = _valid_mode(body.permission_mode) if body.permission_mode else ""
    try:
        created = store.create_session(agent, body.title, body.model,
                                       cwd, owner=owner,
                                       max_active=cap, permission_mode=mode,
                                       effort=store.normalize_effort(body.effort))
    except ValueError:
        raise HTTPException(429, "session limit reached") from None
    try:
        # Creating a session is also a cleanup point for abandoned
        # empties (age-gated in the store, so this new row is safe).
        store.prune_empty_sessions()
    except Exception:  # noqa: BLE001 - cleanup must not break creation
        pass
    folders.record_recent(owner, cwd)
    agent_svc.notify_sessions_changed(created["id"])
    return {"session": created}


@router.get("/sessions/{sid}")
def get_session(sid: str, request: Request, agent: str = ""):
    require_session(request)
    rate_limit_memory(request, 600, window=60)  # per-IP, shared by up to 4 panes
    if agent and agent not in RUNNABLE_AGENTS:
        raise HTTPException(400, f"unknown agent {agent!r}")
    if len(sid) > 256:
        raise HTTPException(404, "unknown session")
    sess = store.get_session(sid,
                             owner=_owner_of(request))
    if sess:
        sess["permission_mode"] = store.session_permission_mode(sess)
        # Transcript revalidation: must-revalidate (never serve a
        # stale transcript from an HTTP cache), ETag still turns an
        # unchanged reopen/prefetch into a bodyless 304.
        return cached_json(request, {"session": sess,
                "messages": store.list_messages(sid, limit=400),
                "events": store.list_events(sid, limit=1000),
                "queued": agent_svc.queued_count(sid)}, max_age=0)
    # Not one of ours — try to read it as a discovered harness transcript.
    if agent:
        try:
            from ...services.chat import discovery
            hist = discovery.read_history(agent, sid)[:2000]
            return cached_json(request, {
                "session": {"id": sid, "agent": agent, "title": "",
                            "model": "", "status": "done", "history": True,
                            "resumable": True},
                "messages": hist,
                "events": [],
            }, max_age=0)
        except Exception:  # noqa: BLE001
            pass
    raise HTTPException(404, "unknown session")


@router.post("/sessions/{sid}/message")
async def send_message(sid: str, body: Message, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    if not body.content.strip() and not body.attachment_ids:
        raise HTTPException(400, "empty message")
    if len(body.content.encode("utf-8", "replace")) > providers.MAX_PROMPT_BYTES:
        raise HTTPException(413, "message too long")
    if len(sid) > 256:
        raise HTTPException(404, "unknown session")
    owner = _owner_of(request)
    # Sync SQLite off the event loop: get/may_mutate can take the write
    # lock (up to the 10s sqlite timeout under contention), which would
    # stall every other tab/WS frame on this loop.
    sess = await asyncio.to_thread(store.get_session, sid)
    if sess and not await asyncio.to_thread(store.may_mutate, sid, owner):
        raise HTTPException(404, "unknown session")
    if not sess:
        # Already-adopted discovered session: its row id differs from the
        # discovered id, which lives in agent_ref. Resolve it directly
        # instead of rescanning transcripts (and racing a second adopt).
        adopted = await asyncio.to_thread(store.get_by_agent_ref, sid)
        if adopted and await asyncio.to_thread(
                store.may_mutate, adopted["id"], owner):
            sess = adopted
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

        if len(agent_svc.busy_ids()) >= max(1, _cap):
            raise HTTPException(429, "session limit reached")

        def _adopt() -> dict:
            # Atomic claim by agent_ref (unique index + write lock):
            # concurrent sends to one discovered id share ONE row.
            return store.adopt_session(
                discovered["agent"], discovered.get("title", ""),
                folders.resolve_cwd(owner, body.cwd or discovered.get("cwd", "")),
                owner=owner, agent_ref=sid,
                max_active=_cap,
                permission_mode=(_valid_mode(body.permission_mode)
                                 if body.permission_mode else ""))

        try:
            sess = await asyncio.to_thread(_adopt)
        except ValueError:
            raise HTTPException(429, "session limit reached") from None
        except PermissionError:
            raise HTTPException(404, "unknown session") from None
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
    # Fail fast when this agent routes through Atlas and the proxy is
    # stopped: previously the turn spawned, sat at "Thinking…" and
    # only failed whenever the harness gave up on ECONNREFUSED
    # (swarm3). The message is NOT stored, so resending after Start
    # cannot duplicate it. Agents with their own auth are untouched,
    # and a broken probe never blocks a send.
    if body.model.strip() or sess_row.get("agent") == "atlas":
        if sess_row.get("agent") == "atlas":
            # Brain pin for this session ("" in the body leaves the
            # stored pin alone; explicit auto is PATCH model="").
            if body.model.strip():
                pin = _valid_atlas_model(body.model)
                if sess_row.get("model", "") != pin:
                    await asyncio.to_thread(
                        store.update_session, target_id, model=pin)
                    sess_row = {**sess_row, "model": pin}
        else:
            from ...services.chat import native_models
            lane = body.model.strip()
            if providers._safe_arg(lane) and native_models.is_native_for(
                    sess_row.get("agent", ""), lane) \
                    and sess_row.get("model", "") != lane:
                await asyncio.to_thread(store.update_session, target_id, model=lane)
                sess_row = {**sess_row, "model": lane}
    def _proxy_down_for_agent() -> bool:
        # Native lane bypasses the Atlas proxy entirely.
        if (sess_row.get("model") or "").startswith("native:"):
            return False
        if sess_row.get("agent") == "atlas":
            # The operator loop talks to brains through the proxy
            # (per-request _atlas_route); the fake brain needs none.
            import os as _os
            if _os.environ.get("ATLAS_FAKE_BRAIN", "").strip() in ("1", "true"):
                return False
            try:
                return not proxy_client.reachable(timeout=1.0)
            except Exception:  # noqa: BLE001
                return False
        try:
            adapter = harness_service._adapter(sess_row.get("agent", ""))
            if not adapter.config_state().get("points_at_proxy"):
                return False
        except Exception:  # noqa: BLE001
            return False
        try:
            return not proxy_client.reachable(timeout=1.0)
        except Exception:  # noqa: BLE001
            return False

    if await asyncio.to_thread(_proxy_down_for_agent):
        raise HTTPException(
            503,
            "The Atlas proxy is stopped, so this agent cannot reply. "
            "Start the proxy (banner in Chat, or Overview), then "
            "resend — your message was not sent.")
    if body.cwd.strip():
        # Folder picked while draft/history (or changed in another
        # tab): persist before the turn; runtime respawns Claude if
        # the live process sits elsewhere. Applies this turn.
        picked = _valid_cwd(body.cwd)
        if sess_row.get("cwd") != picked:
            await asyncio.to_thread(store.update_session, target_id, cwd=picked)
            sess_row = {**sess_row, "cwd": picked}
        await asyncio.to_thread(folders.record_recent, owner, picked)
    if body.effort:
        eff = store.normalize_effort(body.effort)
        if sess_row.get("effort") != eff:
            await asyncio.to_thread(store.update_session, target_id, effort=eff)
            sess_row = {**sess_row, "effort": eff}
    if body.permission_mode:
        # Mode picked while this was a draft/history row (or changed
        # in another tab): persist before the turn so argv is built
        # from it. Owner already verified above.
        mode = _valid_mode(body.permission_mode)
        if store.session_permission_mode(sess_row) != mode:
            await asyncio.to_thread(store.update_session, target_id,
                                    permission_mode=mode)
            sess_row = {**sess_row, "permission_mode": mode}
    # Resolve attachments before claiming the turn: unknown/foreign
    # ids are a 400, not a half-started turn.
    try:
        resolved = await asyncio.to_thread(
            attach_svc.resolve_for_send, body.attachment_ids, owner)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    if resolved and sess_row.get("agent") != "atlas":
        # Capability gate: never send image/video/voice to a model
        # that cannot take it — say so plainly instead of upstream 404.
        def _gate() -> str | None:
            cfg = config_service.resolved()
            return model_service.capability_block(
                cfg["provider"], cfg["default_model"],
                [str(r.get("kind", "")) for r in resolved])
        block = await asyncio.to_thread(_gate)
        if block:
            raise HTTPException(400, block)
    if body.lane and body.lane not in ("voice", "planner"):
        raise HTTPException(400, "lane must be voice or planner")
    if not await agent_svc.try_begin(target_id):
        # Send-while-busy: queue FIFO behind the running turn instead
        # of refusing. The bubble is persisted now (visible queued
        # state, survives reload) and the turn runs next, in order.
        position = await agent_svc.enqueue_turn(
            target_id, body.content, resolved, lane=body.lane or "planner")
        if not position:
            raise HTTPException(429, "too many queued messages for this session")
        return {"ok": True, "queued": True, "state": "queued",
                "position": position, "session_id": sess_row["id"],
                "adopted": sess_row["id"] != sid}

    async def _run() -> None:
        try:
            await agent_svc.send(target_id, body.content, resolved,
                                 lane=body.lane or "planner")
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
            # Follow-ups sent while this turn ran go next, FIFO.
            await agent_svc.drain_queue(target_id)

    # The turn runs in the background; output arrives over the WebSocket. The
    # task is tracked so a crash cannot leave the row stuck at "active".
    task = asyncio.create_task(_run())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    # When a history row was adopted, hand back the owned id so the client can
    # switch to it instead of posting to an id that only exists on disk.
    return {"ok": True, "queued": False, "state": "started",
            "session_id": sess_row["id"],
            "adopted": sess_row["id"] != sid}


_TASKS: set = set()


@router.patch("/sessions/{sid}")
async def rename_session(sid: str, body: Rename, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if not store.may_mutate(sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    fields: dict = {}
    if body.title is not None:
        fields["title"] = body.title
    if body.permission_mode is not None:
        fields["permission_mode"] = _valid_mode(body.permission_mode)
    if body.cwd is not None:
        fields["cwd"] = _valid_cwd(body.cwd)
    if body.effort is not None:
        fields["effort"] = store.normalize_effort(body.effort)
    if body.model is not None:
        row = store.get_session(sid) or {}
        if row.get("agent") == "atlas":
            fields["model"] = _valid_atlas_model(body.model)
        else:
            from ...services.chat import native_models
            lane = body.model.strip()
            if lane:
                if not providers._safe_arg(lane) or not native_models.is_native_for(
                        row.get("agent", ""), lane):
                    raise HTTPException(
                        400, "model lane does not belong to this agent")
            fields["model"] = lane
    if not fields:
        raise HTTPException(400, "nothing to update")
    store.update_session(sid, **fields)
    if fields.get("cwd"):
        # Applies next turn: runtime respawns a persistent Claude
        # process whose cwd no longer matches (with --resume).
        folders.record_recent(_owner_of(request), fields["cwd"])
    if fields.get("permission_mode") == "full":
        # Switching to Full access mid-turn releases any approval card
        # already up: the user just said stop asking.
        for approval_id in agent_svc.pending_approvals(sid):
            await agent_svc.resolve_approval(sid, approval_id, "allow")
    return {"ok": True, **fields}


@router.post("/sessions/{sid}/approvals/{approval_id}")
async def approval_decision(sid: str, approval_id: str,
                            body: ApprovalDecision,
                            request: Request) -> dict:
    """Answer a pending approval card (Allow once / Don't ask again /
    Deny). Owner-checked exactly like every other session mutation;
    the client sends only the decision enum — suggestions/input stay
    server-side in the runtime registry."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    if body.decision not in ("allow", "always", "deny"):
        raise HTTPException(400, "unsupported decision")
    if len(sid) > 256 or len(approval_id) > 128:
        raise HTTPException(404, "unknown approval")
    if not await asyncio.to_thread(store.may_mutate, sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    ok = await agent_svc.resolve_approval(sid, approval_id, body.decision)
    if not ok:
        raise HTTPException(404, "approval no longer pending")
    return {"ok": True}


@router.delete("/sessions/{sid}")
async def delete_session(sid: str, request: Request,
                         body: DeleteBody | None = None) -> dict:
    require_session(request)
    require_csrf(request)
    password = (body.password if body else "") or ""
    # A signed-in administrator is not re-prompted: the session is the proof.
    # The password is still accepted for callers that have it.
    # Stop any in-flight agent turn before removing the session. Foreign
    # (other-owner) rows are invisible: 404, and nothing is cancelled/deleted.
    owner = _owner_of(request)
    if not await asyncio.to_thread(store.may_mutate, sid, owner):
        raise HTTPException(404, "unknown session")
    # Bar new turns, cancel the in-flight tree, and WAIT for the turn to
    # unwind before deleting: deleting under a running turn let its
    # finally-block resurrect orphan messages/events/status.
    agent_svc.mark_deleting(sid)
    try:
        await agent_svc.cancel_and_wait(sid)
        deleted = await asyncio.to_thread(store.delete_session, sid, owner)
        if deleted:
            await agent_svc.forget(sid)
    finally:
        agent_svc.clear_deleting(sid)
    hub.forget(sid)
    agent_svc.notify_sessions_changed(sid)
    return {"ok": True}


class EditMessage(BaseModel):
    content: str = Field(max_length=100000)


async def _rewind_and_resend(sid: str, owner: str, target_id: str,
                             new_text: str) -> dict:
    """Edit/retry core: stop the current run, truncate the stored
    conversation back to the target user message, rewind the harness
    as honestly as it allows, and resend fresh.

    Harness rewind (see services/chat/rewind.py): Codex gets a true
    thread/fork at the last surviving turn when turn mapping is
    exact; Claude/Hermes fork only whole history, so they (and Codex
    on mapping failure) start a fresh harness session seeded with
    the surviving turns. Editing the first message needs no seed.
    """
    sess = await asyncio.to_thread(store.get_session, sid)
    if sess is None:
        raise HTTPException(404, "unknown session")
    # Barrier first: no ordinary send may interleave between the
    # cancel, the truncation and the resend claim.
    agent_svc.mark_deleting(sid)
    claimed = False
    try:
        if not await agent_svc.cancel_and_wait(sid):
            raise HTTPException(409, "current turn would not stop")
        messages = await asyncio.to_thread(store.list_messages, sid)
        idx = next((i for i, m in enumerate(messages)
                    if m["id"] == target_id), None)
        if idx is None or messages[idx].get("role") != "user":
            raise HTTPException(404, "unknown message")
        prior, target = messages[:idx], messages[idx]
        agent = sess.get("agent", "")
        prior_user_texts = [rewind.strip_markers(m["content"])
                            for m in prior if m.get("role") == "user"]
        # Attachments on the edited message ride the resend again;
        # their markers stay on the bubble either way.
        resolved: list[dict] = []
        att_note = ""
        att_ids = rewind.marker_ids(target["content"])
        if att_ids:
            try:
                resolved = await asyncio.to_thread(
                    attach_svc.resolve_for_send, att_ids, owner)
            except ValueError:
                att_note = " Original attachments could not be re-sent."
        markers = rewind.marker_lines(target["content"])
        display = new_text
        if markers:
            display = (f"{new_text}\n\n" + "\n".join(markers)
                       if new_text else "\n".join(markers))

        mechanism = "fresh"
        detail = "Fresh harness session (no surviving history to carry)."
        new_ref = ""
        harness_prompt: str | None = None
        if prior and agent == "codex" and sess.get("agent_ref"):
            await agent_svc.reset_process(sid)
            forked = await agent_svc.codex_fork_before(
                sid, prior_user_texts,
                rewind.strip_markers(target["content"]))
            if forked:
                mechanism = "codex-thread-fork"
                detail = ("Codex thread forked at the last surviving "
                          "turn; removed turns are not in its context.")
                new_ref = forked
        if mechanism == "fresh" and prior:
            mechanism = "fresh-seeded"
            detail = (f"{agent} cannot truncate a resumed session, so "
                      "a fresh session was seeded with the surviving "
                      "history as context.")
            harness_prompt = rewind.seed_prompt(prior, new_text)
        if len((harness_prompt or new_text).encode(
                "utf-8", "replace")) > providers.MAX_PROMPT_BYTES:
            raise HTTPException(413, "message too long")

        await agent_svc.reset_process(sid)
        truncated = await asyncio.to_thread(
            store.truncate_from, sid, target_id)
        if truncated is None:
            raise HTTPException(404, "unknown message")
        await asyncio.to_thread(store.update_message, sid, target_id,
                                display)
        await asyncio.to_thread(store.update_session, sid,
                                agent_ref=new_ref, status="idle",
                                turn_id="")
        await asyncio.to_thread(
            store.add_event, sid, "status", name="rewind",
            text=f"{mechanism}: {detail}{att_note}")
        hub.publish_stream_event(sid, {"t": "truncated", "sid": sid,
                                       "mechanism": mechanism})
        agent_svc.notify_sessions_changed(sid)
        if not await agent_svc.claim_for_rewind(sid):
            raise HTTPException(409, "a turn is already running")
        claimed = True
    finally:
        agent_svc.clear_deleting(sid)
    assert claimed

    async def _run() -> None:
        try:
            await agent_svc.send(
                sid, new_text, resolved, display_content=display,
                harness_prompt=harness_prompt,
                reuse_message_id=target_id)
        except Exception:  # noqa: BLE001 - never strand "active"
            try:
                await asyncio.to_thread(store.update_session, sid,
                                        status="failed")
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            agent_svc.release(sid)

    task = asyncio.create_task(_run())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {"ok": True, "queued": True, "session_id": sid,
            "target_message_id": target_id, "mechanism": mechanism,
            "detail": detail + att_note,
            "removed_messages": truncated["removed_messages"],
            "removed_events": truncated["removed_events"]}


@router.post("/sessions/{sid}/messages/{mid}/edit")
async def edit_message(sid: str, mid: str, body: EditMessage,
                       request: Request) -> dict:
    """Replace a user message, remove everything after it, resend."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    if len(sid) > 256 or len(mid) > 256:
        raise HTTPException(404, "unknown message")
    owner = _owner_of(request)
    if not await asyncio.to_thread(store.may_mutate, sid, owner):
        raise HTTPException(404, "unknown session")
    msg = await asyncio.to_thread(store.get_message, sid, mid)
    if msg is None or msg.get("role") != "user":
        raise HTTPException(404, "unknown message")
    if not body.content.strip() and not rewind.marker_ids(msg["content"]):
        raise HTTPException(400, "empty message")
    return await _rewind_and_resend(sid, owner, mid, body.content.strip())


@router.post("/sessions/{sid}/messages/{mid}/retry")
async def retry_message(sid: str, mid: str, request: Request) -> dict:
    """Regenerate an assistant reply: rewind to its user message and
    resend that text unchanged, replacing the reply (and anything
    after it). A user message id retries that message directly."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    if len(sid) > 256 or len(mid) > 256:
        raise HTTPException(404, "unknown message")
    owner = _owner_of(request)
    if not await asyncio.to_thread(store.may_mutate, sid, owner):
        raise HTTPException(404, "unknown session")
    messages = await asyncio.to_thread(store.list_messages, sid)
    idx = next((i for i, m in enumerate(messages) if m["id"] == mid), None)
    if idx is None:
        raise HTTPException(404, "unknown message")
    if messages[idx].get("role") == "user":
        target = messages[idx]
    else:
        target = next((m for m in reversed(messages[:idx])
                       if m.get("role") == "user"), None)
        if target is None:
            raise HTTPException(400, "no user message to retry from")
    text = rewind.strip_markers(target["content"])
    if not text and not rewind.marker_ids(target["content"]):
        raise HTTPException(400, "empty message")
    return await _rewind_and_resend(sid, owner, target["id"], text)


@router.post("/sessions/{sid}/cancel")
async def cancel_session(sid: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if not await asyncio.to_thread(store.may_mutate, sid, _owner_of(request)):
        raise HTTPException(404, "unknown session")
    ok = await agent_svc.cancel(sid)
    return {"ok": ok}


