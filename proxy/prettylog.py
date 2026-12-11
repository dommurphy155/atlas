"""prettylog — production-grade request lifecycle logging for the Atlas proxy.

PARALLEL IMPLEMENTATION (logging-only). Nothing here changes proxy, request,
provider, key-pool, retry, routing, or streaming behaviour. This module is
imported alongside proxy.logger until cutover; it never touches request state.

Architecture
------------
• Root-handler formatter replacement  — cleans up EVERY existing log line
  (short rid, no empty fields, coloured level) with zero call-site changes.
• RequestTrace — per-request lifecycle recorder (start → upstream → TTFT →
  chunks → usage → finish). Keyed by the full 16-hex rid; displays 6 hex chars.
• instrument_aiter() — transparent async-iterator wrapper that counts chunks /
  measures TTFT without altering yielded bytes, order, or timing semantics.
• keys_health() — compact/degraded key-pool rendering for the health loop.
• Thresholds via env: ATLAS_TTFT_GOOD_MS / _BAD_MS, ATLAS_TOTAL_GOOD_S /
  _BAD_S, ATLAS_TPS_GOOD / _TPS_BAD. Colour: ATLAS_LOG_COLOR=auto|always|never.

Concurrency: traces mutate only inside the running event loop; the registry
uses a threading.Lock because uvicorn workers / background tasks may touch it
from different tasks. Emission goes through the stdlib logging machinery
(single handler, GIL-protected queueing) — no extra threads, no blocking I/O
beyond what the existing stdout StreamHandler already does.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from collections.abc import AsyncIterator
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration (read once at import)
# ---------------------------------------------------------------------------
COLOR_MODE = os.environ.get("ATLAS_LOG_COLOR", "auto").strip().lower()
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

TTFT_GOOD_MS = float(os.environ.get("ATLAS_TTFT_GOOD_MS", 1500))
TTFT_BAD_MS = float(os.environ.get("ATLAS_TTFT_BAD_MS", 4000))
TOTAL_GOOD_S = float(os.environ.get("ATLAS_TOTAL_GOOD_S", 10))
TOTAL_BAD_S = float(os.environ.get("ATLAS_TOTAL_BAD_S", 30))
TPS_GOOD = float(os.environ.get("ATLAS_TPS_GOOD", 100))   # tokens/sec
TPS_BAD = float(os.environ.get("ATLAS_TPS_BAD", 30))

VERBOSE = os.environ.get("ATLAS_LOG_VERBOSE", "").strip().lower() in (
    "1", "true", "yes", "on",
)

# ---------------------------------------------------------------------------
# Colour palette — smart status colours (green=good, orange=medium, red=bad)
# plus per-field colours for the two-line request lifecycle.
# ---------------------------------------------------------------------------
def _use_color() -> bool:
    """Auto-detect ANSI colour support. Never raises; defaults to plain.

    Precedence (highest first):
      ATLAS_LOG_COLOR=always|never  (explicit config override)
      NO_COLOR (any value, incl. empty)          -> off
      CLICOLOR=0                                -> off
      FORCE_COLOR / CLICOLOR_FORCE (non-"0")    -> on
      TERM=dumb                                 -> off
      stdout is a TTY                           -> on
      JOURNAL_STREAM set (systemd)              -> on
      otherwise                                 -> off (files, pipes, CI)

    Windows console hosts without ANSI VT processing (cmd.exe, legacy
    conhost) are handled by colorama when present; if it is unavailable we
    still emit raw ANSI only when a TTY/force says so — callers can always
    force plain output with ATLAS_LOG_COLOR=never / NO_COLOR=1.
    """
    try:
        mode = (COLOR_MODE or "auto").strip().lower()
        if mode == "always":
            return True
        if mode == "never":
            return False
        if "NO_COLOR" in os.environ:
            return False
        if os.environ.get("CLICOLOR", "").strip() == "0":
            return False
        for var in ("FORCE_COLOR", "CLICOLOR_FORCE"):
            v = os.environ.get(var, "").strip()
            if v and v != "0":
                return True
        if os.environ.get("TERM", "").strip().lower() == "dumb":
            return False
        try:
            is_tty = bool(getattr(sys.stdout, "isatty", lambda: False)())
        except (OSError, ValueError):
            is_tty = False
        if is_tty:
            return True
        return bool(os.environ.get("JOURNAL_STREAM", "").strip())
    except Exception:
        return False


USE_COLOR = _use_color()

C_RESET = "\033[0m" if USE_COLOR else ""
C_DIM = "\033[2m" if USE_COLOR else ""
C_GREEN = "\033[38;5;82m" if USE_COLOR else ""       # bright-but-clean green
C_ORANGE = "\033[38;5;214m" if USE_COLOR else ""     # warm orange (medium)
C_RED = "\033[38;5;203m" if USE_COLOR else ""        # soft bright red
C_CYAN = "\033[38;5;45m" if USE_COLOR else ""
C_MAGENTA = "\033[38;5;168m" if USE_COLOR else ""    # ANTHROPIC tag / OUT tokens
C_WHITE = "\033[97m" if USE_COLOR else ""
C_GREY = "\033[38;5;245m" if USE_COLOR else ""
C_BLUE = C_CYAN
C_YELLOW = C_ORANGE

DOT_GOOD = f"{C_GREEN}●{C_RESET}"
DOT_WARN = f"{C_ORANGE}●{C_RESET}"
DOT_BAD = f"{C_RED}●{C_RESET}"
DOT_INFO = f"{C_BLUE}●{C_RESET}"

# ---------------------------------------------------------------------------
# Custom levels
# ---------------------------------------------------------------------------
SUCCESS = 25  # between INFO(20) and WARNING(30)
logging.addLevelName(SUCCESS, "SUCCESS")

# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------
def dur(seconds: float | None) -> str:
    """Human duration: 842ms / 7.34s / 12.47s."""
    if seconds is None:
        return "—"
    if seconds < 1.0:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 100:
        return f"{seconds:.2f}s"
    return f"{seconds:.1f}s"


def dur_ms(milliseconds: float | None) -> str:
    if milliseconds is None:
        return "—"
    return dur(milliseconds / 1000.0)


def tok(n: int | None) -> str:
    return f"{n:,}" if n is not None else "—"


def latency_class(ms: float) -> str:
    """GOOD / MEDIUM / BAD for a millisecond latency against TTFT thresholds."""
    if ms < TTFT_GOOD_MS:
        return "good"
    if ms < TTFT_BAD_MS:
        return "medium"
    return "bad"


def span_class(seconds: float) -> str:
    if seconds < TOTAL_GOOD_S:
        return "good"
    if seconds < TOTAL_BAD_S:
        return "medium"
    return "bad"


def tps_class(tps: float) -> str:
    if tps >= TPS_GOOD:
        return "good"
    if tps >= TPS_BAD:
        return "medium"
    return "bad"


_CLASS_MARK = {"good": ("✓", C_GREEN), "medium": ("⚠", C_ORANGE), "bad": ("✗", C_RED)}
_CLASS_DOT = {"good": DOT_GOOD, "medium": DOT_WARN, "bad": DOT_BAD}


def mark_for(cls: str) -> tuple[str, str]:
    return _CLASS_MARK.get(cls, ("·", ""))


def dot_for(cls: str) -> str:
    return _CLASS_DOT.get(cls, DOT_INFO)


def paint(cls: str, text: str) -> str:
    _, colour = _CLASS_MARK.get(cls, ("", ""))
    return f"{colour}{text}{C_RESET}" if colour else text


def status_mark(status: int) -> tuple[str, str]:
    """(glyph, colour-class) for an HTTP status.

    Smart colour semantics: 2xx = green/good, 3xx-4xx = orange/medium,
    5xx = red/bad. 429 (rate limit) is shown orange, not red.
    """
    if status < 200:
        return "·", "medium"
    if status < 300:
        return "✓", "good"
    if status < 400:
        return "↪", "medium"
    if status == 429:
        return "⚠", "medium"
    if status < 500:
        return "⚠", "medium"
    return "✗", "bad"


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# Broader escape sequences a hostile upstream/model/error string could
# smuggle into a log line: OSC (ESC]...BEL/ST), CSI non-SGR, single-char
# ESC sequences, and bare ESC. SGR-only stripping left all of these.
_ANSI_ANY_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC ... BEL or ESC\
    r"|\x1b\[[0-?]*[ -/]*[@-~]"          # CSI final-byte range
    r"|\x1b[@-Z\\-_]"                    # single-char ESC sequences
    r"|\x1b"
)
# C0/C1 controls except tab (kept), plus the Unicode line/paragraph
# separators and bidi/format controls that downstream log parsers and
# terminals treat as line breaks or display-order spoofs even though
# Python's str.splitlines()/split() mostly agree only on \n/\r:
#   U+2028 LINE SEPARATOR, U+2029 PARAGRAPH SEPARATOR, U+0085 NEL
#     (already in the C1 range), U+000B/U+000C (already in C0 range)
#   U+202A-U+202E bidi embeddings/overrides, U+2066-U+2069 isolates,
#   U+200E/U+200F LRM/RLM, U+061C ALM, U+FEFF BOM/ZWNBSP
# CR/LF become spaces so an embedded newline cannot forge a log line.
_CTRL_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f"
    r"؜‎‏  ‪-‮⁦-⁩﻿]"
)


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR sequences. Used for the plain-text file mirror."""
    return _ANSI_RE.sub("", text or "")


