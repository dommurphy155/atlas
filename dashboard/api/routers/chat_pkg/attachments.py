"""Chat attachment routes: upload, auth-gated serving, capabilities."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ...deps import rate_limit, require_csrf, require_session
from ...services.chat import attachments as attach_svc
from .sessions import _owner_of

router = APIRouter(prefix="/api/chat", tags=["chat-attachments"])


class Upload(BaseModel):
    filename: str = Field(default="", max_length=300)
    # 25MB video -> ~33.4MB base64; the body-limit middleware grants
    # this path a matching budget (see main.body_size_limit).
    data_base64: str = Field(max_length=36_000_000)


@router.post("/attachments")
async def upload_attachment(body: Upload, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    owner = _owner_of(request)
    try:
        # Decode + sniff + ffmpeg frame extraction off the event loop.
        rec = await asyncio.to_thread(
            attach_svc.store_upload, owner, body.filename, body.data_base64)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"attachment": rec}


@router.get("/attachments/{aid}")
def get_attachment(aid: str, request: Request, thumb: int = 0):
    """Serve an attachment to its owner only. The id shape check in
    load() makes path traversal a plain 404."""
    require_session(request)
    rate_limit(request, 240, window=60)
    meta = attach_svc.load(aid, _owner_of(request))
    if meta is None:
        raise HTTPException(404, "unknown attachment")
    if thumb and meta.get("frames"):
        path = attach_svc.attach_dir() / meta["frames"][0]
        media = "image/jpeg"
    else:
        path = attach_svc.file_path(meta)
        media = meta["mime"]
    if not path.exists():
        raise HTTPException(404, "unknown attachment")
    return FileResponse(
        path, media_type=media,
        headers={
            # User-supplied bytes: never sniff, never cache shared,
            # render inline only as the sniffed media type.
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=3600",
            "Content-Disposition": "inline",
        })


@router.get("/capabilities")
def chat_capabilities(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 120, window=60)
    return attach_svc.capabilities()
