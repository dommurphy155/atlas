"""Feature-flagged client for the Rust voice sidecar, Python fallback.

Phase 1 of the selective Rust sidecar plan (``rust/README.md``). This
module is deliberately NOT wired into the live call path yet:
``voice.py`` does not import it, and the flag defaults off. When a
later checkpoint wires it in, the contract is:

* ``ATLAS_RUST_VOICE_SIDECAR=1`` enables the Rust path; anything else
  (including unset) is pure Python, exactly as today.
* Every Rust call is health-checked first. Flag off, sidecar down,
  timeout, malformed reply — all fall back to the Python reference
  implementation below, which returns identical core results
  (``frames`` / ``speech`` / ``mean_rms``); only ``via`` differs.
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
from dataclasses import dataclass

FLAG_ENV = "ATLAS_RUST_VOICE_SIDECAR"
ADDR_ENV = "ATLAS_RUST_VOICE_SIDECAR_ADDR"
DEFAULT_ADDR = ("127.0.0.1", 8799)
HEALTH_TIMEOUT_S = 0.3
AUDIO_TIMEOUT_S = 1.0
FRAME_SAMPLES = 320  # 20 ms at 16 kHz
SPEECH_RMS = 500.0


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
            sock.sendall(b"HEALTH\n")
            return sock.recv(64).startswith(b"OK atlas-voice-sidecar")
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
            sock.sendall(
                f"AUDIO {len(samples)}\n".encode()
                + struct.pack(f"<{len(samples)}h", *samples)
            )
            reply = sock.recv(256).decode("ascii", "strict").strip()
    except (OSError, UnicodeDecodeError, struct.error):
        return None
    # "AUDIO frames=F speech=S mean_rms=R" — anything else is a
    # fallback, never a guess.
    fields = {}
    parts = reply.split()
    if not parts or parts[0] != "AUDIO":
        return None
    for part in parts[1:]:
        key, sep, value = part.partition("=")
        if not sep:
            return None
        fields[key] = value
    try:
        return AudioSummary(
            frames=int(fields["frames"]),
            speech=int(fields["speech"]),
            mean_rms=float(fields["mean_rms"]),
            via="rust",
        )
    except (KeyError, ValueError):
        return None


def audio_summary(samples) -> AudioSummary:
    """Rust sidecar if flagged on and healthy, else identical Python."""
    if health():
        result = _rust_summary(samples)
        if result is not None:
            return result
    return python_summary(samples)