def sanitize_log_text(text: Any) -> str:
    """Make untrusted text safe to embed in a single log line.

    Strips every ANSI/OSC/CSI escape sequence and all C0/C1 control
    characters (tab excepted), collapses CR/LF to spaces, and removes
    Unicode line separators (U+2028/U+2029), bidi controls
    (U+202A-U+202E, U+2066-U+2069, U+200E/U+200F, U+061C) and U+FEFF —
    parsers/terminals that honour those can otherwise be tricked into
    splitting or reordering a forged line. Applied to
    model/error/phase/note fields and to whole record messages in both
    formatters, so upstream- or client-controlled strings cannot inject
    terminal escapes or forge log entries. prettylog's own colour codes
    are added *after* sanitization via _paint(), never through it.
    """
    s = "" if text is None else str(text)
    s = _ANSI_ANY_RE.sub("", s)
    s = _CTRL_RE.sub(" ", s)
    s = s.replace("\r", " ").replace("\n", " ")
    return s


def _paint(code: str, text: str) -> str:
    return f"{code}{text}{C_RESET}" if code else text


def _protocol_tag(provider: str) -> str:
    """Coloured OPENAI/ANTHROPIC protocol tag from the client endpoint."""
    p = (provider or "").strip().lower()
    if p in ("anthropic", "messages"):
        return _paint(C_MAGENTA, "ANTHROPIC")
    if p in ("openai", "chat/completions", "completions", "responses"):
        return _paint(C_GREEN, "OPENAI")
    return provider_tag(p)


