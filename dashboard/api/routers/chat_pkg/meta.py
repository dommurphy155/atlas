"""Chat notifications + settings routes."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ... import security
from ...deps import (
    client_ip,
    rate_limit,
    require_csrf,
    require_reauth_strict,
    require_session,
)
from ...services.chat import store
from .terminals import _resolve_shell

REVALIDATE_SECONDS = 30

RUNNABLE_AGENTS = ("claude", "codex", "hermes")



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


