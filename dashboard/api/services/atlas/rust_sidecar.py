"""Client for the Rust voice sidecar (on by default), Python fallback.

Voice phase of the selective Rust sidecar plan (``rust/README.md``).
``voice.py`` delegates audio conditioning to :func:`condition_audio`
here, and :func:`audio_summary` exposes the sidecar's 48 kHz stereo
downmix / RMS / VAD summary. There is no enable flag: Rust is always
attempted directly (no per-call health probe; replies are strictly
validated), and the sidecar is self-healing — when the connection is
refused on the (loopback) address, the client spawns the installed binary
(``rust/bin/atlas-voice-sidecar``, else ``rust/target/release/``;
``ATLAS_RUST_VOICE_SIDECAR_BIN`` overrides) detached and waits briefly
for it to become healthy. Spawn attempts are rate-limited per
(address, binary) so a missing/broken binary cannot turn every voice
call into a spawn storm, and something already listening that is not
the sidecar is never spawned over.

Python is only the fallback: sidecar binary missing, spawn/health
failure, timeout, malformed reply, non-finite or oversized
conditioning input — all fall back to the Python reference
implementation, which returns identical results (conditioning to
float32 FFT rounding error; the summary fields exactly). Only the
summary's ``via`` field differs, and conditioning returns the same
float32 1-D array shape either way.

Sidecar address defaults to ``127.0.0.1:8799`` and can be overridden
with ``ATLAS_RUST_VOICE_SIDECAR_ADDR=host:port``. A non-loopback
override is used as-is and never auto-spawned (it is somebody else's
sidecar to run). The env is read on every call.
"""
from __future__ import annotations

import array
import math
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ADDR_ENV = "ATLAS_RUST_VOICE_SIDECAR_ADDR"
BIN_ENV = "ATLAS_RUST_VOICE_SIDECAR_BIN"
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


def _binary() -> Path:
    override = os.environ.get(BIN_ENV, "")
    if override:
        return Path(override)
    # dashboard/api/services/atlas/rust_sidecar.py -> repo is parents[4].
    repo = Path(__file__).resolve().parents[4]
    name = ("atlas-voice-sidecar.exe" if os.name == "nt"
            else "atlas-voice-sidecar")
    installed = repo / "rust" / "bin" / name
    if installed.is_file():
        return installed
    built = repo / "rust" / "target" / "release" / name
    return built if built.is_file() else installed


def _probe(addr: tuple[str, int]) -> str:
    """``ok`` (sidecar healthy), ``refused`` (nothing listening — safe
    to auto-spawn), or ``bad`` (something else / unreachable — never
    spawn over it, just fall back)."""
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
            return "ok" if reply.startswith(
                b"OK atlas-voice-sidecar") else "bad"
    except ConnectionRefusedError:
        return "refused"
    except OSError:
        return "bad"


def health() -> bool:
    """True only if the sidecar answers HEALTH. Pure probe: this never
    spawns anything (auto-spawn happens on the audio paths)."""
    addr = _addr()
    return addr is not None and _probe(addr) == "ok"


# Auto-spawn state. One detached child per process at most; failed
# attempts are rate-limited per (addr, binary) so a missing/broken
# binary costs one spawn attempt per cooldown, not one per voice call.
_SPAWN_LOCK = threading.Lock()
_SPAWN_COOLDOWN_S = 30.0
_SPAWN_WAIT_S = 1.0
_spawned: subprocess.Popen | None = None
_last_spawn_attempt: dict[tuple[str, int, str], float] = {}


def _ensure_sidecar() -> bool:
    """Healthy sidecar available, auto-spawning it if nothing listens.

    Only loopback addresses are spawned (a remote override is the
    operator's sidecar to run). Returns False to fall back to Python.
    """
    addr = _addr()
    if addr is None:
        return False
    state = _probe(addr)
    if state == "ok":
        return True
    if state != "refused" or addr[0] not in ("127.0.0.1", "localhost", "::1"):
        return False
    binary = _binary()
    key = (addr[0], addr[1], str(binary))
    with _SPAWN_LOCK:
        # Re-probe under the lock: a concurrent caller may have just
        # spawned (or be spawning) the sidecar for us.
        if _probe(addr) == "ok":
            return True
        now = time.monotonic()
        if now - _last_spawn_attempt.get(key, -_SPAWN_COOLDOWN_S) \
                < _SPAWN_COOLDOWN_S:
            return False
        _last_spawn_attempt[key] = now
        global _spawned
        if _spawned is not None and _spawned.poll() is None:
            proc = _spawned  # already starting; just wait below
        else:
            bind = (f"[{addr[0]}]:{addr[1]}" if ":" in addr[0]
                    else f"{addr[0]}:{addr[1]}")
            try:
                proc = subprocess.Popen(
                    [str(binary), bind],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError:
                return False  # binary missing/not executable
            _spawned = proc
        deadline = time.monotonic() + _SPAWN_WAIT_S
        while time.monotonic() < deadline:
            if _probe(addr) == "ok":
                return True
            if proc.poll() is not None:
                return False  # exited (bad binary / bind race lost)
            time.sleep(0.01)
        return _probe(addr) == "ok"


def shutdown_spawned() -> None:
    """Terminate the sidecar this process auto-spawned, if any (tests
    and clean shutdown; a sidecar we merely found is left alone)."""
    global _spawned
    with _SPAWN_LOCK:
        proc, _spawned = _spawned, None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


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


class _SidecarRefused(Exception):
    """Nothing listening: caller may auto-spawn and retry once."""


def _pack_i16(samples) -> bytes:
    packed = array.array("h", samples)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed.tobytes()


def _rust_summary_once(samples) -> AudioSummary | None:
    addr = _addr()
    if addr is None:
        return None
    try:
        payload = _pack_i16(samples)
    except (TypeError, ValueError, OverflowError):
        return None
    try:
        with socket.create_connection(addr, timeout=AUDIO_TIMEOUT_S) as sock:
            sock.settimeout(AUDIO_TIMEOUT_S)
            sock.sendall(f"AUDIO {len(samples)}\n".encode() + payload)
            with sock.makefile("rb") as stream:
                raw = stream.readline(257)
            if len(raw) > 256 or not raw.endswith(b"\n"):
                return None
            reply = raw.decode("ascii", "strict").strip()
    except ConnectionRefusedError:
        raise _SidecarRefused from None
    except (OSError, UnicodeDecodeError, TypeError):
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


def _with_auto_spawn(attempt):
    """Run ``attempt``; on connection-refused, auto-spawn + retry once."""
    try:
        return attempt()
    except _SidecarRefused:
        if not _ensure_sidecar():
            return None
    try:
        return attempt()
    except _SidecarRefused:
        return None


def audio_summary(samples) -> AudioSummary:
    """Rust sidecar (auto-started if needed), else identical Python."""
    result = _with_auto_spawn(lambda: _rust_summary_once(samples))
    return result if result is not None else python_summary(samples)


def _rust_condition_once(samples: Any) -> Any | None:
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
    except ConnectionRefusedError:
        raise _SidecarRefused from None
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
    """Condition via Rust (auto-started if needed), else Python.

    ``python_fallback`` is ``voice.py``'s reference implementation,
    passed in so this module never imports ``voice.py`` (no cycle)
    and the fallback is literally the pre-Rust code path. It runs
    only when the sidecar is missing/failing or declines the input.
    """
    result = _with_auto_spawn(lambda: _rust_condition_once(samples))
    if result is not None:
        return result
    return python_fallback(samples)