def _status_color(status: int) -> str:
    if 200 <= status < 300:
        return C_GREEN
    if 300 <= status < 400:
        return C_CYAN
    if 400 <= status < 500:
        return C_ORANGE
    return C_RED


def compute_tps(
    output_tokens: int | None,
    total_seconds: float | None,
    ttft_seconds: float | None = None,
    *,
    stream: bool = False,
    complete: bool = True,
) -> float | None:
    """Generation throughput (tokens/sec), or None when it cannot be known.

    Streaming: tokens divided by generation time (total − TTFT).
    Non-streaming: tokens divided by total duration.
    Never divides by zero; never invents a value from missing usage;
    never reports throughput for an incomplete/interrupted stream.
    """
    try:
        if output_tokens is None or total_seconds is None:
            return None
        out = int(output_tokens)
        if out <= 0 or not complete:
            return None
        total = float(total_seconds)
        if total <= 0:
            return None
        if stream:
            if ttft_seconds is None:
                return None
            gen = total - float(ttft_seconds)
            if gen <= 1e-6:
                return None
            return out / gen
        return out / total
    except (TypeError, ValueError, OverflowError):
        return None


def extract_usage(data: Any) -> tuple[int | None, int | None, int | None]:
    """(prompt, completion, total) from an OpenAI or Anthropic usage dict.

    Handles both wire formats, cached-token sub-objects, and malformed
    shapes without raising. Missing values stay None — they are never
    silently converted to 0.
    """
    try:
        if not isinstance(data, dict):
            return (None, None, None)
        usage = data.get("usage")
        if not isinstance(usage, dict):
            # Anthropic message_start nests usage under `message`.
            msg = data.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                usage = msg["usage"]
            else:
                return (None, None, None)

        def _int(*names: str) -> int | None:
            for n in names:
                v = usage.get(n)
                if isinstance(v, bool):
                    continue
                if isinstance(v, int):
                    return v
                if isinstance(v, float) and v.is_integer():
                    return int(v)
            return None

        prompt = _int("prompt_tokens", "input_tokens")
        completion = _int("completion_tokens", "output_tokens")
        total = _int("total_tokens")
        if total is None and prompt is not None and completion is not None:
            total = prompt + completion
        return (prompt, completion, total)
    except Exception:
        return (None, None, None)


