"""Shadow-mode client for the Rust proxy SSE analyzer.

Phase 2 of the Rust plan (``rust/README.md``). The contract is stricter
than the voice sidecar's because this sits next to live client bytes:

* ``ATLAS_RUST_PROXY_SSE_SHADOW=1`` enables shadow comparison; anything
  else (including unset) is pure Python and no subprocess is spawned.
* Python is the reference implementation, built from the exact helpers
  the live streaming path already uses (``split_sse_frames``,
  ``_classify_sse_frame``, ``_is_content_sse_frame``,
  ``is_openai_done_frame``, ``extract_usage``, ``_estimate_tokens``).
* The served/output bytes are ALWAYS the Python input bytes, in every
  mode. Rust returns its copy of the bytes only so parity can be
  proven; a Rust byte is never served from this module, even when
  parity is proven and the flag is on. A future cutover needs its own
  checkpoint, its own flag, and recorded-traffic parity first.
* Flag on but binary missing/dead/slow/malformed/mismatched: the Rust
  result is discarded (``parity`` False/None) and Python stands.

Live wiring: ``proxy/streaming.py`` taps the raw upstream chunks
into :class:`LiveShadowTap` as they are read. The tap is inert when
the flag is off (no buffering, no task, no subprocess); when on, it
buffers a bounded copy and, once the stream ends, compares Rust
against Python in a bounded background task off the event loop.
The comparison result is only ever logged as metadata (counts,
lengths, field names -- never frame content, model/provider strings
or exception messages); it cannot alter, delay or replace a single
served byte, which always come from the Python streaming loop.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json as _json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .classify import _KIND_TO_STATUS, _classify_sse_frame, _is_content_sse_frame
from .logger import get_logger
from .prettylog import extract_usage
from .translation import split_sse_frames
from .translation_pkg.trim import _estimate_tokens
from .utils import is_openai_done_frame

FLAG_ENV = "ATLAS_RUST_PROXY_SSE_SHADOW"
BIN_ENV = "ATLAS_RUST_PROXY_SSE_BIN"
TIMEOUT_S = 2.0
MAX_TOTAL_BYTES = 16 * 1024 * 1024
# Live-tap bounds: a stream larger than the analyzer cap is skipped
# (buffer freed, metadata logged) rather than retained, and at most
# MAX_PENDING comparisons may be queued/running at once -- further
# streams are skipped, never queued without bound.
MAX_LIVE_BYTES = MAX_TOTAL_BYTES
MAX_PENDING = 2
_COALESCE_CHUNKS = 4096

log = get_logger(__name__)
_REPO = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class FrameAnalysis:
    route: str  # empty | error | done | content | other
    partial: bool
    error_kind: str
    error_status: int
    content: bool
    done: bool
    message_stop: bool
    malformed: bool
    estimated_tokens: int
    usage: tuple[int | None, int | None, int | None]
    provider: str
    model: str
    finish_reason: str
    frame_bytes: bytes


@dataclass(frozen=True)
class Analysis:
    frames: tuple[FrameAnalysis, ...]
    output: bytes

    @property
    def content_frames(self) -> int:
        return sum(1 for frame in self.frames if frame.content)

    @property
    def error_frames(self) -> int:
        return sum(1 for frame in self.frames if frame.error_kind)

    @property
    def done_frames(self) -> int:
        return sum(
            1 for frame in self.frames if frame.done and frame.frame_bytes.strip()
        )

    @property
    def estimated_tokens(self) -> int:
        return sum(frame.estimated_tokens for frame in self.frames)

    @property
    def last_usage(self) -> tuple[int | None, int | None, int | None]:
        last: tuple[int | None, int | None, int | None] = (None, None, None)
        for frame in self.frames:
            if frame.usage != (None, None, None):
                last = frame.usage
        return last


@dataclass(frozen=True)
class ShadowResult:
    # Always the Python bytes. There is intentionally no field that
    # could carry Rust bytes to a caller.
    output: bytes
    python: Analysis
    rust: Analysis | None
    parity: bool | None  # None = shadow not run (flag off / no binary)
    served_from: str = "python"


def enabled() -> bool:
    return os.environ.get(FLAG_ENV, "0") == "1"


def _binary() -> Path | None:
    override = os.environ.get(BIN_ENV, "")
    if override:
        path = Path(override)
        return path if path.is_file() and os.access(path, os.X_OK) else None
    for candidate in (
        _REPO / "rust" / "bin" / "atlas-proxy-sse",
        _REPO / "rust" / "target" / "release" / "atlas-proxy-sse",
        _REPO / "rust" / "target" / "debug" / "atlas-proxy-sse",
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _data_payload(frame: bytes) -> bytes | None:
    """Concatenated data: payload, mirroring _classify_sse_frame."""
    data_raw: bytes | None = None
    for line in frame.split(b"\n"):
        line = line.strip(b"\r")
        if line.startswith(b"data:"):
            piece = line[len(b"data:"):].strip()
            data_raw = piece if data_raw is None else data_raw + piece
    return data_raw


def _estimated_frame_tokens(obj: dict) -> int:
    total = 0

    def add(value: object) -> None:
        nonlocal total
        if isinstance(value, str):
            total += _estimate_tokens(value)

    delta = obj.get("delta")
    if isinstance(delta, dict):
        for key in ("text", "thinking", "partial_json"):
            add(delta.get(key))
    block = obj.get("content_block")
    if isinstance(block, dict):
        for key in ("text", "thinking", "name"):
            add(block.get(key))
    choices = obj.get("choices")
    if isinstance(choices, list):
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            choice_delta = choice.get("delta")
            if not isinstance(choice_delta, dict):
                continue
            for key in ("content", "reasoning_content", "reasoning"):
                add(choice_delta.get(key))
            tool_calls = choice_delta.get("tool_calls")
            if isinstance(tool_calls, list):
                for tool_call in tool_calls:
                    if not isinstance(tool_call, dict):
                        continue
                    function = tool_call.get("function")
                    if isinstance(function, dict):
                        add(function.get("name"))
                        add(function.get("arguments"))
    return total


def _analyze_frame(frame: bytes, partial: bool) -> FrameAnalysis:
    payload = _data_payload(frame)
    obj: dict | None = None
    malformed = False
    if payload and payload != b"[DONE]":
        try:
            parsed = _json.loads(payload)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            obj = parsed
        else:
            malformed = True
    error = _classify_sse_frame(frame)
    error_kind = error["kind"] if error else ""
    try:
        content = _is_content_sse_frame(frame)
    except Exception:
        # Non-object delta/content_block shapes raise AttributeError in
        # the live helper; shadow analysis is total and counts them as
        # non-content, matching the Rust port.
        content = False
    done = is_openai_done_frame(frame)
    if not frame.strip():
        route = "empty"
    elif error_kind:
        route = "error"
    elif done:
        route = "done"
    elif content:
        route = "content"
    else:
        route = "other"
    estimated = 0
    usage: tuple[int | None, int | None, int | None] = (None, None, None)
    provider = model = finish_reason = ""
    if obj is not None:
        estimated = _estimated_frame_tokens(obj)
        usage = extract_usage(obj)
        if isinstance(obj.get("model"), str):
            model = obj["model"]
        if isinstance(obj.get("provider"), str) and obj["provider"]:
            provider = obj["provider"]
        elif "/" in model:
            provider = model.split("/", 1)[0]
        if isinstance(obj.get("finish_reason"), str):
            finish_reason = obj["finish_reason"]
        elif isinstance(obj.get("delta"), dict) and isinstance(
            obj["delta"].get("stop_reason"), str
        ):
            finish_reason = obj["delta"]["stop_reason"]
        elif isinstance(obj.get("choices"), list):
            for choice in obj["choices"]:
                if isinstance(choice, dict) and isinstance(
                    choice.get("finish_reason"), str
                ):
                    finish_reason = choice["finish_reason"]
                    break
    return FrameAnalysis(
        route=route,
        partial=partial,
        error_kind=error_kind,
        error_status=_KIND_TO_STATUS.get(error_kind, 0),
        content=content,
        done=done,
        message_stop=b"message_stop" in frame,
        malformed=malformed,
        estimated_tokens=estimated,
        usage=usage,
        provider=provider,
        model=model,
        finish_reason=finish_reason,
        frame_bytes=frame,
    )


def python_analysis(chunks) -> Analysis:
    """Reference analysis of a chunked SSE stream. Pure, no I/O."""
    materialized = [bytes(chunk) for chunk in chunks]
    output = b"".join(materialized)
    frames, remainder = split_sse_frames(output)
    analyzed = [_analyze_frame(frame, False) for frame in frames]
    if remainder:
        analyzed.append(_analyze_frame(remainder, True))
    return Analysis(frames=tuple(analyzed), output=output)


def _decode_b64(field: str) -> bytes:
    if field == "-":
        return b""
    return base64.b64decode(field, validate=True)


def _parse_rust_reply(reply: bytes) -> Analysis | None:
    try:
        lines = reply.decode("ascii").splitlines()
    except UnicodeDecodeError:
        return None
    frames: dict[int, FrameAnalysis] = {}
    frame_bytes: dict[int, bytes] = {}
    summary: dict[str, str] | None = None
    output: bytes | None = None
    seen_end = False
    try:
        for line in lines:
            parts = line.split(" ")
            if parts[0] == "FRAME" and len(parts) == 17:
                index = int(parts[1])
                usage = tuple(
                    None if field == "-" else int(field) for field in parts[11:14]
                )
                frames[index] = FrameAnalysis(
                    route=parts[2],
                    partial=parts[3] == "1",
                    error_kind=_decode_b64(parts[4]).decode("utf-8"),
                    error_status=int(parts[5]),
                    content=parts[6] == "1",
                    done=parts[7] == "1",
                    message_stop=parts[8] == "1",
                    malformed=parts[9] == "1",
                    estimated_tokens=int(parts[10]),
                    usage=usage,  # type: ignore[arg-type]
                    provider=_decode_b64(parts[14]).decode("utf-8"),
                    model=_decode_b64(parts[15]).decode("utf-8"),
                    finish_reason=_decode_b64(parts[16]).decode("utf-8"),
                    frame_bytes=b"",  # filled from the BYTES line below
                )
            elif parts[0] == "BYTES" and len(parts) == 3:
                frame_bytes[int(parts[1])] = _decode_b64(parts[2])
            elif parts[0] == "SUMMARY":
                summary = dict(
                    field.split("=", 1) for field in parts[1:] if "=" in field
                )
            elif parts[0] == "OUTPUT" and len(parts) == 2:
                output = _decode_b64(parts[1])
            elif parts == ["END"]:
                seen_end = True
            else:
                return None
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    if not seen_end or summary is None or output is None:
        return None
    if sorted(frames) != list(range(len(frames))) or sorted(frame_bytes) != sorted(frames):
        return None
    completed = tuple(
        FrameAnalysis(
            **{
                **frames[index].__dict__,
                "frame_bytes": frame_bytes[index],
            }
        )
        for index in range(len(frames))
    )
    analysis = Analysis(frames=completed, output=output)
    # Cross-check the summary against the frames actually received; a
    # sidecar that cannot count its own frames is not trusted at all.
    def opt(value: int | None) -> str:
        return "-" if value is None else str(value)

    expected = {
        "frames": str(len(completed)),
        "content": str(analysis.content_frames),
        "errors": str(analysis.error_frames),
        "done": str(analysis.done_frames),
        "estimated_tokens": str(analysis.estimated_tokens),
        "prompt": opt(analysis.last_usage[0]),
        "completion": opt(analysis.last_usage[1]),
        "total": opt(analysis.last_usage[2]),
        "input_len": str(len(output)),
    }
    if summary != expected:
        return None
    return analysis


def _rust_analysis(chunks: list[bytes]) -> Analysis | None:
    binary = _binary()
    if binary is None:
        return None
    if sum(len(chunk) for chunk in chunks) > MAX_TOTAL_BYTES:
        return None
    request = bytearray(f"ANALYZE {len(chunks)}\n".encode())
    for chunk in chunks:
        request += f"{len(chunk)}\n".encode()
        request += chunk
    try:
        proc = subprocess.run(
            [str(binary)],
            input=bytes(request),
            capture_output=True,
            timeout=TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return _parse_rust_reply(proc.stdout)


def analyze_shadow(chunks) -> ShadowResult:
    """Analyze *chunks*, comparing Rust against Python in shadow mode.

    The returned ``output`` is always the Python bytes. ``parity`` is
    True only when the flag is on and the Rust analysis is identical
    to the Python reference, frame bytes and output bytes included.
    """
    materialized = [bytes(chunk) for chunk in chunks]
    reference = python_analysis(materialized)
    if not enabled():
        return ShadowResult(
            output=reference.output, python=reference, rust=None, parity=None
        )
    rust = _rust_analysis(materialized)
    if rust is None:
        return ShadowResult(
            output=reference.output, python=reference, rust=None, parity=False
        )
    return ShadowResult(
        output=reference.output,
        python=reference,
        rust=rust,
        parity=rust == reference,
    )


# ---------------------------------------------------------------------------
# Live shadow tap (wired into proxy/streaming.py)
# ---------------------------------------------------------------------------

_PENDING: set[asyncio.Task] = set()
_OUTCOMES = frozenset({"complete", "error", "cancelled", "interrupted"})


def pending_count() -> int:
    """Comparisons queued/running right now (ops + tests)."""
    return len(_PENDING)


def _diff_summary(python: Analysis, rust: Analysis) -> str:
    """Metadata-only description of a parity mismatch.

    Field *names*, frame indexes and lengths only -- never frame
    bytes, content, or provider/model/finish-reason strings.
    """
    fields: list[str] = []
    first = -1
    for index, (py_frame, rs_frame) in enumerate(
        zip(python.frames, rust.frames, strict=False)
    ):
        if py_frame == rs_frame:
            continue
        first = index
        for name in (
            "route", "partial", "error_kind", "error_status", "content",
            "done", "message_stop", "malformed", "estimated_tokens",
            "usage", "provider", "model", "finish_reason",
        ):
            if getattr(py_frame, name) != getattr(rs_frame, name):
                fields.append(name)
        if py_frame.frame_bytes != rs_frame.frame_bytes:
            fields.append(
                f"frame_bytes(len_py={len(py_frame.frame_bytes)},"
                f"len_rust={len(rs_frame.frame_bytes)})"
            )
        break
    if first < 0 and len(python.frames) != len(rust.frames):
        first = min(len(python.frames), len(rust.frames))
        fields.append("frame_count")
    if python.output != rust.output and not fields:
        fields.append("output")
    return (
        f"frames_py={len(python.frames)} frames_rust={len(rust.frames)} "
        f"bytes_py={len(python.output)} bytes_rust={len(rust.output)} "
        f"first_diff_frame={first} fields={','.join(fields) or 'none'}"
    )


def _compare_and_log(
    request_id: str, chunks: list[bytes], total_bytes: int,
    chunk_count: int, outcome: str,
) -> None:
    """Run one comparison (worker thread) and log metadata only."""
    try:
        result = analyze_shadow(chunks)
    except Exception as exc:  # noqa: BLE001 -- shadow must never raise
        # Type name only: exception messages can embed frame content.
        log.warning(
            "req=%s rust_sse_shadow parity=error outcome=%s bytes=%d "
            "chunks=%d error_type=%s",
            request_id, outcome, total_bytes, chunk_count,
            type(exc).__name__,
        )
        return
    reference = result.python
    if result.parity is None:
        log.debug(
            "req=%s rust_sse_shadow parity=skipped reason=flag_off "
            "outcome=%s bytes=%d chunks=%d",
            request_id, outcome, total_bytes, chunk_count,
        )
    elif result.parity:
        log.info(
            "req=%s rust_sse_shadow parity=ok outcome=%s bytes=%d "
            "chunks=%d frames=%d content=%d errors=%d done=%d "
            "estimated_tokens=%d",
            request_id, outcome, total_bytes, chunk_count,
            len(reference.frames), reference.content_frames,
            reference.error_frames, reference.done_frames,
            reference.estimated_tokens,
        )
    elif result.rust is None:
        log.warning(
            "req=%s rust_sse_shadow parity=unavailable outcome=%s "
            "bytes=%d chunks=%d frames=%d",
            request_id, outcome, total_bytes, chunk_count,
            len(reference.frames),
        )
    else:
        log.warning(
            "req=%s rust_sse_shadow parity=mismatch outcome=%s "
            "bytes=%d chunks=%d %s",
            request_id, outcome, total_bytes, chunk_count,
            _diff_summary(reference, result.rust),
        )


class LiveShadowTap:
    """Bounded tap on one live upstream stream, shadow-only.

    Flag off (the default, snapshotted at construction): ``feed`` is
    a no-op that retains nothing and ``finish`` schedules nothing, so
    the streaming loop behaves exactly as it did before the tap
    existed. Flag on: raw upstream chunks are copied into a buffer
    capped at ``MAX_LIVE_BYTES`` (overflow frees the buffer and the
    stream is skipped); ``finish`` hands the buffer to a background
    task -- at most ``MAX_PENDING`` at a time, extras skipped -- that
    runs the comparison in a worker thread and logs metadata only.
    Neither method ever raises into the streaming loop, and nothing
    here can influence the bytes the loop serves.
    """

    __slots__ = (
        "_request_id", "_enabled", "_chunks", "_total_bytes",
        "_chunk_count", "_overflow", "_finished",
    )

    def __init__(self, request_id: str) -> None:
        self._request_id = request_id
        self._enabled = enabled()
        self._chunks: list[bytes] = []
        self._total_bytes = 0
        self._chunk_count = 0
        self._overflow = False
        self._finished = False

    @property
    def active(self) -> bool:
        return self._enabled and not self._finished

    def feed(self, chunk: bytes) -> None:
        if not self._enabled or self._finished or self._overflow:
            return
        try:
            if not chunk:
                return
            self._total_bytes += len(chunk)
            self._chunk_count += 1
            if self._total_bytes > MAX_LIVE_BYTES:
                self._overflow = True
                self._chunks = []  # free the copy; stream is skipped
                return
            self._chunks.append(
                chunk if type(chunk) is bytes else bytes(chunk)
            )
            if len(self._chunks) >= _COALESCE_CHUNKS:
                # Bound list overhead on tiny-chunk streams. Chunk
                # boundaries are proven parity-irrelevant, so
                # coalescing loses nothing the comparison checks.
                self._chunks = [b"".join(self._chunks)]
        except Exception:  # noqa: BLE001 -- shadow must never raise
            self._enabled = False
            self._chunks = []

    def finish(self, outcome: str = "complete") -> None:
        """Schedule the comparison; safe from a generator finally."""
        if self._finished:
            return
        self._finished = True
        if not self._enabled:
            return
        if outcome not in _OUTCOMES:
            outcome = "interrupted"
        chunks, self._chunks = self._chunks, []
        try:
            if self._overflow:
                log.warning(
                    "req=%s rust_sse_shadow parity=skipped "
                    "reason=overflow outcome=%s bytes=%d cap=%d",
                    self._request_id, outcome, self._total_bytes,
                    MAX_LIVE_BYTES,
                )
                return
            if len(_PENDING) >= MAX_PENDING:
                log.warning(
                    "req=%s rust_sse_shadow parity=skipped "
                    "reason=busy outcome=%s bytes=%d chunks=%d "
                    "pending=%d",
                    self._request_id, outcome, self._total_bytes,
                    self._chunk_count, len(_PENDING),
                )
                return
            loop = asyncio.get_running_loop()
        except Exception as exc:  # noqa: BLE001 -- shadow never raises
            log.debug(
                "req=%s rust_sse_shadow parity=skipped "
                "reason=schedule_failed error_type=%s",
                self._request_id, type(exc).__name__,
            )
            return

        async def _run() -> None:
            await asyncio.to_thread(
                _compare_and_log, self._request_id, chunks,
                self._total_bytes, self._chunk_count, outcome,
            )

        try:
            task = loop.create_task(_run())
        except Exception as exc:  # noqa: BLE001 -- shadow never raises
            log.debug(
                "req=%s rust_sse_shadow parity=skipped "
                "reason=schedule_failed error_type=%s",
                self._request_id, type(exc).__name__,
            )
            return
        _PENDING.add(task)

        def _done(done: asyncio.Task) -> None:
            _PENDING.discard(done)
            if not done.cancelled() and done.exception() is not None:
                log.debug(
                    "req=%s rust_sse_shadow parity=error "
                    "error_type=%s",
                    self._request_id,
                    type(done.exception()).__name__,
                )

        task.add_done_callback(_done)
