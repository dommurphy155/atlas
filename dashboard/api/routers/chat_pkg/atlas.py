"""Atlas Operator routes: brain pill, voice legs, operator controls.

Contracts for the frontend lane:
* ``GET  /api/chat/atlas/brain?lane=voice|planner[&model=pin]``
  -> {provider, model, tier, cost_label, reason, available, lane,
      policy, kill_switch, chain: [...], paid_boundary: {...}|null}
* ``POST /api/chat/atlas/voice/transcribe`` (multipart, field
  ``file`` or ``audio``, or JSON base64; JSON may set
  ``format: "pcm16"`` for raw PCM16LE 16kHz mono) -> {text,
  provider, model, latency_ms, partial, final}; NVIDIA speech
  if configured, else local faster-whisper, else OpenAI only if
  already keyed, else
  501 {fallback: "browser", error}
* ``POST /api/chat/atlas/voice/transcribe/partial`` same upload,
  cumulative audio-so-far -> local-only greedy preview
  {text, partial: true, final: false} (``busy: true`` = skipped
  tick, keep the previous preview)
* ``POST /api/chat/atlas/voice/tts`` {text} -> audio bytes
  (NVIDIA if configured, else Edge neural, else Piper local,
  else OpenAI-if-keyed; Kokoro pin only,
  never auto) with provider/latency headers, or 501 fallback
* ``POST /api/chat/atlas/voice/warm`` -> preload local STT model +
  pre-synthesise filler phrases (call-open hook)
* ``GET  /api/chat/atlas/voice/fillers`` / ``.../voice/filler/{i}``
  -> cached filler phrases ("One moment." …) as instant audio
* Status/settings/memory/audit/undo/kill-switch/paid-consents below.

Raw provider keys never leave the server: voice uses the user's
already-configured OpenAI key inside this process only. Existing
providers only — no new external speech service.
"""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from ... import security
from ...deps import client_ip, rate_limit, require_csrf, require_session
from ...services.atlas import brain as brain_mod
from ...services.atlas import store as atlas_store
from ...services.atlas import tools as atlas_tools
from ...services.atlas import vault as vault_mod
from ...services.atlas import voice as voice_mod
from ...services.chat.agents import valid_atlas_model
from .sessions import _owner_of

router = APIRouter(prefix="/api/chat/atlas", tags=["chat-atlas"])


# ---------------------------------------------------------------------------
# Brain pill
# ---------------------------------------------------------------------------
@router.get("/brain")
async def brain(request: Request, lane: str = "planner",
                model: str = "") -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    if lane not in brain_mod.LANES:
        raise HTTPException(400, "lane must be voice or planner")
    pin = model.strip()
    if pin and not valid_atlas_model(pin):
        raise HTTPException(400, "model must be '' or 'provider/model-id'")
    # Catalogue gathering may fetch/cache: off the event loop.
    choice = await asyncio.to_thread(brain_mod.choose, lane, pin=pin)
    return choice.public()