_PROVIDER_SHORT = {
    "openai": "OPENAI",
    "anthropic": "ANTHROPIC",
    "openrouter": "OPENAI",
    "nvidia": "OPENAI",
    "kilo": "KILO",
    "messages": "ANTHROPIC",
    "chat/completions": "OPENAI",
    "responses": "OPENAI",
}


def provider_tag(provider: str) -> str:
    return _PROVIDER_SHORT.get((provider or "").lower(), (provider or "?").upper())


def short_rid(rid: str) -> str:
    return (rid or "")[:6]


# ---------------------------------------------------------------------------
# Root formatter — cleans up ALL existing log output with no call-site edits
# ---------------------------------------------------------------------------
_RE_RID = re.compile(r"\breq=([0-9a-f]{6})[0-9a-f]{6,10}\b")
_RE_EMPTY_PAYLOAD_PATH = re.compile(r"\s*payload_path=(?=\s|$)")
# Redact API-key material that legacy call sites may embed (keypool retire logs).
_RE_KEY = re.compile(r"\b((?:hf|sk|sk-or-v1|github)[-_][A-Za-z0-9]{3})[A-Za-z0-9_-]{3,}\b")

_LEVEL_STYLE = {
    "DEBUG": (C_GREY, "DEBUG"),
    "INFO": ("", "INFO"),
    "SUCCESS": (C_GREEN, "SUCCESS"),
    "WARNING": (C_ORANGE, "WARN"),
    "ERROR": (C_RED, "ERROR"),
    "CRITICAL": (C_RED, "FATAL"),
}


class PrettyFormatter(logging.Formatter):
    """Compact terminal-first formatter.

    HH:MM:SS  LEVEL  message
      • level token padded to 7, coloured
      • req=<16hex> compacted to 6 hex
      • empty `payload_path=` fields removed
      • exceptions rendered as a short tail (full trace only at DEBUG)
    """

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, "%H:%M:%S")
        colour, label = _LEVEL_STYLE.get(record.levelname, ("", record.levelname))
        try:
            msg = record.getMessage()
        except Exception:
            msg = record.msg
        # Sanitize untrusted message text (upstream/client-controlled
        # fields reach here via `record.getMessage()`), then add our own
        # level/timestamp colours around it. Embedded CR/LF/ESC/C1 from
        # the message cannot forge lines or drive the terminal. Trace
        # lines carry prettylog's own SGR codes inside `msg`; those are
        # stripped here and the level colour still applies.
        msg = sanitize_log_text(msg)
        msg = _RE_KEY.sub(r"\1…", _RE_EMPTY_PAYLOAD_PATH.sub("", _RE_RID.sub(r"req=\1", msg)))
        lvl = f"{colour}{label:<7}{C_RESET}" if colour else f"{label:<7}"
        line = f"{C_DIM}{ts}{C_RESET}  {lvl} {msg}"
        if record.exc_info:
            if record.levelno >= logging.ERROR or LOG_LEVEL == "DEBUG":
                tail = self.formatException(record.exc_info).splitlines()[-3:]
                line += "\n" + "\n".join(f"{C_GREY}{sanitize_log_text(line_text)}{C_RESET}" for line_text in tail)
        return line


def attach(formatter_cls: type = PrettyFormatter) -> None:
    """Swap the formatter onto the existing root handler(s).

    Safe to call repeatedly. Does NOT add handlers or alter levels/routes —
    output destination stays exactly what proxy.logger already configured.
    """
    root = logging.getLogger()
    for h in root.handlers:
        h.setFormatter(formatter_cls())


# ---------------------------------------------------------------------------
# File mirror — tees every log line into a rotating plain-text file
# ---------------------------------------------------------------------------
LOG_FILE = Path(
    os.environ.get(
        "ATLAS_LOG_FILE",
        str(Path(__file__).resolve().parent / "logs" / "atlas-proxy.log"),
    )
)
LOG_FILE_MAX_BYTES = int(os.environ.get("ATLAS_LOG_FILE_MAX_BYTES", str(10 * 1024 * 1024)))
LOG_FILE_BACKUPS = int(os.environ.get("ATLAS_LOG_FILE_BACKUPS", "3"))


