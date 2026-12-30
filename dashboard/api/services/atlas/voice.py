"""Server-side voice legs (STT/TTS) so any device can hold a call.

Route (settings ``atlas_stt_provider`` / ``atlas_voice_provider``,
both default ``auto``):

* STT auto: local faster-whisper (int8 CPU, ``tiny.en`` default —
  measured ~1.3-1.7s for a 5.5s utterance on a 6-vCPU VPS, no key,
  audio never leaves the box) -> OpenAI Whisper when a key is
  configured -> 501 ``{fallback: "browser"}``.
* TTS auto: Microsoft Edge neural voices via the ``edge-tts``
  package (no key; measured first-audio ~0.6-1.3s on the same VPS)
  -> local Piper when a voice model is present (fully offline,
  licence-clean) -> local Kokoro-82M when its ONNX model is present
  -> OpenAI TTS when a key is configured -> browser. Kokoro is
  Apache-2.0 with 54 voices (8 en-GB) and sounds better than Piper,
  but measured RTF 1.75-2.86 on Dominic's 6-vCPU VPS (4.3s for a
  1.5s clause) — far too slow to lead a live call, so it is an
  explicit pin / late fallback, never the auto default.

Caveats, stated plainly: ``edge-tts`` talks to Edge Read Aloud's
unofficial endpoint. It is not a Microsoft API, carries no commercial
output licence, and can break when Microsoft rotates its client
token (7.2.8 got HTTP 403; 7.4.3 works — pin and bump deliberately).
That is why Piper sits right behind it and the provider is a
setting, not hardcoded behaviour. Reply text sent to Edge goes to
Microsoft; STT audio stays local on the default route.

Optional deps live in ``requirements-voice.txt`` — every import here
is lazy, so a dashboard without them still serves chat and answers
501 for voice. Raw keys never reach the browser.
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import threading
import time
import wave
from pathlib import Path
from typing import Any

from . import store as atlas_store

OPENAI_BASE = os.environ.get("ATLAS_OPENAI_BASE", "https://api.openai.com/v1")
MAX_AUDIO_BYTES = 25 * 1024 * 1024
MAX_TTS_CHARS = 4000


class VoiceNotConfigured(Exception):
    """No server-side voice leg: caller should fall back to browser."""


class VoiceUpstreamError(Exception):
    pass


def _settings() -> dict[str, str]:
    return atlas_store.get_settings()


def _api_key() -> str:
    env = os.environ.get("OPENAI_API_KEY", "").strip()
    if env:
        return env
    try:
        from .. import key_service
        return key_service.server_side_key("openai")
    except Exception:  # noqa: BLE001
        return ""


def _has_module(name: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:  # noqa: BLE001
        return False


def _piper_voice_path(settings: dict[str, str] | None = None) -> str:
    """Configured Piper voice, else first ~/.piper_voices/*.onnx."""
    settings = settings if settings is not None else _settings()
    configured = (settings.get("atlas_piper_voice") or "").strip()
    env = os.environ.get("ATLAS_PIPER_VOICE", "").strip()
    for candidate in (env, configured):
        if not candidate:
            continue
        path = Path(candidate).expanduser()
        if path.is_file():
            return str(path)
        named = Path.home() / ".piper_voices" / f"{candidate}.onnx"
        if named.is_file():
            return str(named)
    voices_dir = Path.home() / ".piper_voices"
    try:
        found = sorted(voices_dir.glob("*.onnx"))
    except OSError:
        found = []
    return str(found[0]) if found else ""


def status() -> dict[str, Any]:
    """What the voice legs can actually do right now (no network)."""
    settings = _settings()
    stt_provider = settings.get("atlas_stt_provider") or "auto"
    tts_provider = settings.get("atlas_voice_provider") or "auto"
    whisper = _has_module("faster_whisper")
    edge = _has_module("edge_tts")
    piper = _has_module("piper") and bool(_piper_voice_path(settings))
    kokoro = _has_module("kokoro_onnx") and bool(_kokoro_paths(settings))
    openai = bool(_api_key())
    # Fast lane: a Groq key (env only) opts STT into hosted Whisper
    # Turbo (~216x realtime) ahead of local tiny.en.
    groq = bool(os.environ.get("GROQ_API_KEY", "").strip())
    stt_chain = {"auto": (["groq", "whisper", "openai"] if groq
                          else ["whisper", "openai"]),
                 "whisper": ["whisper"], "openai": ["openai"],
                 "groq": ["groq"],
                 "browser": []}.get(stt_provider, ["whisper", "openai"])
    tts_chain = {"auto": ["edge", "piper", "kokoro", "openai"],
                 "edge": ["edge"], "piper": ["piper"],
                 "kokoro": ["kokoro"],
                 "openai": ["openai"], "browser": []}.get(
                     tts_provider, ["edge", "piper", "kokoro", "openai"])
    available = {"whisper": whisper, "groq": groq, "edge": edge,
                 "piper": piper, "kokoro": kokoro, "openai": openai}
    stt_ready = next((p for p in stt_chain if available.get(p)), "")
    if stt_ready == "whisper":
        warmup()
    tts_ready = next((p for p in tts_chain if available.get(p)), "")
    return {
        "configured": bool(stt_ready or tts_ready),
        "stt": {"provider": stt_provider, "ready": stt_ready,
                "model": settings.get("atlas_whisper_model") or "tiny.en",
                "local": stt_ready == "whisper"},
        "tts": {"provider": tts_provider, "ready": tts_ready,
                "voice": (settings.get("atlas_kokoro_voice")
                          or "bm_george") if tts_ready == "kokoro" else
                         (settings.get("atlas_edge_voice")
                          or "en-GB-RyanNeural"),
                "local": tts_ready in ("piper", "kokoro")},
    }


def configured() -> bool:
    return bool(status()["configured"])


_warmup_started = False


def warmup() -> None:
    """Preload the whisper model in the background (first utterance
    otherwise pays ~3s of model load mid-call). Idempotent."""
    global _warmup_started
    import importlib.util
    if _warmup_started or importlib.util.find_spec("faster_whisper") is None:
        return
    _warmup_started = True
    settings = _settings()
    if (settings.get("atlas_stt_provider") or "auto") in ("browser", "openai"):
        return
    model_name = settings.get("atlas_whisper_model") or "tiny.en"
    # Only preload a model that is already on disk: status() must
    # never trigger a 75MB download as a side effect. First-ever
    # transcription downloads it (or set ATLAS_VOICE_WARMUP=1).
    cached = Path(_model_dir()) / (
        "models--Systran--faster-whisper-" + model_name)
    if not cached.exists() and os.environ.get(
            "ATLAS_VOICE_WARMUP", "").strip() != "1":
        _warmup_started = False
        return

    def _load() -> None:
        try:
            _load_whisper(model_name)
        except Exception:  # noqa: BLE001 — first call retries + reports
            pass

    threading.Thread(target=_load, name="atlas-voice-warmup",
                     daemon=True).start()


# ---------------------------------------------------------------------------
# STT: local faster-whisper
# ---------------------------------------------------------------------------
_whisper_lock = threading.Lock()
_whisper_model: Any = None
_whisper_model_name = ""


def _model_dir() -> str:
    override = os.environ.get("ATLAS_VOICE_MODEL_DIR", "").strip()
    if override:
        return override
    try:
        from ...config import DATA_DIR
        return str(Path(DATA_DIR) / "voice-models")
    except Exception:  # noqa: BLE001
        return str(Path.home() / ".cache" / "atlas-voice-models")


def _load_whisper(name: str) -> Any:
    """Cached model singleton; first call downloads weights (~75MB
    for tiny.en) into the Atlas data dir."""
    global _whisper_model, _whisper_model_name
    with _whisper_lock:
        if _whisper_model is not None and _whisper_model_name == name:
            return _whisper_model
        from faster_whisper import WhisperModel
        # 2 threads measured fastest on the shared 6-vCPU VPS;
        # more threads contended with the dashboard/agents.
        threads = max(1, min(2, os.cpu_count() or 2))
        _whisper_model = WhisperModel(
            name, device="cpu", compute_type="int8",
            cpu_threads=threads, download_root=_model_dir())
        _whisper_model_name = name
        return _whisper_model


def _decode_audio(audio: bytes):
    """16kHz mono float32 samples via ffmpeg, else raw bytes.

    faster-whisper's own decoder goes through PyAV, whose API broke
    under it (av 19: ``open() got an unexpected keyword argument
    'metadata_errors'`` — caught in e2e). ffmpeg is already an Atlas
    host dependency and decodes webm/opus + Safari mp4 uniformly."""
    import shutil
    import subprocess

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return io.BytesIO(audio)
    proc = subprocess.run(
        [ffmpeg, "-v", "error", "-i", "pipe:0", "-f", "s16le",
         "-ac", "1", "-ar", "16000", "pipe:1"],
        input=audio, capture_output=True, timeout=30)
    if proc.returncode != 0 or not proc.stdout:
        return io.BytesIO(audio)
    import numpy as np
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(
        np.float32) / 32768.0


def _transcribe_local(audio: bytes, model_name: str) -> str:
    model = _load_whisper(model_name)
    decoded = _decode_audio(audio)
    # Inference is not thread-safe per model instance in practice;
    # serialise utterances (one caller, short clips).
    with _whisper_lock:
        segments, _info = model.transcribe(
            decoded, language="en", beam_size=1,
            vad_filter=True, without_timestamps=True,
            condition_on_previous_text=False, temperature=0.0)
        return " ".join(s.text.strip() for s in segments).strip()


async def _transcribe_openai(audio: bytes, filename: str,
                             content_type: str) -> dict[str, Any]:
    key = _api_key()
    if not key:
        raise VoiceNotConfigured("no OpenAI key configured for voice")
    model = _settings().get("atlas_stt_model") or "whisper-1"
    import httpx
    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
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


async def _transcribe_groq(audio: bytes, filename: str,
                           content_type: str, key: str) -> dict[str, Any]:
    """Groq hosted Whisper Turbo: OpenAI-compatible, ~216x realtime,
    free tier 10 req/min + 100/day. Key from env only."""
    model = _settings().get("atlas_groq_stt_model") or "whisper-large-v3-turbo"
    import httpx
    try:
        async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
            resp = await client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data={"model": model, "response_format": "json",
                      "language": "en", "temperature": "0"},
                files={"file": (filename or "audio.webm", audio,
                                content_type or "audio/webm")})
    except Exception as exc:  # noqa: BLE001
        raise VoiceUpstreamError(f"groq transcription failed: {exc}") from None
    if resp.status_code >= 400:
        raise VoiceUpstreamError(
            f"groq transcription upstream returned {resp.status_code}")
    data = resp.json()
    return {"text": str(data.get("text") or "").strip(),
            "provider": "groq", "model": model}


async def transcribe(audio: bytes, filename: str = "audio.webm",
                     content_type: str = "audio/webm") -> dict[str, Any]:
    """Utterance STT. Returns {text, provider, model, latency_ms}."""
    if not audio:
        raise VoiceUpstreamError("empty audio upload")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceUpstreamError("audio upload too large")
    settings = _settings()
    provider = settings.get("atlas_stt_provider") or "auto"
    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    chain = {"auto": (["groq", "whisper", "openai"] if groq_key
                      else ["whisper", "openai"]),
             "whisper": ["whisper"], "groq": ["groq"],
             "openai": ["openai"], "browser": []}.get(
                 provider, ["whisper", "openai"])
    started = time.monotonic()
    errors: list[str] = []
    attempted = False
    for leg in chain:
        try:
            if leg == "whisper":
                if not _has_module("faster_whisper"):
                    errors.append("faster-whisper not installed")
                    continue
                attempted = True
                model_name = settings.get("atlas_whisper_model") or "tiny.en"
                text = await asyncio.to_thread(
                    _transcribe_local, audio, model_name)
                return {"text": text, "provider": "whisper-local",
                        "model": model_name,
                        "latency_ms": round(
                            (time.monotonic() - started) * 1000)}
            if leg == "groq":
                if not groq_key:
                    errors.append("no GROQ_API_KEY configured for voice")
                    continue
                attempted = True
                result = await _transcribe_groq(
                    audio, filename, content_type, groq_key)
                result["latency_ms"] = round(
                    (time.monotonic() - started) * 1000)
                return result
            if not _api_key():
                errors.append("no OpenAI key configured for voice")
                continue
            attempted = True
            result = await _transcribe_openai(audio, filename, content_type)
            result["latency_ms"] = round((time.monotonic() - started) * 1000)
            return result
        except VoiceNotConfigured as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 — try the next leg
            errors.append(f"{leg}: {exc}")
    if attempted:
        raise VoiceUpstreamError(
            "server transcription failed (" + "; ".join(errors) + ")")
    raise VoiceNotConfigured(
        "server transcription not configured (" + "; ".join(errors) + ")")


# ---------------------------------------------------------------------------
# TTS: Edge neural -> Piper local -> OpenAI
# ---------------------------------------------------------------------------
def _sentences(text: str) -> list[str]:
    parts = re.findall(r"[^.!?]+[.!?]+[\"')\]]*\s*|[^.!?]+$", text)
    return [p.strip() for p in parts if p.strip()] or [text]


def _speed(settings: dict[str, str]) -> float:
    try:
        return max(0.5, min(2.0, float(settings.get("atlas_voice_speed") or 1)))
    except (TypeError, ValueError):
        return 1.0


async def _tts_edge(text: str, voice: str, speed: float = 1.0) -> bytes:
    import edge_tts
    chunks: list[bytes] = []
    rate = f"{round((speed - 1) * 100):+d}%"

    async def collect() -> None:
        communicate = edge_tts.Communicate(text, voice, rate=rate)
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                chunks.append(chunk["data"])

    await asyncio.wait_for(collect(), timeout=30.0)
    audio = b"".join(chunks)
    if not audio:
        raise VoiceUpstreamError("edge tts returned no audio")
    return audio


_piper_lock = threading.Lock()
_piper_voice: Any = None
_piper_voice_path_loaded = ""


def _tts_piper_sync(text: str, voice_path: str,
                    speed: float = 1.0) -> bytes:
    global _piper_voice, _piper_voice_path_loaded
    with _piper_lock:
        if _piper_voice is None or _piper_voice_path_loaded != voice_path:
            from piper import PiperVoice
            _piper_voice = PiperVoice.load(voice_path)
            _piper_voice_path_loaded = voice_path
        voice = _piper_voice
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(voice.config.sample_rate)
            # Sentence by sentence: Piper's first chunk for one long
            # sentence measured 1.5-3.4s; short sentences ~0.5s.
            # Piper length_scale is inverse speed (>1 = slower).
            syn_config = None
            if speed != 1.0:
                try:
                    from piper import SynthesisConfig
                    syn_config = SynthesisConfig(length_scale=1.0 / speed)
                except Exception:  # noqa: BLE001 — older piper-tts
                    syn_config = None
            for sentence in _sentences(text):
                chunks = (voice.synthesize(sentence, syn_config=syn_config)
                          if syn_config is not None
                          else voice.synthesize(sentence))
                for chunk in chunks:
                    wf.writeframes(chunk.audio_int16_bytes)
        return buf.getvalue()


def _kokoro_paths(settings: dict[str, str] | None = None) -> tuple[str, str] | None:
    """(model, voices) ONNX files, else None. Env ATLAS_KOKORO_DIR
    wins; default is <voice-models>/kokoro/ beside the whisper cache.
    Files are operator-installed (~311MB fp32 + 27MB voices); Atlas
    never downloads them as a side effect."""
    dirs = []
    env = os.environ.get("ATLAS_KOKORO_DIR", "").strip()
    if env:
        dirs.append(Path(env).expanduser())
    dirs.append(Path(_model_dir()) / "kokoro")
    for d in dirs:
        model, voices = d / "kokoro-v1.0.onnx", d / "voices-v1.0.bin"
        if model.is_file() and voices.is_file():
            return str(model), str(voices)
    return None


_kokoro_lock = threading.Lock()
_kokoro_model: Any = None
_kokoro_paths_loaded: tuple[str, str] | None = None


def _tts_kokoro_sync(text: str, voice_name: str,
                     paths: tuple[str, str], speed: float = 1.0,
                     blend_voice: str = "", blend_weight: int = 0) -> bytes:
    global _kokoro_model, _kokoro_paths_loaded
    # Serialise: one model instance, and synthesis saturates the CPU
    # anyway (measured 600% during bench) — parallel legs only thrash.
    with _kokoro_lock:
        if _kokoro_model is None or _kokoro_paths_loaded != paths:
            from kokoro_onnx import Kokoro
            _kokoro_model = Kokoro(paths[0], paths[1])
            _kokoro_paths_loaded = paths
        lang = "en-gb" if voice_name.startswith("b") else "en-us"
        # Kokoro voices are style vectors: blend a second voice in
        # by weight to make a voice neither preset gives alone.
        voice: Any = voice_name
        if blend_voice and blend_weight > 0:
            w = max(0, min(100, blend_weight)) / 100.0
            voice = (_kokoro_model.get_voice_style(voice_name) * (1 - w)
                     + _kokoro_model.get_voice_style(blend_voice) * w)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            for sentence in _sentences(text):
                samples, _sr = _kokoro_model.create(
                    sentence, voice=voice, speed=speed, lang=lang)
                import numpy as np
                pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
                wf.writeframes(pcm.tobytes())
        return buf.getvalue()


async def _tts_openai(text: str, speed: float = 1.0,
                      voice_override: str = "") -> bytes:
    key = _api_key()
    if not key:
        raise VoiceNotConfigured("no OpenAI key configured for voice")
    settings = _settings()
    model = settings.get("atlas_tts_model") or "gpt-4o-mini-tts"
    voice = voice_override or settings.get("atlas_tts_voice") or "alloy"
    import httpx
    try:
        async with httpx.AsyncClient(timeout=60.0, trust_env=False) as client:
            resp = await client.post(
                f"{OPENAI_BASE}/audio/speech",
                headers={"Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"},
                json={"model": model, "voice": voice, "input": text,
                      "response_format": "mp3", "speed": speed})
    except Exception as exc:  # noqa: BLE001
        raise VoiceUpstreamError(f"tts request failed: {exc}") from None
    if resp.status_code >= 400:
        raise VoiceUpstreamError(f"tts upstream returned {resp.status_code}")
    return resp.content


async def tts(text: str,
              overrides: dict[str, str] | None = None
              ) -> tuple[bytes, str, str, int]:
    """TTS for one (usually sentence-sized) chunk.

    Returns (audio_bytes, content_type, provider, latency_ms). The
    client pipelines sentence chunks, so first-audio is one short
    sentence away, and stopping playback cancels the rest."""
    text = (text or "").strip()[:MAX_TTS_CHARS]
    if not text:
        raise VoiceUpstreamError("empty text")
    settings = _settings()
    if overrides:  # voice-picker preview of unsaved choices
        settings = {**settings, **{k: v for k, v in overrides.items()
                                    if k in atlas_store.SETTING_KEYS}}
    provider = settings.get("atlas_voice_provider") or "auto"
    speed = _speed(settings)
    chain = {"auto": ["edge", "piper", "kokoro", "openai"],
             "edge": ["edge"], "piper": ["piper"],
             "kokoro": ["kokoro"], "openai": ["openai"],
             "browser": []}.get(
                 provider, ["edge", "piper", "kokoro", "openai"])
    started = time.monotonic()
    errors: list[str] = []
    attempted = False
    for leg in chain:
        try:
            if leg == "edge":
                if not _has_module("edge_tts"):
                    errors.append("edge-tts not installed")
                    continue
                attempted = True
                audio = await _tts_edge(
                    text, settings.get("atlas_edge_voice")
                    or "en-GB-RyanNeural", speed)
                return audio, "audio/mpeg", "edge", round(
                    (time.monotonic() - started) * 1000)
            if leg == "piper":
                voice_path = _piper_voice_path(settings)
                if not _has_module("piper") or not voice_path:
                    errors.append("piper voice not installed")
                    continue
                attempted = True
                audio = await asyncio.to_thread(
                    _tts_piper_sync, text, voice_path, speed)
                return audio, "audio/wav", "piper", round(
                    (time.monotonic() - started) * 1000)
            if leg == "kokoro":
                paths = _kokoro_paths(settings)
                if not _has_module("kokoro_onnx") or not paths:
                    errors.append("kokoro model not installed")
                    continue
                attempted = True
                try:
                    blend_w = int(settings.get(
                        "atlas_kokoro_blend_weight") or 0)
                except ValueError:
                    blend_w = 0
                audio = await asyncio.to_thread(
                    _tts_kokoro_sync, text,
                    settings.get("atlas_kokoro_voice") or "bm_george",
                    paths, speed,
                    settings.get("atlas_kokoro_blend_voice") or "",
                    blend_w)
                return audio, "audio/wav", "kokoro", round(
                    (time.monotonic() - started) * 1000)
            if not _api_key():
                errors.append("no OpenAI key configured for voice")
                continue
            attempted = True
            audio = await _tts_openai(text, speed)
            return audio, "audio/mpeg", "openai", round(
                (time.monotonic() - started) * 1000)
        except VoiceNotConfigured as exc:
            errors.append(str(exc))
        except Exception as exc:  # noqa: BLE001 — try the next leg
            errors.append(f"{leg}: {exc}")
    if attempted:
        raise VoiceUpstreamError(
            "server tts failed (" + "; ".join(errors) + ")")
    raise VoiceNotConfigured(
        "server tts not configured (" + "; ".join(errors) + ")")
