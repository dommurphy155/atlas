"""Compatibility shim — chat routes live in routers/chat_pkg/.

Split from the former 828-line router (sessions, discovery, terminals,
meta, websocket). ``dashboard.api.main`` includes ``.chat_pkg`` routers;
tests importing ``_resolve_shell``/``_owner_of`` from here keep working.
"""
from __future__ import annotations

# Aggregate router for callers that include a single chat router.
from fastapi import APIRouter

from .chat_pkg import (atlas, attachments, discovery, folders, meta,
                       sessions, terminals, ws)
from .chat_pkg.sessions import _owner_of  # noqa: F401
from .chat_pkg.terminals import _resolve_shell  # noqa: F401
from .chat_pkg.ws import _may_subscribe, _origin_ok  # noqa: F401

router = APIRouter()
for _sub in (sessions, discovery, terminals, meta, ws, folders,
             attachments, atlas):
    router.include_router(_sub.router)