class _PlainFormatter(logging.Formatter):
    """ANSI-free twin of PrettyFormatter for file output.

    Strips any colour codes embedded in the message itself (request-trace
    lines are built with colour codes), so the file mirror stays clean
    ASCII even when the terminal handler is coloured.
    """

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, "%H:%M:%S")
        try:
            msg = record.getMessage()
        except Exception:
            msg = record.msg
        msg = sanitize_log_text(strip_ansi(msg))
        msg = _RE_KEY.sub(r"\1…", _RE_EMPTY_PAYLOAD_PATH.sub("", _RE_RID.sub(r"req=\1", msg)))
        level = {"SUCCESS": "SUCCESS", "WARNING": "WARN"}.get(record.levelname, record.levelname)
        line = f"{ts}  {level:<7} {msg}"
        if record.exc_info and (record.levelno >= logging.ERROR or LOG_LEVEL == "DEBUG"):
            tail = self.formatException(record.exc_info).splitlines()[-3:]
            line += "\n" + "\n".join(sanitize_log_text(line_text) for line_text in tail)
        return line


def mirror_file(path: Path | None = None) -> bool:
    """Attach a rotating plain-text file handler alongside stdout.

    Adds one destination; does not touch existing handlers, levels or routes.
    Safe to call repeatedly. Returns True when the handler is active.
    """
    target = Path(path) if path else LOG_FILE
    root = logging.getLogger()
    want = os.path.abspath(str(target))
    for h in root.handlers:
        if isinstance(h, RotatingFileHandler) and h.baseFilename == want:
            return True  # already mirroring to this file
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            target,
            maxBytes=LOG_FILE_MAX_BYTES,
            backupCount=LOG_FILE_BACKUPS,
            encoding="utf-8",
            errors="backslashreplace",
        )
        fh.setFormatter(_PlainFormatter())
        root.addHandler(fh)
        return True
    except OSError:
        return False  # unwritable path — journald still carries everything


