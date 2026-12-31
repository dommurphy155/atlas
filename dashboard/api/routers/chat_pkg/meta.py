"""Chat notifications + settings routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ... import security
from ...deps import (
    client_ip,
    rate_limit,
    require_csrf,
    require_session,
)
from ...services.chat import approval_rules, native_models, push, store
from ...services.chat.agents import RUNNABLE_AGENTS
from .sessions import _owner_of
from .terminals import _resolve_shell

REVALIDATE_SECONDS = 30




router = APIRouter(prefix="/api/chat", tags=["chat-meta"])


class ReadNotes(BaseModel):
    ids: list[str] | None = None


class SettingsUpdate(BaseModel):
    values: dict[str, str]
    password: str = ""


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------
@router.get("/notifications")
def notifications(request: Request, limit: int = 200) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    # 200 (the store cap): the bell groups duplicates client-side, so
    # it needs the whole backlog in view or the badge undercounts.
    notes = store.list_notifications(limit)
    unread = sum(1 for n in notes if not n["read"])
    return {"notifications": notes, "unread": unread}


@router.post("/notifications/read")
def notifications_read(body: ReadNotes, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    store.mark_notifications_read((body.ids or [])[:500] if body.ids else None)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Web Push (PWA notifications while the app is closed)
# ---------------------------------------------------------------------------
class PushKeys(BaseModel):
    p256dh: str = ""
    auth: str = ""


class PushSubscribe(BaseModel):
    endpoint: str = ""
    keys: PushKeys = PushKeys()


class PushUnsubscribe(BaseModel):
    endpoint: str = ""


@router.get("/push/key")
def push_key(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"public_key": push.public_key(),
            "subscriptions": len(store.push_subscriptions())}


@router.post("/push/subscribe")
def push_subscribe(body: PushSubscribe, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    try:
        push.validate_subscription(body.endpoint, body.keys.p256dh,
                                   body.keys.auth)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    store.push_subscribe(body.endpoint, body.keys.p256dh, body.keys.auth)
    return {"ok": True, "subscriptions": len(store.push_subscriptions())}


@router.post("/push/unsubscribe")
def push_unsubscribe(body: PushUnsubscribe, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    if body.endpoint:
        store.push_unsubscribe(body.endpoint[:2048])
    return {"ok": True, "subscriptions": len(store.push_subscriptions())}


@router.post("/push/test")
def push_test(request: Request) -> dict:
    """Send a test push to every subscribed device (explicit user action,
    so it ignores the notifications_enabled setting)."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 10, window=60)
    result = push.send_all("Atlas test finished",
                           "Notifications are working.",
                           tag="atlas-test", urgency="high", ttl=300)
    return {"ok": result["sent"] > 0, **result}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
@router.get("/settings")
def get_settings(request: Request) -> dict:
    require_session(request)
    settings = store.get_settings()
    try:
        from ...services.atlas import store as atlas_store
        settings = {**settings, **atlas_store.get_settings()}
    except Exception:  # noqa: BLE001
        pass
    return {"settings": settings}


