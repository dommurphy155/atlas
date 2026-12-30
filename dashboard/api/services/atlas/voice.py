"""Server-side voice legs (STT/TTS) with the user's own OpenAI key.

Raw keys never reach the browser: the key is read server-side via
``key_service.server_side_key`` (or ``OPENAI_API_KEY`` env) and only
ever builds an Authorization header in this process. When no key is
configured the router answers 501 ``{fallback: "browser"}`` and the
frontend uses browser speech APIs — voice degrades, never disappears.

Model IDs are settings (``atlas_stt_model`` / ``atlas_tts_model`` /
``atlas_tts_voice``), not hardcoded behaviour: provider catalogues
churn faster than releases.
"""
from __future__ import annotations

import os
from typing import Any

from . import store as atlas_store

OPENAI_BASE = os.environ.get("ATLAS_OPENAI_BASE", "https://api.openai.com/v1")
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_TTS_CHARS = 4000


class VoiceNotConfigured(Exception):
    """No server-side voice key: caller should fall back to browser."""


class VoiceUpstreamError(Exception):
    pass


def _api_key() -> str:
    env = os.environ.get("OPENAI_API_KEY", "").strip()
    if env:
        return env
    try:
        from .. import key_service
        return key_service.server_side_key("openai")
    except Exception:  # noqa: BLE001
        return ""


def configured() -> bool:
    return bool(_api_key())


def _settings() -> dict[str, str]:
    return atlas_store.get_settings()


async def transcribe(audio: bytes, filename: str = "audio.webm",
                     content_type: str = "audio/webm") -> dict[str, Any]:
    """Batch STT for push-to-talk. Returns {text, provider, model}."""
    key = _api_key()
    if not key:
        raise VoiceNotConfigured("no OpenAI key configured for voice")
    if not audio:
        raise VoiceUpstreamError("empty audio upload")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceUpstreamError("audio upload too large")
    model = _settings().get("atlas_stt_model") or "whisper-1"
    import httpx
    try:
        async with httpx.AsyncClient(timeout=120.0, trust_env=False) as client:
            resp = await client.post(
                f"{OPENAI_BASE}/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data={"model": model, "response_format": "json"},
                files={"file": (filename or "audio.webm", audio,
                                content_type or "audio/webm")})
    except Exception as exc:  # noqa: BLE001
        raise VoiceUpstreamError(f"transcription request failed: {exc}") from None
    if resp.status_code >= 400:
        raise VoiceUpstreamError(
            f"transcription upstream returned {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise VoiceUpstreamError("transcription upstream returned bad JSON") from None
    return {"text": str(data.get("text") or "").strip(),
            "provider": "openai", "model": model}


async def tts(text: str) -> tuple[bytes, str, str]:
    """TTS. Returns (audio_bytes, content_type, provider)."""
    key = _api_key()
    if not key:
        raise VoiceNotConfigured("no OpenAI key configured for voice")
    text = (text or "").strip()[:MAX_TTS_CHARS]
    if not text:
        raise VoiceUpstreamError("empty text")
    settings = _settings()
    model = settings.get("atlas_tts_model") or "gpt-4o-mini-tts"
    voice = settings.get("atlas_tts_voice") or "alloy"
    import httpx
    try:
        async with httpx.AsyncClient(timeout=120.0, trust_env=False) as client:
            resp = await client.post(
                f"{OPENAI_BASE}/audio/speech",
                headers={"Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"},
                json={"model": model, "voice": voice, "input": text,
                      "response_format": "mp3"})
    except Exception as exc:  # noqa: BLE001
        raise VoiceUpstreamError(f"tts request failed: {exc}") from None
    if resp.status_code >= 400:
        raise VoiceUpstreamError(f"tts upstream returned {resp.status_code}")
    return resp.content, "audio/mpeg", "openai"