# ---------------------------------------------------------------------------
# Request lifecycle tracing
# ---------------------------------------------------------------------------
class RequestTrace:
    """Per-request telemetry recorder. Purely observational.

    Emits exactly two lifecycle lines (see spec):
      ▶ <rid6>  ANTHROPIC  <model>
      ✓ <rid6>  200  1.42s  │ IN 1,240 │ OUT 386 │ TOTAL 1,626 │ 48 tok/s
    Failures keep the same one-line completion shape (✗/⚠ + status), with an
    appended error/phase suffix. Retries emit a single dim `↻ retry` line and
    never re-emit the start line. Internal TTFT/upstream timing is still
    recorded for tok/s computation but not printed, except at DEBUG/verbose
    or on error, where a compact detail suffix is appended.
    """

    __slots__ = (
        "rid", "provider", "model", "endpoint", "stream", "key_idx",
        "payload_path", "t_start", "t_sent", "t_upstream", "t_first_byte",
        "chunks", "bytes_out", "prompt_tokens", "completion_tokens",
        "total_tokens", "cached_tokens", "_finished", "_lock",
    )

    def __init__(self, rid: str) -> None:
        self.rid = rid
        self.provider = ""
        self.model = ""
        self.endpoint = ""
        self.stream = False
        self.key_idx: int | None = None
        self.payload_path = ""
        self.t_start = time.perf_counter()
        self.t_sent: float | None = None
        self.t_upstream: float | None = None
        self.t_first_byte: float | None = None
        self.chunks = 0
        self.bytes_out = 0
        self.prompt_tokens: int | None = None
        self.completion_tokens: int | None = None
        self.total_tokens: int | None = None
        self.cached_tokens: int | None = None
        self._finished = False
        self._lock = threading.Lock()

    # -- phases -------------------------------------------------------------
    def start(
        self,
        provider: str,
        model: Any,
        endpoint: str,
        stream: bool,
        payload_path: str = "",
    ) -> None:
        self.provider = provider or ""
        # Model strings come from the request/upstream: strip escapes
        # and controls before they are painted into the start line.
        self.model = sanitize_log_text(str(model)) if model is not None else "?"
        self.endpoint = endpoint or ""
        self.stream = bool(stream)
        self.payload_path = payload_path or ""
        try:
            msg = (
                f"{_paint(C_CYAN, '▶')} {_paint(C_WHITE, short_rid(self.rid))}  "
                f"{_protocol_tag(self.provider or self.endpoint)}  "
                f"{_paint(C_WHITE, self.model)}"
            )
            _emit(logging.INFO, msg)
        except Exception:
            pass  # logging must never break request handling

    def retry(self, attempt: int = 0, note: str = "") -> None:
        """One dim retry line. Does not finish the trace or re-emit start."""
        try:
            suffix = f"  {sanitize_log_text(note)[:80]}" if note else ""
            _emit(logging.INFO, f"{_paint(C_DIM, '↻')} {_paint(C_DIM, short_rid(self.rid))}  retry attempt={attempt}{suffix}")
        except Exception:
            pass

    def sent(self, key_idx: int | None = None) -> None:
        """Request bytes handed to the OS socket (start of upstream phase)."""
        with self._lock:
            if key_idx is not None:
                self.key_idx = key_idx
            if self.t_sent is None:
                self.t_sent = time.perf_counter()

    def upstream(self, key_idx: int, status: int) -> None:
        """Upstream accepted the request (response headers received)."""
        with self._lock:
            self.key_idx = key_idx
            # headers-in marks the end of the connect phase; keep the earlier
            # sent() timestamp when available so upstream_s measures transfer,
            # not just connection setup.
            if self.t_upstream is None:
                self.t_upstream = time.perf_counter()

    def observe_chunk(self, data: Any = b"") -> None:
        """Called per streamed frame/chunk. Never alters the chunk itself."""
        with self._lock:
            self.chunks += 1
            if isinstance(data, (bytes, bytearray)):
                self.bytes_out += len(data)
            if self.t_first_byte is None:
                self.t_first_byte = time.perf_counter()

    def usage(
        self,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        total_tokens: int | None = None,
        cached_tokens: int | None = None,
    ) -> None:
        try:
            with self._lock:
                # Keep the last non-None value per field; streaming usage
                # often arrives split across message_start / message_delta.
                if prompt_tokens is not None:
                    self.prompt_tokens = prompt_tokens
                if completion_tokens is not None:
                    self.completion_tokens = completion_tokens
                if total_tokens is not None:
                    self.total_tokens = total_tokens
                if cached_tokens is not None:
                    self.cached_tokens = cached_tokens
        except Exception:
            pass

    def observe_usage(self, data: Any) -> None:
        """Feed a decoded JSON payload (chunk/response) into usage tracking."""
        prompt, completion, total = extract_usage(data)
        cached: int | None = None
        try:
            if isinstance(data, dict):
                u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                details = u.get("prompt_tokens_details") if isinstance(u, dict) else None
                if isinstance(details, dict):
                    v = details.get("cached_tokens")
                    if isinstance(v, int) and not isinstance(v, bool):
                        cached = v
                cc = u.get("cache_read_input_tokens") if isinstance(u, dict) else None
                if isinstance(cc, int) and not isinstance(cc, bool):
                    cached = cc
        except Exception:
            cached = None
        if prompt is not None or completion is not None or total is not None or cached is not None:
            self.usage(prompt, completion, total, cached)

    @property
    def ttft_s(self) -> float | None:
        if self.t_first_byte is None:
            return None
        return self.t_first_byte - self.t_start

    @property
    def upstream_s(self) -> float | None:
        """Connect + transfer time: request-sent → last byte/first-token."""
        ref = self.t_first_byte or (time.perf_counter() if not self._finished else None)
        base = self.t_sent or self.t_upstream
        if ref is None or base is None:
            return None
        return ref - base

    @property
    def total_s(self) -> float:
        return time.perf_counter() - self.t_start

    # -- completion ----------------------------------------------------------
    def _completion_line(self, status: int, *, error: str = "", phase: str = "", complete: bool = True) -> tuple[str, int]:
        """Build the one-line completion entry. Returns (message, log_level)."""
        glyph, cls = status_mark(status)
        rid = short_rid(self.rid)
        total = self.total_s
        ttft = self.ttft_s
        tps = compute_tps(
            self.completion_tokens, total, ttft,
            stream=self.stream, complete=complete,
        )

        def _fmt(v: int | None) -> str:
            return tok(v) if v is not None else "—"

        in_tok = _fmt(self.prompt_tokens)
        out_tok_s = _fmt(self.completion_tokens)
        total_tok_s = _fmt(self.total_tokens)
        tps_s = f"{tps:.0f} tok/s" if tps is not None else "N/A"

        # Smart duration colour: green fast, orange slow, red very slow.
        dur_cls = span_class(total) if total is not None else "medium"
        dur_colour = {"good": C_GREEN, "medium": C_ORANGE, "bad": C_RED}.get(dur_cls, C_WHITE)

        line = (
            f"{_paint(_status_color(status), glyph)} {_paint(C_WHITE, rid)}  "
            f"{_paint(_status_color(status), str(status))}  "
            f"{_paint(dur_colour, dur(total))}  │ "
            f"{_paint(C_CYAN, 'IN')} {_paint(C_CYAN, in_tok)} │ "
            f"{_paint(C_MAGENTA, 'OUT')} {_paint(C_MAGENTA, out_tok_s)} │ "
            f"{_paint(C_WHITE, 'TOTAL')} {_paint(C_WHITE, total_tok_s)} │ "
            f"{_paint(C_GREEN if tps is not None else C_GREY, tps_s)}"
        )
        if self.cached_tokens:
            line += f"  │ {_paint(C_GREY, f'cached {tok(self.cached_tokens)}')}"
        if phase:
            line += f"  {_paint(C_GREY, sanitize_log_text(str(phase))[:40])}"
        if error:
            line += f"  {_paint(C_RED, sanitize_log_text(str(error))[:120])}"

        verbose_extra = ""
        if VERBOSE or LOG_LEVEL == "DEBUG":
            bits = []
            if ttft is not None:
                bits.append(f"ttft={dur(ttft)}")
            if self.stream and self.chunks:
                bits.append(f"chunks={self.chunks}")
            if self.stream and self.bytes_out:
                bits.append(f"bytes={tok(self.bytes_out)}")
            if bits:
                verbose_extra = "  " + " ".join(bits)
        line += verbose_extra

        if status >= 500 or error:
            level = logging.ERROR
        elif status >= 400:
            level = logging.WARNING
        elif status >= 300:
            level = logging.INFO
        else:
            level = SUCCESS
        return line, level

    def finish(
        self,
        status: int,
        *,
        error: str = "",
        phase: str = "",
    ) -> None:
        if self._finished:
            return
        with self._lock:
            self._finished = True
        try:
            line, level = self._completion_line(status, error=error, phase=phase, complete=True)
            _emit(level, line)
        except Exception:
            pass  # logging must never break request handling

    def fail(
        self,
        *,
        status: int,
        provider: str = "",
        model: str = "",
        phase: str,
        error: str,
    ) -> None:
        """One-line failure completion (same shape as finish, red/orange)."""
        if self._finished:
            return
        with self._lock:
            self._finished = True
        try:
            if provider:
                self.provider = provider
            if model:
                self.model = model
            line, _ = self._completion_line(status, error=error, phase=phase, complete=False)
            _emit(logging.ERROR, line)
        except Exception:
            pass  # logging must never break request handling

    def _usage_block(self, out_tok: int | None, tps: float | None, status_ok: bool) -> str:
        # Retained for backwards compatibility; finish() no longer expands.
        if self.prompt_tokens is None and self.completion_tokens is None and self.total_tokens is None:
            return "          usage     unavailable"
        lines = []
        if self.prompt_tokens is not None:
            lines.append(f"input       {tok(self.prompt_tokens)}")
        if self.completion_tokens is not None:
            lines.append(f"output      {tok(self.completion_tokens)}")
        if self.total_tokens is not None:
            lines.append(f"total       {tok(self.total_tokens)}")
        if tps is not None:
            lines.append(f"throughput  {tps:.0f} tok/s")
        return "TOKENS\n" + "\n".join(f"          {line_text}" for line_text in lines)


