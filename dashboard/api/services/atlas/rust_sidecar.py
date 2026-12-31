"""Feature-flagged client for the Rust voice sidecar, Python fallback.

Voice phase of the selective Rust sidecar plan (``rust/README.md``).
``voice.py`` delegates audio conditioning to :func:`condition_audio`
here, and :func:`audio_summary` exposes the sidecar's 48 kHz stereo
downmix / RMS / VAD summary. The contract is unchanged from the
standalone checkpoint:

* ``ATLAS_RUST_VOICE_SIDECAR=1`` enables the Rust path; anything else
  (including unset) is pure Python, exactly as before, and no socket
  is opened.
* Every Rust call is health-checked first. Flag off, sidecar down,
  timeout, malformed reply, non-finite or oversized conditioning
  input — all fall back to the Python reference implementation,
  which returns identical results (conditioning to float32 FFT
  rounding error; the summary fields exactly). Only the summary's
  ``via`` field differs, and conditioning returns the same float32
  1-D array shape either way.
* Rollback is flag off. No restart of anything else, no data format
  change, nothing persisted.

Sidecar address defaults to ``127.0.0.1:8799`` and can be overridden
with ``ATLAS_RUST_VOICE_SIDECAR_ADDR=host:port``. The env is read on
every call (not import time) so tests and operators can flip the flag
without reimporting.
"""
from __future__ import annotations

import math
import os
import socket
import struct
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

FLAG_ENV = "ATLAS_RUST_VOICE_SIDECAR"
ADDR_ENV = "ATLAS_RUST_VOICE_SIDECAR_ADDR"
DEFAULT_ADDR = ("127.0.0.1", 8799)
HEALTH_TIMEOUT_S = 0.3
AUDIO_TIMEOUT_S = 1.0
CONDITION_TIMEOUT_S = 2.0
FRAME_SAMPLES = 320  # 20 ms at 16 kHz
SPEECH_RMS = 500.0
PAD_SAMPLES = 4_000  # 250 ms at 16 kHz, each end (voice.py parity)
# 60 s of 16 kHz mono. Longer conditioning input stays on the Python
# reference; the sidecar rejects it too, so both sides agree.
MAX_CONDITION_SAMPLES = 16_000 * 60


@dataclass(frozen=True)
class AudioSummary:
    frames: int
    speech: int
    mean_rms: float
    via: str  # "rust" or "python" — observability only, not behaviour


def enabled() -> bool:
    return os.environ.get(FLAG_ENV, "0") == "1"


def _addr() -> tuple[str, int] | None:
    raw = os.environ.get(ADDR_ENV, "")
    if not raw:
        return DEFAULT_ADDR
    host, sep, port = raw.rpartition(":")
    if not sep or not host:
        return None
    try:
        return host, int(port)
    except ValueError:
        return None


def health() -> bool:
    """True only if the flag is on and the sidecar answers HEALTH."""
    if not enabled():
        return False
    addr = _addr()
    if addr is None:
        return False
    try:
        with socket.create_connection(addr, timeout=HEALTH_TIMEOUT_S) as sock:
            sock.settimeout(HEALTH_TIMEOUT_S)
            sock.sendall(b"HEALTH\n")
            reply = b""
            while b"\n" not in reply and len(reply) <= 64:
                chunk = sock.recv(64)
                if not chunk:
                    break
                reply += chunk
            return reply.startswith(b"OK atlas-voice-sidecar")
    except OSError:
        return False


def python_summary(samples) -> AudioSummary:
    """Reference implementation: 48 kHz stereo i16 -> 16 kHz mono.

    Takes every 3rd stereo frame, mono = floor((left+right)/2) —
    Python ``//`` floors, and the Rust side uses ``div_euclid`` to
    match on negative odd sums. RMS per 20 ms frame, speech = RMS
    above 500.
    """
    mono = [(samples[i] + samples[i + 1]) // 2
            for i in range(0, len(samples) - 1, 6)]
    frames = speech = 0
    acc = 0.0
    for j in range(0, len(mono), FRAME_SAMPLES):
        frame = mono[j:j + FRAME_SAMPLES]
        if not frame:
            continue
        rms = math.sqrt(sum(x * x for x in frame) / len(frame))
        acc += rms
        frames += 1
        speech += rms > SPEECH_RMS
    return AudioSummary(
        frames=frames,
        speech=speech,
        mean_rms=round(acc / frames, 1) if frames else 0.0,
        via="python",
    )