@router.post("/settings")
def set_settings(body: SettingsUpdate, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    # Allowlist FIRST: unknown keys are rejected outright.
    _SETTINGS_KEYS = {
        "chat_max_active", "chat_default_agent", "chat_permission_mode",
        "terminal_max", "terminal_shell",
        "notifications_enabled",
    }
    from ...services.atlas import store as atlas_store
    unknown = set(body.values) - _SETTINGS_KEYS - atlas_store.SETTING_KEYS
    if unknown:
        raise HTTPException(400, f"unknown setting(s): {', '.join(sorted(unknown))}")
    # Atlas Operator settings live in their own table (vault paths
    # exceed the chat settings 256-char truncation) and validate
    # through the operator store: policy enum, caps, kill switch.
    atlas_values = {k: v for k, v in body.values.items()
                    if k in atlas_store.SETTING_KEYS}
    if atlas_values:
        try:
            atlas_store.set_settings(atlas_values)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
    body.values = {k: v for k, v in body.values.items()
                   if k not in atlas_store.SETTING_KEYS}
    values = {k: str(v) for k, v in body.values.items()}
    # Validate/clamp numerics + booleans + agent server-side: an
    # unvalidated "chat_max_active": "999999" (or "abc" silently falling
    # back) must not reach the store.
    _NUMERIC = {"chat_max_active": (1, 64), "terminal_max": (0, 64)}
    for key, (lo, hi) in _NUMERIC.items():
        if key in values:
            try:
                values[key] = str(max(lo, min(int(values[key].strip()), hi)))
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} must be an integer") from None
    for key in ("notifications_enabled",):
        if key in values:
            v = values[key].strip().lower()
            if v not in ("true", "false"):
                raise HTTPException(400, f"{key} must be true or false")
            values[key] = v
    if "chat_default_agent" in values:
        v = values["chat_default_agent"].strip().lower()
        if v and v not in RUNNABLE_AGENTS:
            raise HTTPException(400, "unknown default agent")
        values["chat_default_agent"] = v
    for key, v in values.items():
        if len(v) > 256:
            raise HTTPException(400, f"{key} too long")
    # No password reauth once logged in (operator decision): session +
    # CSRF is the proof for every setting, sensitive ones included.
    if "terminal_shell" in values and not _resolve_shell(values["terminal_shell"]):
        raise HTTPException(400, "unsupported shell")
    # Reject a nonsense permission mode rather than silently falling back: an
    # operator who types "readonly" must not get full root.
    if "chat_permission_mode" in values:
        # New modes plus legacy spellings (mapped, never stored raw).
        mode = values["chat_permission_mode"].strip().lower()
        mode = store._LEGACY_PERMISSION_MODES.get(mode, mode)
        if mode not in store.PERMISSION_MODES:
            raise HTTPException(400, "unsupported permission mode")
        values["chat_permission_mode"] = mode
    security.audit("chat_settings_changed", "", client_ip(request),
                   f"keys={'+'.join(sorted(values))}")
    merged = store.set_settings(values) if values else store.get_settings()
    try:
        from ...services.atlas import store as atlas_store
        merged = {**merged, **atlas_store.get_settings()}
    except Exception:  # noqa: BLE001
        pass
    return {"settings": merged}


# ---------------------------------------------------------------------------
# Session search + per-session usage
# ---------------------------------------------------------------------------
@router.get("/search")
def search(request: Request, q: str = "", agent: str = "",
           limit: int = 30) -> dict:
    """Title + content search over owned sessions (auth-gated, bounded).

    Content lives in chat_message; discovered history transcripts are not
    in the DB and are title-matched client-side only.
    """
    require_session(request)
    rate_limit(request, 60, window=60)
    if agent and agent not in RUNNABLE_AGENTS:
        raise HTTPException(400, f"unknown agent {agent!r}")
    results = store.search_sessions(_owner_of(request), q, agent=agent,
                                    limit=limit)
    return {"results": results, "query": q.strip()[:200]}


@router.get("/sessions/{sid}/usage")
def session_usage(sid: str, request: Request) -> dict:
    """Provider-reported token/cost totals for one owned session."""
    require_session(request)
    rate_limit(request, 120, window=60)
    if len(sid) > 256 or store.get_session(
            sid, owner=_owner_of(request)) is None:
        raise HTTPException(404, "unknown session")
    return {"usage": store.session_usage(sid)}




@router.get("/native-models")
def native_models_route(request: Request, agent: str = "") -> dict:
    """Agent-native free models (OpenCode/Pi/Hermes), discovered live
    where possible. Empty lane for agents without one."""
    require_session(request)
    rate_limit(request, 60, window=60)
    return native_models.catalogue(agent)


# ---------------------------------------------------------------------------
# Remembered approval rules ("Don't ask again", explicit + revocable)
# ---------------------------------------------------------------------------
@router.get("/approval-rules")
def approval_rules_list(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"rules": approval_rules.list_rules()}


@router.delete("/approval-rules/{rule_id}")
def approval_rule_revoke(rule_id: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    if len(rule_id) > 64 or not approval_rules.revoke_rule(rule_id):
        raise HTTPException(404, "unknown rule")
    return {"ok": True}


@router.post("/approval-rules/clear")
def approval_rules_clear(request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    return {"ok": True, "cleared": approval_rules.clear_rules()}