# Registry -------------------------------------------------------------------
_traces: dict[str, RequestTrace] = {}
_registry_lock = threading.Lock()


def observe_sse_frame(frame: Any, tr: RequestTrace) -> None:
    """Observe one raw SSE frame for counters, TTFT and usage. Never raises.

    Counts the frame, stamps first-byte time, and extracts any `usage`
    object embedded in the frame's JSON payload (OpenAI chunk usage and
    Anthropic message_start/message_delta usage alike). Malformed frames
    are ignored. The frame itself is never modified.
    """
    try:
        tr.observe_chunk(frame)
        if not isinstance(frame, (bytes, bytearray)):
            return
        text = bytes(frame).decode("utf-8", errors="ignore")
        for line in text.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                import json as _json

                data = _json.loads(payload)
            except Exception:
                continue
            if isinstance(data, dict):
                tr.observe_usage(data)
    except Exception:
        pass


def trace(rid: str) -> RequestTrace:
    """Get-or-create the trace for a request id (full 16-hex rid)."""
    with _registry_lock:
        t = _traces.get(rid)
        if t is None:
            t = RequestTrace(rid)
            # bound memory: keep at most the most recent 512 requests
            if len(_traces) > 512:
                for k in sorted(_traces)[: len(_traces) - 512]:
                    _traces.pop(k, None)
            _traces[rid] = t
        return t