def _rust_summary(samples) -> AudioSummary | None:
    addr = _addr()
    if addr is None:
        return None
    try:
        with socket.create_connection(addr, timeout=AUDIO_TIMEOUT_S) as sock:
            sock.settimeout(AUDIO_TIMEOUT_S)
            sock.sendall(
                f"AUDIO {len(samples)}\n".encode()
                + struct.pack(f"<{len(samples)}h", *samples)
            )
            with sock.makefile("rb") as stream:
                raw = stream.readline(257)
            if len(raw) > 256 or not raw.endswith(b"\n"):
                return None
            reply = raw.decode("ascii", "strict").strip()
    except (OSError, UnicodeDecodeError, struct.error, TypeError):
        return None
    # "AUDIO frames=F speech=S mean_rms=R" — anything else is a
    # fallback, never a guess.
    fields = {}
    parts = reply.split()
    if not parts or parts[0] != "AUDIO":
        return None
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if not sep or key in fields:
            return None
        fields[key] = value
    if set(fields) != {"frames", "speech", "mean_rms"}:
        return None
    try:
        summary = AudioSummary(
            frames=int(fields["frames"]),
            speech=int(fields["speech"]),
            mean_rms=float(fields["mean_rms"]),
            via="rust",
        )
    except (KeyError, ValueError):
        return None
    if summary.frames < 0 or not 0 <= summary.speech <= summary.frames:
        return None
    if not math.isfinite(summary.mean_rms) or summary.mean_rms < 0:
        return None
    return summary


def audio_summary(samples) -> AudioSummary:
    """Rust sidecar if flagged on and healthy, else identical Python."""
    if health():
        result = _rust_summary(samples)
        if result is not None:
            return result
    return python_summary(samples)


def _rust_condition(samples: Any) -> Any | None:
    """Conditioned float32 array from the sidecar, or None to fall back.

    ``samples`` is the 16 kHz mono array ``voice.py`` would hand to
    its Python reference. Anything the Rust path cannot reproduce
    exactly enough — empty, oversized, complex/object dtype,
    non-finite after float32 conversion, NumPy missing — returns
    None before any socket is opened.
    """
    try:
        import numpy as np
    except ImportError:
        return None
    try:
        array = np.asarray(samples)
        if array.size == 0 or array.size > MAX_CONDITION_SAMPLES:
            return None
        if np.iscomplexobj(array) or array.dtype == object:
            return None
        flat = array.reshape(-1).astype("<f4", copy=False)
        if not bool(np.isfinite(flat).all()):
            return None
    except (TypeError, ValueError, MemoryError):
        return None

    if not health():
        return None
    addr = _addr()
    if addr is None:
        return None
    expected = int(flat.size) + 2 * PAD_SAMPLES
    try:
        with socket.create_connection(
                addr, timeout=CONDITION_TIMEOUT_S) as sock:
            sock.settimeout(CONDITION_TIMEOUT_S)
            sock.sendall(
                f"CONDITION {flat.size}\n".encode()
                + flat.tobytes(order="C"))
            with sock.makefile("rb") as stream:
                raw = stream.readline(129)
                if len(raw) > 128 or not raw.endswith(b"\n"):
                    return None
                parts = raw.decode("ascii", "strict").strip().split()
                if len(parts) != 2 or parts[0] != "CONDITION":
                    return None
                if int(parts[1]) != expected:
                    return None
                payload = b""
                while len(payload) < expected * 4:
                    chunk = stream.read(expected * 4 - len(payload))
                    if not chunk:
                        return None
                    payload += chunk
    except (OSError, UnicodeDecodeError, ValueError, MemoryError):
        return None
    try:
        output = np.frombuffer(payload, dtype="<f4").astype(
            np.float32, copy=True)
    except (TypeError, ValueError, MemoryError):
        return None
    if output.size != expected or not bool(np.isfinite(output).all()):
        return None
    return output


def condition_audio(samples: Any,
                    python_fallback: Callable[[Any], Any]) -> Any:
    """Condition via Rust if flagged on and healthy, else Python.

    ``python_fallback`` is ``voice.py``'s reference implementation,
    passed in so this module never imports ``voice.py`` (no cycle)
    and the fallback is literally the pre-Rust code path. Flag off
    calls it directly: no socket, no conversion, identical output.
    """
    if enabled():
        result = _rust_condition(samples)
        if result is not None:
            return result
    return python_fallback(samples)