@router.get("/status")
def status(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    kill, forced = atlas_store.kill_switch_on()
    settings = atlas_store.get_settings()
    return {
        "configured": brain_mod.configured(),
        "kill_switch": kill,
        "kill_switch_env_forced": forced,
        "policy": settings.get("atlas_brain_policy"),
        "settings": settings,
        "voice": {**voice_mod.status(),
                  "provider": settings.get("atlas_voice_provider"),
                  "stt_model": settings.get("atlas_stt_model"),
                  "tts_model": settings.get("atlas_tts_model"),
                  "tts_voice": settings.get("atlas_tts_voice")},
        "vault": {"configured": vault_mod.configured(),
                  "path": settings.get("atlas_vault_path", ""),
                  "inbox": settings.get("atlas_vault_inbox", "")},
        "memory_count": len(atlas_store.memory_list(limit=500)),
        "undo_count": len([u for u in atlas_store.undo_list(limit=100)
                           if not u.get("applied_at")]),
        "usage_today": atlas_store.usage_today(),
        "paid_consents": atlas_store.consent_list(),
    }


class SettingsUpdate(BaseModel):
    values: dict[str, str]


@router.post("/settings")
def set_settings(body: SettingsUpdate, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    try:
        settings = atlas_store.set_settings(body.values)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    security.audit("atlas_settings_changed", "", client_ip(request),
                   f"keys={'+'.join(sorted(body.values))}")
    return {"settings": settings}


class KillSwitchBody(BaseModel):
    enabled: bool


@router.post("/kill-switch")
def kill_switch(body: KillSwitchBody, request: Request) -> dict:
    """User-only kill switch control. The model has an enable-only
    tool; disabling is exclusively this authed route (or env)."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    result = atlas_store.set_kill_switch(body.enabled)
    security.audit("atlas_kill_switch", "", client_ip(request),
                   f"enabled={body.enabled}")
    return result


# ---------------------------------------------------------------------------
# Memory / audit / undo / consents (user control surface)
# ---------------------------------------------------------------------------
@router.get("/memory")
def memory_list(request: Request, q: str = "", limit: int = 100) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    rows = (atlas_store.memory_search(q, limit=limit) if q.strip()
            else atlas_store.memory_list(limit=limit))
    return {"memories": rows}


class MemoryCreate(BaseModel):
    text: str = Field(max_length=2000)
    kind: str = "fact"
    scope: str = "global"
    pinned: bool = False
    local_only: bool = False


@router.post("/memory")
def memory_create(body: MemoryCreate, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    try:
        row = atlas_store.memory_add(
            body.text, kind=body.kind, scope=body.scope,
            source="user_explicit", pinned=body.pinned,
            local_only=body.local_only)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"memory": row}


class MemoryPatch(BaseModel):
    text: str | None = Field(default=None, max_length=2000)
    kind: str | None = None
    pinned: bool | None = None
    local_only: bool | None = None


@router.patch("/memory/{memory_id}")
def memory_patch(memory_id: str, body: MemoryPatch,
                 request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    try:
        row = atlas_store.memory_update(
            memory_id, text=body.text, kind=body.kind,
            pinned=body.pinned, local_only=body.local_only)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    if row is None:
        raise HTTPException(404, "unknown memory")
    return {"memory": row}


@router.delete("/memory/{memory_id}")
def memory_delete(memory_id: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    deleted = atlas_store.memory_forget(memory_id)
    if deleted is None:
        raise HTTPException(404, "unknown memory")
    return {"ok": True, "forgotten": deleted}


@router.get("/audit")
def audit(request: Request, limit: int = 50) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"actions": atlas_store.audit_list(limit=limit)}


@router.get("/undo")
def undo_list(request: Request, limit: int = 20) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"undo": atlas_store.undo_list(limit=limit)}


class UndoBody(BaseModel):
    undo_id: str = ""


@router.post("/undo")
async def undo_apply(body: UndoBody, request: Request) -> dict:
    """User-tapped undo: runs through the same tool executor (audit
    row, tier gate) with an approval channel that always allows —
    the tap on this route IS the approval."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)

    async def _allow(_payload: dict) -> str:
        return "allow"

    ctx = atlas_tools.ToolContext(
        session_id="", owner=_owner_of(request),
        permission_mode="approve_for_me", approve=_allow)
    result = await atlas_tools.execute(
        ctx, "atlas_undo_apply", {"undo_id": body.undo_id})
    if not result.get("ok"):
        raise HTTPException(400, str(result.get("error") or "undo failed"))
    return result


@router.get("/paid-consents")
def paid_consents(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    return {"consents": atlas_store.consent_list()}


@router.delete("/paid-consents/{consent_id}")
def paid_consent_revoke(consent_id: str, request: Request) -> dict:
    require_session(request)
    require_csrf(request)
    rate_limit(request, 30, window=60)
    if not atlas_store.consent_revoke(consent_id):
        raise HTTPException(404, "unknown consent")
    return {"ok": True}


# ---------------------------------------------------------------------------
# Voice
# ---------------------------------------------------------------------------
def _parse_multipart(body: bytes, content_type: str) -> tuple[bytes, str, str]:
    """Minimal multipart/form-data parser for the audio upload.

    python-multipart is not a dependency of this project and the
    global CSRF middleware requires JSON mutations; this one route is
    the deliberate exception (see main.py). Returns
    (audio_bytes, filename, part_content_type)."""
    m = re.search(r"boundary=(?:\"([^\"]+)\"|([^;]+))", content_type or "")
    if not m:
        raise ValueError("multipart boundary missing")
    boundary = (m.group(1) or m.group(2)).strip().encode()
    delimiter = b"--" + boundary
    best: tuple[bytes, str, str] | None = None
    for part in body.split(delimiter):
        if not part or part in (b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        if part.endswith(b"--"):
            part = part[:-2]
            if part.endswith(b"\r\n"):
                part = part[:-2]
        header_blob, sep, data = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = header_blob.decode("utf-8", "replace").lower()
        name_m = re.search(r'name="([^"]+)"', headers)
        if not name_m or name_m.group(1) not in ("file", "audio"):
            continue
        file_m = re.search(r'filename="([^"]*)"', headers)
        type_m = re.search(r"content-type:\s*([^\r\n]+)", headers)
        filename = (file_m.group(1) if file_m else "") or "audio.webm"
        # Filename is only a label for the upstream; strip any path.
        filename = filename.replace("\\", "/").split("/")[-1][:100] \
            or "audio.webm"
        best = (data, filename,
                type_m.group(1).strip() if type_m else "audio/webm")
    if best is None:
        raise ValueError("no audio file part (expected field 'file')")
    return best


def _voice_fallback(error: str) -> JSONResponse:
    return JSONResponse(status_code=501,
                        content={"fallback": "browser", "error": error})


async def _read_audio_upload(
        request: Request) -> tuple[bytes, str, str, str]:
    """(audio, filename, content_type, audio_format) from multipart,
    raw audio/*, or JSON base64 (``format: "pcm16"`` = raw PCM16LE
    16kHz mono, the chunked-partial fast path)."""
    body = await request.body()
    if len(body) > voice_mod.MAX_AUDIO_BYTES + 1024 * 1024:
        raise HTTPException(413, "audio upload too large")
    content_type = request.headers.get("content-type", "")
    audio_format = "auto"
    try:
        if content_type.startswith("multipart/form-data"):
            audio, filename, part_type = _parse_multipart(body, content_type)
        elif content_type.startswith("audio/") or \
                content_type.startswith("application/x-pcm16"):
            audio, filename, part_type = body, "audio.webm", content_type
            if "pcm" in content_type or "L16" in content_type:
                audio_format = "pcm16"
        elif content_type.startswith("application/json"):
            # Frontend sends JSON base64 (CSRF middleware requires JSON
            # mutations); accept it alongside multipart.
            import base64 as _b64
            import json as _json
            payload = _json.loads(body or b"{}")
            audio = _b64.b64decode(str(payload.get("audio_base64") or ""),
                                   validate=True)
            filename = str(payload.get("filename") or "audio.webm")[:120]
            part_type = str(payload.get("mime_type") or "audio/webm")[:80]
            fmt = str(payload.get("format")
                      or payload.get("audio_format") or "auto")[:20]
            audio_format = "pcm16" if fmt == "pcm16" else "auto"
            if not audio:
                raise ValueError("empty audio_base64")
        else:
            raise ValueError("expected multipart or JSON base64 audio upload")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return audio, filename, part_type, audio_format


async def _transcribe_route(request: Request, partial: bool):
    require_session(request)
    require_csrf(request)
    # Partials tick ~1/s during speech; finals are per-utterance.
    rate_limit(request, 180 if partial else 30, window=60)
    audio, filename, part_type, audio_format = \
        await _read_audio_upload(request)
    try:
        return await voice_mod.transcribe(
            audio, filename, part_type, partial=partial,
            audio_format=audio_format)
    except voice_mod.VoiceNotConfigured as exc:
        return _voice_fallback(str(exc))
    except voice_mod.VoiceUpstreamError as exc:
        return JSONResponse(status_code=502,
                            content={"fallback": "browser",
                                     "error": str(exc)})


@router.post("/voice/transcribe")
async def voice_transcribe(request: Request):
    return await _transcribe_route(request, partial=False)


@router.post("/voice/transcribe/partial")
async def voice_transcribe_partial(request: Request):
    return await _transcribe_route(request, partial=True)


class WarmBody(BaseModel):
    force: bool = False


@router.post("/voice/warm")
async def voice_warm(body: WarmBody, request: Request) -> dict:
    """Call-open hook: preload the local STT model (``force`` may
    download it) and pre-synthesise filler audio in the background."""
    require_session(request)
    require_csrf(request)
    rate_limit(request, 20, window=60)
    return {"stt": voice_mod.warmup(force=body.force),
            "filler": voice_mod.warm_fillers()}


@router.get("/voice/fillers")
def voice_fillers(request: Request) -> dict:
    require_session(request)
    rate_limit(request, 60, window=60)
    info = voice_mod.filler_status()
    return {**info, "fillers": [
        {"index": i, "text": text,
         "url": f"/api/chat/atlas/voice/filler/{i}"}
        for i, text in enumerate(info["phrases"])]}


@router.get("/voice/filler/{index}")
async def voice_filler(index: int, request: Request):
    require_session(request)
    rate_limit(request, 120, window=60)
    if not 0 <= index < len(voice_mod.FILLER_PHRASES):
        raise HTTPException(404, "unknown filler index")
    try:
        audio, content_type, provider, cache_hit = \
            await voice_mod.filler_audio(index)
    except voice_mod.VoiceNotConfigured as exc:
        return _voice_fallback(str(exc))
    except voice_mod.VoiceUpstreamError as exc:
        return JSONResponse(status_code=502,
                            content={"fallback": "browser",
                                     "error": str(exc)})
    return Response(
        content=audio, media_type=content_type,
        headers={"X-Atlas-Voice-Provider": provider,
                 "X-Atlas-Filler-Cache": "hit" if cache_hit else "miss",
                 "Cache-Control": "private, max-age=86400"})


class TtsBody(BaseModel):
    text: str = Field(max_length=voice_mod.MAX_TTS_CHARS)
    # Voice-picker preview: unsaved provider/voice/speed/blend choices.
    overrides: dict[str, str] = {}


@router.post("/voice/tts")
async def voice_tts(body: TtsBody, request: Request):
    require_session(request)
    require_csrf(request)
    rate_limit(request, 60, window=60)
    try:
        overrides = atlas_store.validate_settings(body.overrides) \
            if body.overrides else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    try:
        audio, content_type, provider, latency_ms = await voice_mod.tts(
            body.text, overrides)
    except voice_mod.VoiceNotConfigured as exc:
        return _voice_fallback(str(exc))
    except voice_mod.VoiceUpstreamError as exc:
        return JSONResponse(status_code=502,
                            content={"fallback": "browser",
                                     "error": str(exc)})
    return Response(content=audio, media_type=content_type,
                    headers={"X-Atlas-Voice-Provider": provider,
                             "X-Atlas-Voice-Latency-Ms": str(latency_ms)})