def drop_trace(rid: str) -> None:
    with _registry_lock:
        _traces.pop(rid, None)


# ---------------------------------------------------------------------------
# Transparent stream instrumentation
# ---------------------------------------------------------------------------
async def instrument_aiter(
    source: AsyncIterator[bytes],
    tr: RequestTrace,
) -> AsyncIterator[bytes]:
    """Pass-through async iterator: counts frames and TTFT, yields untouched.

    Yield order, framing, back-pressure and error propagation are identical
    to iterating `source` directly — this wrapper adds observation only.
    """
    try:
        async for chunk in source:
            tr.observe_chunk(chunk)
            yield chunk
    finally:
        pass


# ---------------------------------------------------------------------------
# Key-pool health rendering
# ---------------------------------------------------------------------------
DEGRADED_RATIO = 0.9  # healthy/total below this ⇒ ⚠ DEGRADED


def keys_health(stats: dict[str, Any], *, logger: logging.Logger | None = None) -> None:
    if stats.get("keyless"):
        cooling = stats.get("cooling", 0)
        dot = DOT_WARN if cooling else DOT_GOOD
        _emit(
            logging.INFO,
            f"KEYLESS {dot} provider needs no API key "
            f"(cooling={cooling} inflight={stats.get('in_flight', 0)})",
        )
        return
    total = stats.get("total", 0)
    healthy = stats.get("healthy", 0)
    cooling = stats.get("cooling", 0)
    suspended = stats.get("suspended", 0)
    inflight = stats.get("in_flight", 0)

    ratio_ok = total == 0 or (healthy / total) >= DEGRADED_RATIO
    clean = ratio_ok and suspended == 0

    if clean:
        dot = DOT_GOOD if total and healthy == total else DOT_WARN
        _emit(
            logging.INFO,
            f"KEYS {dot} total={total} healthy={healthy} cooling={cooling}"
            f" suspended={suspended} inflight={inflight}",
        )
        return

    dot = DOT_WARN if healthy > 0 else DOT_BAD
    body = "\n".join([
        f"          total       {total}",
        f"          healthy     {healthy}  {'🟢' if ratio_ok else '🔴'}",
        f"          cooling     {cooling}",
        f"          suspended   {suspended}",
        f"          in-flight   {inflight}",
    ])
    _emit(logging.WARNING, f"KEYS ⚠ DEGRADED {dot}\n{body}")


# ---------------------------------------------------------------------------
# Internal emission
# ---------------------------------------------------------------------------
_req_logger = logging.getLogger("atlas.req")


def _emit(level: int, message: str) -> None:
    try:
        if _req_logger.isEnabledFor(level):
            _req_logger.log(level, message)
    except Exception:
        pass


__all__ = [
    "SUCCESS",
    "attach",
    "PrettyFormatter",
    "RequestTrace",
    "trace",
    "drop_trace",
    "instrument_aiter",
    "keys_health",
    "dur",
    "dur_ms",
    "tok",
    "latency_class",
    "span_class",
    "tps_class",
    "status_mark",
    "provider_tag",
    "short_rid",
    "strip_ansi",
    "sanitize_log_text",
    "compute_tps",
    "extract_usage",
    "observe_sse_frame",
    "C_RESET", "C_DIM", "C_GREEN", "C_ORANGE", "C_RED", "C_CYAN",
    "C_MAGENTA", "C_WHITE", "C_GREY", "USE_COLOR",
]
