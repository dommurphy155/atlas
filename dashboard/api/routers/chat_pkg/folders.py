"""Working-folder routes: identity/default/recents + folder search."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ...deps import rate_limit, require_csrf, require_session
from ...services.chat import folders
from .sessions import _owner_of

router = APIRouter(prefix="/api/chat", tags=["chat-folders"])


class PickFolder(BaseModel):
    path: str = Field(max_length=4096)


def _payload(owner: str) -> dict:
    return {
        "username": folders.username(),
        "home": folders.home_dir(),
        "default": folders.default_folder(owner),
        "recents": [folders.folder_info(p)
                    for p in folders.recent_folders(owner)],
    }


@router.get("/folders")
def get_folders(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    return _payload(_owner_of(request))


@router.get("/folders/search")
async def search_folders(request: Request, q: str = "") -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    if len(q) > 512:
        raise HTTPException(400, "query too long")
    owner = _owner_of(request)
    # Filesystem walk off the event loop.
    results = await asyncio.to_thread(folders.search_folders, owner, q)
    return {"results": [folders.folder_info(p) for p in results]}


@router.post("/folders/recent")
def pick_folder(body: PickFolder, request: Request) -> dict:
    """Validate + remember a picked folder (drafts have no session row
    yet, so the pick is recorded here and materialises on first send)."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    try:
        path = folders.validate_folder(body.path)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    owner = _owner_of(request)
    folders.record_recent(owner, path)
    return {"folder": folders.folder_info(path), **_payload(owner)}
