"""Server-side voice legs (STT/TTS) so any device can hold a call.

Existing providers only — no new external service is introduced
here. Speech reply/translation is NVIDIA (brain routing untouched,
free to choose any existing provider): Parakeet TDT 0.6B ASR
(en-GB; CTC 1.1B en-US selectable via settings) and
Magpie TTS Multilingual via NVCF invocation endpoints, using the
existing NVIDIA key. Measured 2026-12-30 on Dominic's VPS: key
valid, functions ACTIVE, but hosted speech timed out (known
outage since ~2026-12-15), so a circuit breaker skips NVIDIA in
auto for 10 minutes after a failure and local Whisper/Edge/Piper
carry the call with no added delay.

Route (settings ``atlas_stt_provider`` / ``atlas_voice_provider``,
both default ``auto``):

* STT auto: NVIDIA speech if configured -> local faster-whisper
  (int8 CPU, ``tiny.en`` default —
  measured ~1.3-1.7s for a 5.5s utterance on a 6-vCPU VPS, no key,
  audio never leaves the box; ``base.en``/``small.en`` trade latency
  for accuracy via ``atlas_whisper_model``) -> OpenAI Whisper only
  when a key is already configured -> 501 ``{fallback: "browser"}``.
  Partials (``transcribe(..., partial=True)``) are local-only,
  greedy, and skip rather than queue behind a final pass.
* TTS auto: NVIDIA speech if configured -> Microsoft Edge neural
  voices via the ``edge-tts``
  package (no key; measured first-audio ~0.6-1.3s on the same VPS)
  -> local Piper when a voice model is present (fully offline,
  licence-clean) -> OpenAI TTS only when a key is already
  configured -> browser. Kokoro-82M (Apache-2.0, 54 voices) measured
  RTF 1.75-2.86 on Dominic's 6-vCPU VPS (4.3s for a 1.5s clause) —
  far too slow for a live call, so it is an explicit pin only and
  is NOT in the auto chain at all.
* Filler phrases ("One moment." …) are pre-synthesised through the
  same TTS chain and cached (memory + data-dir disk), so the call
  UI can cover brain latency with instant audio.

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
import hashlib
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


class VoiceBusyError(Exception):
    """Local STT is mid-utterance; a partial should skip this tick
    instead of queueing behind (and delaying) the final pass."""


# Auto chains are KEYLESS (Dominic: everything free without
# keys): local whisper STT, Piper-first TTS (Edge fallback).
# NVIDIA/OpenAI legs
# remain explicit pins only and never join auto.
STT_AUTO_CHAIN = ["moonshine", "whisper"]
TTS_AUTO_CHAIN = ["piper", "edge"]

FILLER_PHRASES = (
    "One moment.",
    "Let me check.",
    "Working on it.",
    "Give me a second.",
    "Bear with me.",
)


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


def _nvidia_api_key() -> str:
    """Existing NVIDIA key (env, else the configured key pool).
    Server-side only; never serialised to the browser."""
    for name in ("NVIDIA_API_KEY", "NV_API_KEY"):
        env = os.environ.get(name, "").strip()
        if env:
            return env
    try:
        from .. import key_service
        return key_service.server_side_key("nvidia")
    except Exception:  # noqa: BLE001
        return ""


# NVCF hosted speech function IDs (build.nvidia.com, verified
# ACTIVE via /v2/nvcf/functions 2026-12-30). Settings can override
# if NVIDIA recreates a function.
NV_STT_FUNCTION = "2b940e91-a70e-4483-a958-d50408b96589"  # parakeet-tdt-0_6b
NV_TTS_FUNCTION = "877104f7-e885-42b9-8de8-f6e4c6303969"  # magpie-tts-multilingual
NV_STT_MODEL = "nvidia/parakeet-tdt-0.6b"
NV_TTS_MODEL = "nvidia/magpie-tts-multilingual"
NV_DEFAULT_VOICE = "Magpie-Multilingual.EN-US.Aria"

# Circuit breaker: leg -> monotonic time until which auto skips it.
_nv_down_until: dict[str, float] = {}


def _nv_down(leg: str) -> bool:
    return time.monotonic() < _nv_down_until.get(leg, 0.0)


def _nv_mark_down(leg: str) -> None:
    _nv_down_until[leg] = time.monotonic() + 600.0


def _nv_mark_up(leg: str) -> None:
    _nv_down_until.pop(leg, None)


def _nvidia_invocation(function_id: str) -> str:
    return f"https://{function_id}.invocation.api.nvcf.nvidia.com/v1"


# Short timeouts: a call must never wait on hosted speech. Warm
# NVCF answers a short clause/utterance well inside these; a cold
# or down worker (504 after ~62s upstream) is cut off here and the
# breaker then skips the leg in auto for 10 minutes.
NV_STT_TIMEOUT_S = 5.0
NV_TTS_TIMEOUT_S = 4.0
NV_FALLBACK_FUNCTIONS = {
    "parakeet-tdt-0.6b": NV_STT_FUNCTION,
    "parakeet-ctc-1_1b-asr": "1598d209-5e27-4d3c-8079-4751568b1081",
    "parakeet-ctc-1.1b-asr": "1598d209-5e27-4d3c-8079-4751568b1081",
    "magpie-tts-multilingual": NV_TTS_FUNCTION,
    "nemotron-asr-streaming": "bb0837de-8c7b-481f-9ec8-ef5663e9c1fa",
    "canary-1b-asr": "b0e8b4a5-217c-40b7-9b96-17d84e666317",
}
_nv_functions_cache: dict[str, Any] = {"at": 0.0, "by_name": {}}


def _nv_reset() -> None:
    """Test seam: clear breaker + function cache."""
    _nv_down_until.clear()
    _nv_functions_cache.update(at=0.0, by_name={})


async def _nvidia_function_id(model: str, key: str,
                              override: str = "") -> str:
    """Resolve a speech model to its NVCF function id.

    Settings override wins; else the NVCF functions API (cached
    6h, ACTIVE only, name ``ai-<slug>``); else the verified
    constants above. Resolution failure never blocks the call —
    the fallback id is used and the breaker guards latency."""
    if override:
        return override
    slug = model.rsplit("/", 1)[-1].strip().lower()
    now = time.monotonic()
    if now - _nv_functions_cache["at"] > 6 * 3600:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=3.0,
                                         trust_env=False) as client:
                resp = await client.get(
                    "https://api.nvcf.nvidia.com/v2/nvcf/functions",
                    headers={"Authorization": f"Bearer {key}"})
            if resp.status_code == 200:
                by_name = {}
                for fn in resp.json().get("functions") or []:
                    if fn.get("status") == "ACTIVE" and fn.get("id"):
                        by_name[str(fn.get("name") or "")] = str(fn["id"])
                _nv_functions_cache.update(at=now, by_name=by_name)
        except Exception:  # noqa: BLE001 — fall back to constants
            _nv_functions_cache["at"] = now - 6 * 3600 + 300
    by_name = _nv_functions_cache["by_name"]
    for name in (f"ai-{slug.replace('.', '_')}", slug,
                 f"ai-{slug}"):
        if name in by_name:
            return by_name[name]
    return NV_FALLBACK_FUNCTIONS.get(slug, "")


_nv_probe_at = 0.0
_nv_probing = False


def _nv_health_probe(settings: dict[str, str]) -> None:
    """Background health check so the breaker is already open
    before a call starts (status poll triggers it, max ~1/10min).
    Any HTTP answer <500 counts as up; timeout/504 marks down.
    Only with a plausible real key, so tests/fake keys never
    touch the network."""
    global _nv_probe_at, _nv_probing
    key = _nvidia_api_key()
    if len(key) < 30 or _nv_probing:
        return
    now = time.monotonic()
    if now - _nv_probe_at < 600:
        return
    if _nv_down("stt") and _nv_down("tts"):
        return
    _nv_probe_at = now
    _nv_probing = True

    async def _probe() -> None:
        global _nv_probing
        try:
            import httpx
            tts_id = await _nvidia_function_id(
                settings.get("atlas_nvidia_tts_model") or NV_TTS_MODEL,
                key, settings.get("atlas_nvidia_tts_function") or "")
            if tts_id and not _nv_down("tts"):
                try:
                    async with httpx.AsyncClient(
                            timeout=NV_TTS_TIMEOUT_S,
                            trust_env=False) as client:
                        resp = await client.get(
                            f"{_nvidia_invocation(tts_id)}"
                            "/audio/list_voices",
                            headers={"Authorization": f"Bearer {key}"})
                    (_nv_mark_up if resp.status_code < 500
                     else _nv_mark_down)("tts")
                except Exception:  # noqa: BLE001
                    _nv_mark_down("tts")
            stt_id = await _nvidia_function_id(
                settings.get("atlas_nvidia_stt_model") or NV_STT_MODEL,
                key, settings.get("atlas_nvidia_stt_function") or "")
            if stt_id and not _nv_down("stt"):
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1); wf.setsampwidth(2)
                    wf.setframerate(16000)
                    wf.writeframes(b"\0\0" * 4800)
                try:
                    async with httpx.AsyncClient(
                            timeout=NV_STT_TIMEOUT_S,
                            trust_env=False) as client:
                        resp = await client.post(
                            f"{_nvidia_invocation(stt_id)}"
                            "/audio/transcriptions",
                            headers={"Authorization": f"Bearer {key}"},
                            data={"language": settings.get(
                                "atlas_nvidia_stt_language") or "en-GB"},
                            files={"file": ("probe.wav", buf.getvalue(),
                                            "audio/wav")})
                    (_nv_mark_up if resp.status_code < 500
                     else _nv_mark_down)("stt")
                except Exception:  # noqa: BLE001
                    _nv_mark_down("stt")
        finally:
            _nv_probing = False

    threading.Thread(target=lambda: asyncio.run(_probe()),
                     name="atlas-nvidia-speech-probe",
                     daemon=True).start()


def _pcm16_wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
        wf.writeframes(pcm[:len(pcm) - (len(pcm) % 2)])
    return buf.getvalue()


def _to_wav16k(audio: bytes) -> bytes:
    """Parakeet wants 16-bit mono WAV/OGG/OPUS; the browser sends
    webm/opus or Safari mp4. Transcode via ffmpeg (already a host
    dependency for whisper decode); pass WAV through untouched."""
    if audio[:4] == b"RIFF":
        return audio
    import shutil
    import subprocess
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return audio
    try:
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-i", "pipe:0", "-ac", "1",
             "-ar", "16000", "-f", "wav", "pipe:1"],
            input=audio, capture_output=True, timeout=10)
    except Exception:  # noqa: BLE001
        return audio
    return proc.stdout if proc.returncode == 0 and proc.stdout else audio


def _nvidia_stt_configured(settings: dict[str, str]) -> bool:
    return bool(_nvidia_api_key())


def _nvidia_tts_configured(settings: dict[str, str]) -> bool:
    return bool(_nvidia_api_key())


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


def _stt_chain(provider: str) -> list[str]:
    # Unknown/legacy values (e.g. a stored "groq" from an earlier
    # build) fall back to auto rather than a dead leg.
    return {"auto": list(STT_AUTO_CHAIN), "nvidia": ["nvidia"],
            "moonshine": ["moonshine"], "whisper": ["whisper"],
            "openai": ["openai"], "browser": []}.get(
                provider, list(STT_AUTO_CHAIN))


def _tts_chain(provider: str) -> list[str]:
    return {"auto": list(TTS_AUTO_CHAIN), "nvidia": ["nvidia"],
            "edge": ["edge"],
            "piper": ["piper"], "kokoro": ["kokoro"],
            "openai": ["openai"], "browser": []}.get(
                provider, list(TTS_AUTO_CHAIN))


def _whisper_model_cached(model_name: str) -> bool:
    return (Path(_model_dir()) / (
        "models--Systran--faster-whisper-" + model_name)).exists()


def _int_setting(settings: dict[str, str], key: str, default: int,
                 lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(settings.get(key) or default)))
    except (TypeError, ValueError):
        return default


def status() -> dict[str, Any]:
    """What the voice legs can actually do right now (no network)."""
    settings = _settings()
    stt_provider = settings.get("atlas_stt_provider") or "auto"
    tts_provider = settings.get("atlas_voice_provider") or "auto"
    whisper = _has_module("faster_whisper")
    edge = _has_module("edge_tts")
    piper_path = _piper_voice_path(settings)
    piper = _has_module("piper") and bool(piper_path)
    kokoro = _has_module("kokoro_onnx") and bool(_kokoro_paths(settings))
    openai = bool(_api_key())
    stt_chain = _stt_chain(stt_provider)
    tts_chain = _tts_chain(tts_provider)
    nv_stt = _nvidia_stt_configured(settings)
    nv_tts = _nvidia_tts_configured(settings)
    stt_available = {"nvidia": nv_stt, "whisper": whisper,
                     "moonshine": _has_module("onnxruntime"),
                     "openai": openai}
    tts_available = {"nvidia": nv_tts, "edge": edge, "piper": piper,
                     "kokoro": kokoro, "openai": openai}
    stt_ready = next((p for p in stt_chain if stt_available.get(p)), "")
    # Warm the local fallback even when NVIDIA leads auto: if the
    # hosted leg fails mid-call, local must not pay model load then.
    if whisper and stt_provider in ("auto", "whisper"):
        warmup()
    tts_ready = next((p for p in tts_chain if tts_available.get(p)), "")
    model_name = settings.get("atlas_whisper_model") or "tiny.en"
    if tts_ready == "nvidia":
        tts_voice = (settings.get("atlas_nvidia_voice")
                         or settings.get("atlas_nvidia_tts_voice")
                         or NV_DEFAULT_VOICE)
    elif tts_ready == "kokoro":
        tts_voice = settings.get("atlas_kokoro_voice") or "bm_george"
    elif tts_ready == "piper":
        tts_voice = Path(piper_path).stem
    elif tts_ready == "openai":
        tts_voice = settings.get("atlas_tts_voice") or "alloy"
    else:
        tts_voice = settings.get("atlas_edge_voice") or "en-GB-RyanNeural"
    fillers = filler_status(settings)
    return {
        "configured": bool(stt_ready or tts_ready),
        "stt": {"provider": stt_provider, "ready": stt_ready,
                "chain": stt_chain,
                "model": ((settings.get("atlas_nvidia_stt_model") or NV_STT_MODEL)
                          if stt_ready == "nvidia" else model_name),
                "local": stt_ready in ("whisper", "moonshine"),
                "partial_supported": whisper and stt_provider != "browser",
                "model_cached": _whisper_model_cached(model_name),
                "warmed": _warm_state == "ready"
                          and _whisper_model_name == model_name,
                "warming": _warm_state == "warming",
                "beam_size": _int_setting(
                    settings, "atlas_whisper_beam_size", 1, 1, 5),
                "vad_min_silence_ms": _int_setting(
                    settings, "atlas_whisper_vad_min_silence_ms",
                    500, 100, 2000),
                "nvidia_configured": nv_stt,
                "nvidia_down": _nv_down("stt"),
                "nvidia_model":
                    settings.get("atlas_nvidia_stt_model") or NV_STT_MODEL,
                "fallback": "" if stt_ready else "browser",
                "guidance": ("" if stt_ready else
                             "add an NVIDIA key in Atlas, install "
                             "requirements-voice.txt (faster-whisper), "
                             "or configure an OpenAI key; otherwise "
                             "browser speech is used")},
        "tts": {"provider": tts_provider, "ready": tts_ready,
                "chain": tts_chain,
                "voice": tts_voice,
                "local": tts_ready in ("piper", "kokoro"),
                "nvidia_configured": nv_tts,
                "nvidia_down": _nv_down("tts"),
                "nvidia_model":
                    settings.get("atlas_nvidia_tts_model") or NV_TTS_MODEL,
                "kokoro_auto": False,
                "kokoro_available": kokoro,
                "filler_cached": fillers["cached"],
                "filler_total": fillers["total"],
                "fallback": "" if tts_ready else "browser",
                "guidance": ("" if tts_ready else
                             "add an NVIDIA key in Atlas, install "
                             "requirements-voice.txt (edge-tts/piper), "
                             "or configure an OpenAI key; otherwise "
                             "browser speech is used")},
    }


def configured() -> bool:
    return bool(status()["configured"])


# Warm state for the local STT model: cold | warming | ready | error.
_warm_state = "cold"
_warm_model = ""
_nv_probe_at = 0.0


def warmup(force: bool = False) -> dict[str, Any]:
    """Preload the whisper model in the background (first utterance
    otherwise pays ~3s of model load mid-call). Idempotent; safe to
    call on call-open / status. ``force`` (explicit warm endpoint)
    may download the model; the passive path never does."""
    global _warm_state, _warm_model, _nv_probe_at
    settings = _settings()
    # Resident Moonshine: first utterance must not pay model load.
    if _moon_sessions is None and _has_module("onnxruntime"):
        threading.Thread(target=lambda: _load_moonshine(),
                         name="atlas-moonshine-warmup",
                         daemon=True).start()
    # Background NVIDIA STT probe on call-open: if hosted speech is
    # down, the circuit opens before the first utterance instead of
    # adding its timeout to it. Throttled; silence WAV, no user audio.
    if (settings.get("atlas_stt_provider") or "auto") == "auto" \
            and _nvidia_stt_configured(settings) and not _nv_down("stt") \
            and time.monotonic() - _nv_probe_at > 600:
        _nv_probe_at = time.monotonic()
        def _probe() -> None:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wav:
                wav.setnchannels(1); wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(b"\x00\x00" * 8000)
            try:
                asyncio.run(_transcribe_nvidia(
                    buf.getvalue(), "probe.wav", "audio/wav", settings))
            except Exception:  # noqa: BLE001 — breaker already marked
                pass
        threading.Thread(target=_probe, name="atlas-nv-probe",
                         daemon=True).start()
    model_name = settings.get("atlas_whisper_model") or "tiny.en"
    if (settings.get("atlas_stt_provider") or "auto") in (
            "browser", "openai", "nvidia"):
        return {"state": "skipped", "model": model_name,
                "reason": "stt provider pinned away from local whisper"}
    if not _has_module("faster_whisper"):
        return {"state": "unavailable", "model": model_name,
                "reason": "faster-whisper not installed"}
    if _warm_state == "ready" and _whisper_model_name == model_name:
        return {"state": "ready", "model": model_name}
    if _warm_state == "warming" and _warm_model == model_name:
        return {"state": "warming", "model": model_name}
    # Only preload a model that is already on disk on the passive
    # path: status() must never trigger a 75MB+ download as a side
    # effect. First-ever transcription (or force / ATLAS_VOICE_WARMUP=1)
    # downloads it.
    if not _whisper_model_cached(model_name) and not force and \
            os.environ.get("ATLAS_VOICE_WARMUP", "").strip() != "1":
        return {"state": "cold", "model": model_name,
                "reason": "model not downloaded yet"}
    _warm_state, _warm_model = "warming", model_name

    def _load() -> None:
        global _warm_state
        try:
            _load_whisper(model_name)
            _warm_state = "ready"
        except Exception:  # noqa: BLE001 — first call retries + reports
            _warm_state = "error"

    threading.Thread(target=_load, name="atlas-voice-warmup",
                     daemon=True).start()
    return {"state": "warming", "model": model_name}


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


def _load_whisper_locked(name: str) -> Any:
    """Cached model singleton; caller holds ``_whisper_lock``.
    First call downloads weights (~75MB for tiny.en) into the
    Atlas data dir."""
    global _whisper_model, _whisper_model_name, _warm_state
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
    _warm_state = "ready"
    return _whisper_model


def _load_whisper(name: str) -> Any:
    with _whisper_lock:
        return _load_whisper_locked(name)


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


def _pcm16_samples(audio: bytes):
    """Raw PCM16LE 16kHz mono -> float32, no ffmpeg round-trip.
    This is the chunked/partial fast path: the client accumulates
    PCM (AudioWorklet) and posts the cumulative buffer."""
    import numpy as np
    usable = len(audio) - (len(audio) % 2)
    return np.frombuffer(audio[:usable], dtype="<i2").astype(
        np.float32) / 32768.0


# Moonshine tiny quantized: measured 2026-12-30 on Dominic's VPS,
# 356ms single-core for 5s British sample, perfect transcript,
# 27MB model, ~228MB RSS — 4x faster than faster-whisper tiny.en
# (1412ms, WER 0.154) and Parakeet TDT int8 (1442ms, 617MB, 1GB
# RSS). Keyless local STT lead; whisper stays fallback.
_moon_lock = threading.Lock()
_moon_sessions: Any = None


def _moonshine_dir() -> Path:
    return Path(_model_dir()) / "moonshine-tiny-quantized"


def _moonshine_ready() -> bool:
    d = _moonshine_dir()
    return all((d / f).is_file() for f in
               ("encoder_model.onnx", "decoder_model_merged.onnx",
                "tokenizer.json"))


def _moonshine_download() -> None:
    """Unauthenticated HF download (no key/account), ~29MB."""
    import httpx
    d = _moonshine_dir()
    d.mkdir(parents=True, exist_ok=True)
    base = ("https://huggingface.co/UsefulSensors/moonshine/resolve/"
            "main/onnx/merged/tiny/quantized/")
    for name in ("encoder_model.onnx", "decoder_model_merged.onnx"):
        if not (d / name).is_file():
            r = httpx.get(base + name, follow_redirects=True, timeout=120)
            r.raise_for_status()
            (d / name).write_bytes(r.content)
    if not (d / "tokenizer.json").is_file():
        r = httpx.get(
            "https://huggingface.co/UsefulSensors/moonshine/resolve/"
            "main/tokenizer.json", follow_redirects=True, timeout=60)
        r.raise_for_status()
        (d / "tokenizer.json").write_bytes(r.content)


def _load_moonshine():
    global _moon_sessions
    if _moon_sessions is not None:
        return _moon_sessions
    if not _moonshine_ready():
        _moonshine_download()
    import onnxruntime as ort
    from tokenizers import Tokenizer
    # Single-threaded measured fastest (ORT threading overhead).
    so = ort.SessionOptions()
    so.intra_op_num_threads = 1
    so.inter_op_num_threads = 1
    d = _moonshine_dir()
    enc = ort.InferenceSession(str(d / "encoder_model.onnx"),
                               sess_options=so)
    dec = ort.InferenceSession(str(d / "decoder_model_merged.onnx"),
                               sess_options=so)
    tok = Tokenizer.from_file(str(d / "tokenizer.json"))
    _moon_sessions = (enc, dec, tok)
    return _moon_sessions


def _transcribe_moonshine(audio: bytes, *, pcm16: bool = False,
                          partial: bool = False) -> str:
    """Vendored Moonshine generate loop (MIT, UsefulSensors);
    deps onnxruntime+numpy+tokenizers only."""
    import numpy as np
    samples = _pcm16_samples(audio) if pcm16 else _decode_audio(audio)
    if not hasattr(samples, "shape"):
        raise VoiceUpstreamError("could not decode audio for moonshine")
    if partial:
        if not _moon_lock.acquire(blocking=False):
            raise VoiceBusyError("local stt busy")
    else:
        _moon_lock.acquire()
    try:
        enc, dec, tok = _load_moonshine()
        audio_in = samples[None, :].astype(np.float32)
        mask = np.ones_like(audio_in, dtype=np.int64)
        enc_inputs = {"input_values": audio_in}
        if "attention_mask" in [i.name for i in enc.get_inputs()]:
            enc_inputs["attention_mask"] = mask
        hidden = enc.run(None, enc_inputs)[0]
        past = {f"past_key_values.{i}.{a}.{b}": np.zeros(
                    (0, 8, 1, 36), dtype=np.float32)
                for i in range(6) for a in ("decoder", "encoder")
                for b in ("key", "value")}
        dec_names = [i.name for i in dec.get_inputs()]
        tokens = [1]
        input_ids = [tokens]
        for step in range(192):
            use_cache = step > 0
            inputs = dict(input_ids=input_ids,
                          encoder_hidden_states=hidden,
                          use_cache_branch=[use_cache], **past)
            if "encoder_attention_mask" in dec_names:
                inputs["encoder_attention_mask"] = mask
            logits, *present = dec.run(None, inputs)
            nxt = int(np.argmax(logits[0, -1]))
            tokens.append(nxt)
            if nxt == 2:
                break
            input_ids = [[nxt]]
            for k, v in zip(past.keys(), present):
                if not use_cache or "decoder" in k:
                    past[k] = v
        return tok.decode(tokens).strip()
    finally:
        _moon_lock.release()


def _transcribe_local(audio: bytes, model_name: str, *,
                      partial: bool = False, pcm16: bool = False,
                      settings: dict[str, str] | None = None) -> str:
    settings = settings if settings is not None else _settings()
    decoded = _pcm16_samples(audio) if pcm16 else _decode_audio(audio)
    # Inference is not thread-safe per model instance in practice;
    # serialise utterances (one caller, short clips). A partial
    # never queues: if a final (or another partial) holds the model,
    # skip this tick so the final pass is never delayed by previews.
    if partial:
        if not _whisper_lock.acquire(blocking=False):
            raise VoiceBusyError("local stt busy")
    else:
        _whisper_lock.acquire()
    try:
        model = _load_whisper_locked(model_name)
        beam = 1 if partial else _int_setting(
            settings, "atlas_whisper_beam_size", 1, 1, 5)
        segments, _info = model.transcribe(
            decoded, language="en", beam_size=beam, best_of=1,
            vad_filter=True,
            vad_parameters={
                "threshold": 0.5,
                "min_silence_duration_ms": _int_setting(
                    settings, "atlas_whisper_vad_min_silence_ms",
                    500, 100, 2000),
                "speech_pad_ms": 200,
            },
            without_timestamps=True,
            condition_on_previous_text=False, temperature=0.0,
            hotwords=(settings.get("atlas_stt_hotwords") or None))
        return " ".join(seg.text.strip() for seg in segments).strip()
    finally:
        _whisper_lock.release()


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


async def _transcribe_nvidia(audio: bytes, filename: str,
                             content_type: str,
                             settings: dict[str, str]) -> dict[str, Any]:
    """NVIDIA Parakeet ASR via NVCF invocation HTTP.

    POST https://<function>.invocation.api.nvcf.nvidia.com/v1/
    audio/transcriptions (multipart file + language). Short
    timeout + circuit breaker: hosted speech was timing out
    2026-12-30, and a call must never wait on it."""
    key = _nvidia_api_key()
    if not key:
        raise VoiceNotConfigured("no NVIDIA key configured for voice")
    model = (settings.get("atlas_nvidia_stt_model") or NV_STT_MODEL).strip()
    function_id = await _nvidia_function_id(
        model, key, settings.get("atlas_nvidia_stt_function") or "")
    if not function_id:
        raise VoiceNotConfigured(f"no NVCF function for {model}")
    wav = await asyncio.to_thread(_to_wav16k, audio)
    import httpx
    try:
        async with httpx.AsyncClient(timeout=NV_STT_TIMEOUT_S,
                                     trust_env=False) as client:
            resp = await client.post(
                f"{_nvidia_invocation(function_id)}/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data={"language": settings.get("atlas_nvidia_stt_language")
                      or "en-GB"},
                files={"file": ("utterance.wav", wav, "audio/wav")})
    except Exception as exc:  # noqa: BLE001
        _nv_mark_down("stt")
        raise VoiceUpstreamError(
            f"nvidia transcription failed: {exc}") from None
    if resp.status_code >= 400:
        _nv_mark_down("stt")
        raise VoiceUpstreamError(
            f"nvidia transcription upstream returned {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        _nv_mark_down("stt")
        raise VoiceUpstreamError(
            "nvidia transcription upstream returned bad JSON") from None
    _nv_mark_up("stt")
    text = data.get("text") or data.get("transcript") or ""
    return {"text": str(text).strip(), "provider": "nvidia",
            "model": model}


# Last partial result, keyed by audio hash: a client ticking faster
# than speech changes re-posts near-identical buffers; identical
# bytes answer instantly instead of re-decoding.
_partial_cache: dict[str, str] = {}


async def transcribe(audio: bytes, filename: str = "audio.webm",
                     content_type: str = "audio/webm", *,
                     partial: bool = False,
                     audio_format: str = "auto") -> dict[str, Any]:
    """Utterance STT. Returns {text, provider, model, latency_ms,
    partial, final} (+ busy:true when a partial was skipped).

    ``partial=True`` is the chunked-preview path: local whisper
    only (never a hosted leg per tick), greedy beam, cumulative
    audio-so-far from the client — either a complete container
    (webm/wav) or raw PCM16LE 16kHz mono with
    ``audio_format="pcm16"``. MediaRecorder fragments after the
    first are NOT standalone-decodable, hence cumulative."""
    if not audio:
        raise VoiceUpstreamError("empty audio upload")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceUpstreamError("audio upload too large")
    pcm16 = audio_format == "pcm16" or content_type in (
        "audio/L16", "audio/pcm", "application/x-pcm16")
    settings = _settings()
    provider = settings.get("atlas_stt_provider") or "auto"
    # Partials never spend a hosted leg and never queue.
    chain = ["moonshine", "whisper"] if partial else _stt_chain(provider)
    if partial and provider == "browser":
        chain = []
    started = time.monotonic()
    model_name = settings.get("atlas_whisper_model") or "tiny.en"
    cache_key = ""
    if partial:
        cache_key = hashlib.sha256(
            model_name.encode() + b"\0" + audio).hexdigest()
        hit = _partial_cache.get(cache_key)
        if hit is not None:
            return {"text": hit, "provider": "whisper-local",
                    "model": model_name, "partial": True,
                    "final": False, "cached": True,
                    "latency_ms": round(
                        (time.monotonic() - started) * 1000)}
    errors: list[str] = []
    attempted = False
    for leg in chain:
        try:
            if leg == "nvidia":
                if pcm16:
                    errors.append("pcm16 audio needs local whisper")
                    continue
                if not _nvidia_stt_configured(settings):
                    errors.append("nvidia speech not configured")
                    continue
                if provider == "auto" and _nv_down("stt"):
                    errors.append("nvidia speech down (circuit open)")
                    continue
                attempted = True
                result = await _transcribe_nvidia(
                    audio, filename, content_type, settings)
                result.update(partial=False, final=True, latency_ms=round(
                    (time.monotonic() - started) * 1000))
                return result
            if leg == "moonshine":
                if not (_has_module("onnxruntime")
                        and _has_module("tokenizers")):
                    errors.append("moonshine deps not installed")
                    continue
                attempted = True
                text = await asyncio.to_thread(
                    _transcribe_moonshine, audio,
                    pcm16=pcm16, partial=partial)
                if partial:
                    _partial_cache.clear()
                    _partial_cache[cache_key] = text
                return {"text": text, "provider": "moonshine-local",
                        "model": "moonshine-tiny-quantized",
                        "partial": partial, "final": not partial,
                        "latency_ms": round(
                            (time.monotonic() - started) * 1000)}
            if leg == "whisper":
                if not _has_module("faster_whisper"):
                    errors.append("faster-whisper not installed")
                    continue
                attempted = True
                text = await asyncio.to_thread(
                    _transcribe_local, audio, model_name,
                    partial=partial, pcm16=pcm16, settings=settings)
                if partial:
                    _partial_cache.clear()
                    _partial_cache[cache_key] = text
                return {"text": text, "provider": "whisper-local",
                        "model": model_name,
                        "partial": partial, "final": not partial,
                        "latency_ms": round(
                            (time.monotonic() - started) * 1000)}
            if pcm16:
                # Hosted leg needs a container; raw PCM is local-only.
                errors.append("pcm16 audio needs local whisper")
                continue
            if not _api_key():
                errors.append("no OpenAI key configured for voice")
                continue
            attempted = True
            result = await _transcribe_openai(audio, filename, content_type)
            result.update(partial=False, final=True, latency_ms=round(
                (time.monotonic() - started) * 1000))
            return result
        except VoiceBusyError:
            return {"text": "", "provider": "whisper-local",
                    "model": model_name, "partial": True,
                    "final": False, "busy": True,
                    "latency_ms": round(
                        (time.monotonic() - started) * 1000)}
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


async def _tts_nvidia(text: str, speed: float,
                      settings: dict[str, str]) -> bytes:
    """NVIDIA Magpie TTS via NVCF invocation HTTP.

    POST .../v1/audio/synthesize (form text/language/voice).
    Returns WAV. Short timeout + circuit breaker as STT."""
    key = _nvidia_api_key()
    if not key:
        raise VoiceNotConfigured("no NVIDIA key configured for voice")
    model = (settings.get("atlas_nvidia_tts_model")
             or NV_TTS_MODEL).strip()
    function_id = await _nvidia_function_id(
        model, key, settings.get("atlas_nvidia_tts_function") or "")
    if not function_id:
        raise VoiceNotConfigured(f"no NVCF function for {model}")
    voice_name = (settings.get("atlas_nvidia_voice")
                  or settings.get("atlas_nvidia_tts_voice")
                  or NV_DEFAULT_VOICE).strip()
    import httpx
    try:
        async with httpx.AsyncClient(timeout=NV_TTS_TIMEOUT_S,
                                     trust_env=False) as client:
            resp = await client.post(
                f"{_nvidia_invocation(function_id)}/audio/synthesize",
                headers={"Authorization": f"Bearer {key}"},
                data={"text": text, "language": "en-US",
                      "voice": voice_name, "sample_rate_hz": "22050",
                      "encoding": "LINEAR_PCM"})
    except Exception as exc:  # noqa: BLE001
        _nv_mark_down("tts")
        raise VoiceUpstreamError(f"nvidia tts failed: {exc}") from None
    if resp.status_code >= 400:
        _nv_mark_down("tts")
        raise VoiceUpstreamError(
            f"nvidia tts upstream returned {resp.status_code}")
    if not resp.content:
        _nv_mark_down("tts")
        raise VoiceUpstreamError("nvidia tts returned no audio")
    _nv_mark_up("tts")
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
    # Auto = nvidia-if-configured -> edge -> piper ->
    # openai-if-configured. Kokoro is pin only (too slow on the
    # VPS to ever sit in the auto chain).
    chain = _tts_chain(provider)
    started = time.monotonic()
    errors: list[str] = []
    attempted = False
    for leg in chain:
        try:
            if leg == "nvidia":
                if not _nvidia_tts_configured(settings):
                    errors.append("nvidia speech not configured")
                    continue
                if provider == "auto" and _nv_down("tts"):
                    errors.append("nvidia speech down (circuit open)")
                    continue
                attempted = True
                audio = await _tts_nvidia(text, speed, settings)
                return audio, "audio/wav", "nvidia", round(
                    (time.monotonic() - started) * 1000)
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


# ---------------------------------------------------------------------------
# Filler audio: pre-synthesised, cached cover for brain latency
# ---------------------------------------------------------------------------
_filler_mem: dict[str, tuple[bytes, str, str]] = {}
_filler_lock = asyncio.Lock()
_filler_warming = False


def _filler_dir() -> Path:
    try:
        from ...config import DATA_DIR
        return Path(DATA_DIR) / "voice" / "filler"
    except Exception:  # noqa: BLE001
        return Path.home() / ".cache" / "atlas-voice" / "filler"


def _filler_key(text: str, settings: dict[str, str]) -> str:
    """Cache key over everything that changes how the phrase sounds,
    so a voice/speed/provider change regenerates instead of serving
    the old voice."""
    material = "\0".join([
        text,
        settings.get("atlas_voice_provider") or "auto",
        settings.get("atlas_edge_voice") or "",
        settings.get("atlas_piper_voice") or "",
        settings.get("atlas_kokoro_voice") or "",
        settings.get("atlas_kokoro_blend_voice") or "",
        settings.get("atlas_kokoro_blend_weight") or "",
        settings.get("atlas_tts_voice") or "",
        settings.get("atlas_nvidia_tts_model") or NV_TTS_MODEL,
        settings.get("atlas_nvidia_tts_voice") or "",
        settings.get("atlas_voice_speed") or "1",
    ])
    return hashlib.sha256(material.encode()).hexdigest()[:32]


def _filler_disk_lookup(key: str) -> tuple[bytes, str, str] | None:
    try:
        for path in sorted(_filler_dir().glob(key + "-*.*")):
            provider = path.stem.split("-", 1)[1]
            content_type = ("audio/wav" if path.suffix == ".wav"
                            else "audio/mpeg")
            data = path.read_bytes()
            if data:
                return data, content_type, provider
    except OSError:
        pass
    return None


def _filler_disk_store(key: str, audio: bytes, content_type: str,
                       provider: str) -> None:
    try:
        directory = _filler_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        ext = ".wav" if content_type == "audio/wav" else ".mp3"
        target = directory / f"{key}-{provider}{ext}"
        tmp = target.with_suffix(ext + ".tmp")
        tmp.write_bytes(audio)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except OSError:
        pass  # disk cache is an optimisation; memory cache still hit


def filler_status(settings: dict[str, str] | None = None) -> dict[str, Any]:
    settings = settings if settings is not None else _settings()
    cached = 0
    for phrase in FILLER_PHRASES:
        key = _filler_key(phrase, settings)
        if key in _filler_mem or any(
                _filler_dir().glob(key + "-*.*")):
            cached += 1
    return {"cached": cached, "total": len(FILLER_PHRASES),
            "warming": _filler_warming,
            "phrases": list(FILLER_PHRASES)}


async def filler_audio(index: int) -> tuple[bytes, str, str, bool]:
    """(audio, content_type, provider, cache_hit) for one filler.

    Synthesises through the normal TTS chain on first use, then
    serves from memory/disk — the point is zero synthesis latency
    at the moment the call needs covering."""
    if not 0 <= index < len(FILLER_PHRASES):
        raise VoiceUpstreamError("unknown filler index")
    text = FILLER_PHRASES[index]
    settings = _settings()
    key = _filler_key(text, settings)
    hit = _filler_mem.get(key) or _filler_disk_lookup(key)
    if hit:
        _filler_mem[key] = hit
        return hit[0], hit[1], hit[2], True
    async with _filler_lock:
        hit = _filler_mem.get(key) or _filler_disk_lookup(key)
        if hit:
            _filler_mem[key] = hit
            return hit[0], hit[1], hit[2], True
        audio, content_type, provider, _latency = await tts(text)
        _filler_mem[key] = (audio, content_type, provider)
        _filler_disk_store(key, audio, content_type, provider)
        return audio, content_type, provider, False


async def _warm_fillers() -> None:
    global _filler_warming
    try:
        for i in range(len(FILLER_PHRASES)):
            try:
                await filler_audio(i)
            except Exception:  # noqa: BLE001 — no TTS leg: stay uncached
                return
    finally:
        _filler_warming = False


def warm_fillers() -> dict[str, Any]:
    """Kick off background filler synthesis (call-open hook).
    Idempotent; returns immediately."""
    global _filler_warming
    status_now = filler_status()
    if status_now["cached"] >= status_now["total"]:
        return {**status_now, "warming": False}
    if _filler_warming:
        return {**status_now, "warming": True}
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return {**status_now, "warming": False}
    _filler_warming = True
    loop.create_task(_warm_fillers())
    return {**status_now, "warming": True}
