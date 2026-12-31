"""Log service — parses the proxy's own log into request records.

The proxy writes human-readable structured lines. This module is the ONLY
place that turns them into data the dashboard shows. It never returns raw
request/response bodies and redacts anything key-shaped.

Line shapes it understands (from proxy/prettylog.py + routes.py):

    11:57:05  INFO    req=fb34f0 payload_saved /tmp/... (328645 bytes)
    11:57:05  INFO    ▶ fb34f0 OPENAI baidu/ernie-5.5:free provider=openrouter STREAM
    (OPENAI/ANTHROPIC is the client wire format, NOT the provider — the
    provider= field carries the real upstream; older lines lack it and
    parse with provider="" rather than lying about the format.)
    11:57:07  INFO    req=fb34f0 key_idx=24 status=200 stream=1
    11:57:07  SUCCESS ✓ fb34f0 200 OPENAI/baidu/ernie-5.5:free
    11:37:55  WARNING req=2b9ecc key_idx=23 upstream rejected status=429 stream=1
    11:38:31  ERROR   ✗ REQ 36edb7
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any

from ..config import PROXY_LOG

# ---------------------------------------------------------------------------
# Redaction — secrets must never reach the browser or this process's memory
# longer than a line parse.
# ---------------------------------------------------------------------------
_SECRET_PATTERNS = (
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"nvapi-[A-Za-z0-9_\-]{8,}"),
    # Header/JSON forms: Authorization: Bearer <tok>, "api_key": "<tok>".
    # The optional quote + optional Bearer word matter: without them the
    # match stopped at the word Bearer and left the token itself behind.
    re.compile(r"(?i)(authorization|api[_-]?key)\s*[\x22\x27]?\s*[:=]\s*[\x22\x27]?(?:bearer\s+)?[^\s\x22\x27,}]+"),
    # Bare bearer token with no header name / colon at all.
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-~+/=]{8,}"),
)


def redact(text: str) -> str:
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub("«redacted»", out)
    return out


# Upstream error bodies are the one place real prompt content lands in the log.
# The UI only ever needs the shape of the failure, so keep the error type and
# message and drop the rest — provider raw fields have carried full prompts.
_ERROR_KEEP = re.compile(r'"type"\s*:\s*"[^"]*"|"message"\s*:\s*"[^"]*"')


def summarize_error_body(body: str, limit: int = 300) -> str:
    """Reduce an upstream error body to its type/message, discarding the rest."""
    kept = " ".join(m.group(0) for m in _ERROR_KEEP.finditer(body))
    return redact(kept or "«body omitted»")[:limit]


# ---------------------------------------------------------------------------
# Line parsing
# ---------------------------------------------------------------------------
_TS = r"(\d{2}):(\d{2}):(\d{2})"
RE_START = re.compile(rf"^{_TS}\s+\w+\s+▶\s+([0-9a-f]{{4,12}})\s+(\S+)\s+(\S+)(?:\s+(\S+))?")
RE_KEYREQ = re.compile(rf"^{_TS}\s+\w+\s+req=([0-9a-f]{{4,12}})\s+key_idx=(\d+)\s+status=(\d+)")
RE_DONE = re.compile(rf"^{_TS}\s+(\w+)\s+[✓✗⚠]\s+(?:REQ\s+)?([0-9a-f]{{4,12}})(?:\s+(\d+))?\s*(\S*)")
RE_WARNREQ = re.compile(
    rf"^{_TS}\s+\w+\s+req=([0-9a-f]{{4,12}})\s+key_idx=(\d+)\s+(.+)"
)
RE_STATUS = re.compile(r"status=(\d{3})")
RE_ERRBODY = re.compile(rf"^{_TS}\s+\w+\s+req=([0-9a-f]{{4,12}})\s+upstream_error_body\s+status=(\d+)\s+body=(.*)$")
RE_GENERIC = re.compile(rf"^{_TS}\s+(\w+)\s+(.*)$")
RE_PROVIDER = re.compile(r"\bprovider=([A-Za-z0-9_.-]+)")
# Wire-format tags prettylog paints instead of the real provider.
_FORMAT_TAGS = {"OPENAI", "ANTHROPIC", "KILO"}
_LEVEL_ALIASES = {"WARN": "WARNING", "FATAL": "ERROR", "CRITICAL": "ERROR"}


def normalize_level(level: str, msg: str = "") -> str:
    """Canonical level for display/filtering.

    The file formatter writes WARN/FATAL while the UI filters on
    WARNING/ERROR, and several terminal failures are logged at INFO/WARN
    (upstream_error_body, status=400 validation, ✗ completion at WARN).
    Filtering ERROR therefore showed 0 lines while failures sat in INFO.
    Upgrade by content: a 4xx/5xx status, an error body, or a ✗ mark is
    an ERROR whatever the call site claimed; retryable rejections stay
    WARNING so a 429-then-success does not read as a failure.
    """
    lvl = _LEVEL_ALIASES.get((level or "").upper(), (level or "").upper())
    if lvl in ("ERROR", "SUCCESS"):
        return lvl
    m = RE_STATUS.search(msg) or re.search(r"[✗⚠]\s+(?:REQ\s+)?[0-9a-f]{4,12}\s+(\d{3})", msg)
    status = int(m.group(1)) if m else None
    if "upstream_error_body" in msg or "✗" in msg:
        return "ERROR"
    if status is not None and status >= 400:
        if status in (408, 429) or "retry" in msg.lower():
            return "WARNING"
        return "ERROR"
    if "upstream rejected" in msg or "all keys unhealthy" in msg:
        return "WARNING" if lvl == "INFO" else lvl
    return lvl or "INFO"


def derived_state(rec: dict[str, Any], now: float | None = None) -> str:
    """Display state: an OPEN record that already carries a terminal
    failure (4xx/5xx status or error detail, no completion line ever
    arrived) IS failed — the failed filter used to hide exactly the 400
    the user was hunting. Long-open with no outcome is stalled."""
    state = rec.get("state") or "open"
    if state != "open":
        return state
    status = rec.get("status")
    if rec.get("ok") is False or (isinstance(status, int) and status >= 400
                                  and status not in (408, 429)):
        return "failed"
    stamp = time.time() if now is None else now
    if stamp - float(rec.get("ts") or stamp) > 900:
        return "stalled"
    return state


def _secs(h: str, m: str, s: str) -> int:
    return int(h) * 3600 + int(m) * 60 + int(s)


def _wallclock(secs: int) -> float:
    """Today's epoch for a HH:MM:SS, rolling back a day if we crossed midnight."""
    now = time.localtime()
    base = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))
    ts = base + secs
    if ts > time.time() + 60:  # log line from "the future" = yesterday
        ts -= 86400
    return ts


_RE_COLLAPSE_STATUS = re.compile(r"status=(\d{3})")
_RE_COLLAPSE_REQ = re.compile(r"req=[0-9a-f]{4,12}")
_RE_COLLAPSE_HEX = re.compile(r"\b[0-9a-f]{8,}\b")


def _collapse_key(msg: str) -> str:
    """Spam identity: numbers and request ids vary per repeat; the
    status code and wording are the event."""
    statuses = _RE_COLLAPSE_STATUS.findall(msg)
    key = _RE_COLLAPSE_REQ.sub("req=#", msg)
    key = _RE_COLLAPSE_HEX.sub("#", key)
    key = re.sub(r"\d+", "#", key)
    return key + "|" + ",".join(statuses)


class RequestRecord(dict):
    """A single upstream request, assembled from several log lines."""


def parse_line(line: str) -> dict[str, Any] | None:
    """Return a partial record contribution, or None for uninteresting lines."""
    line = line.rstrip("\n")
    if not line.strip():
        return None

    m = RE_START.match(line)
    if m:
        tag = m.group(5)
        prov = RE_PROVIDER.search(line)
        return {
            "kind": "start",
            "ts": _wallclock(_secs(m.group(1), m.group(2), m.group(3))),
            "id": m.group(4),
            # Real upstream only; the tag is the client wire format.
            "provider": prov.group(1) if prov else (
                "" if tag.upper() in _FORMAT_TAGS else tag.lower()),
            "format": tag.upper() if tag.upper() in _FORMAT_TAGS else "",
            "model": m.group(6),
            "stream": "STREAM" in line.upper().split(),
        }

    m = RE_KEYREQ.match(line)
    if m:
        return {
            "kind": "keyreq",
            "ts": _wallclock(_secs(m.group(1), m.group(2), m.group(3))),
            "id": m.group(4),
            "key_index": int(m.group(5)),
            "status": int(m.group(6)),
        }

    m = RE_ERRBODY.match(line)
    if m:
        return {
            "kind": "error",
            "ts": _wallclock(_secs(m.group(1), m.group(2), m.group(3))),
            "id": m.group(4),
            "status": int(m.group(5)),
            "detail": summarize_error_body(m.group(6)),
        }

    m = RE_WARNREQ.match(line)
    if m:
        # Groups: 1-3 = HH:MM:SS, 4 = req id, 5 = key_idx, 6 = rest.
        status = RE_STATUS.search(m.group(6))
        return {
            "kind": "warn",
            "ts": _wallclock(_secs(m.group(1), m.group(2), m.group(3))),
            "id": m.group(4),
            "key_index": int(m.group(5)),
            "status": int(status.group(1)) if status else None,
            "detail": redact(m.group(6))[:200],
        }

    m = RE_DONE.match(line)
    if m:
        # Groups: 1-3 = HH:MM:SS, 4 = level, 5 = req id, 6 = status, 7 = tail.
        level, rid, status_s, tail = m.group(4), m.group(5), m.group(6), m.group(7)
        return {
            "kind": "done",
            "ts": _wallclock(_secs(m.group(1), m.group(2), m.group(3))),
            "id": rid,
            "ok": level in ("SUCCESS", "INFO")
            and not (status_s and int(status_s) >= 400),
            "status": int(status_s) if status_s else None,
            "tail": tail,
        }

    return None


# ---------------------------------------------------------------------------
# Rust log-tail backfill (phase 5) — on by default, Python fallback
#
# The backfill batch parse above is swapped for one
# spawn of the atlas-cli-helper `logtail` subcommand
# (rust/crates/atlas-cli-helper), which replicates backfill's byte-window
# selection plus _ingest's raw entry and parse_line exactly, or declines
# with {"__fallback__": true} for input it cannot reproduce bit-for-bit
# (invalid UTF-8, a non-ASCII alphanumeric char, an over-long line/digit
# run). Anything else — a small backfill
# (spawn overhead would eat the win), binary missing, timeout, non-zero
# exit, malformed/shape-mismatched output, or a raw/detail field that is
# not already redacted — also falls back, so the dashboard is identical
# either way. No enable flag: Rust is attempted on every backfill
# at/above the size gate. ATLAS_RUST_CLI_HELPER_BIN overrides
# the binary (same helper as phases 3-4); default
# <repo>/rust/bin/atlas-cli-helper, then rust/target/release/.
# The helper returns raw HH:MM:SS
# seconds; _wallclock (one snapshot for the batch) and record assembly
# stay here. Poll() is unchanged: incremental lines are few, a spawn per
# poll cannot win. Env is read on every call.
# ---------------------------------------------------------------------------

RUST_LOG_TAIL_BIN_ENV = "ATLAS_RUST_CLI_HELPER_BIN"
_RUST_LOG_TAIL_TIMEOUT_S = 10.0
_RUST_LOG_TAIL_MIN_LINES = 256
_RID_RE = re.compile(r"[0-9a-f]{4,12}")
_WS_RE = re.compile(r"\s")
# One search for "would redact() change this?" — a correct helper's
# fields never match; a match means fall back to Python (safe either way).
_SECRET_ANY = re.compile(
    r"sk-[A-Za-z0-9_\-]{8,}|nvapi-[A-Za-z0-9_\-]{8,}"
    r"|(?i:authorization|api[_-]?key)\s*[\x22\x27]?\s*[:=]\s*[\x22\x27]?"
    r"(?:(?i:bearer)\s+)?[^\s\x22\x27,}]+"
    r"|(?i:\bbearer\s+[A-Za-z0-9._\-~+/=]{8,})"
)
_MAX_SECS = 99 * 3600 + 99 * 60 + 99
_PARSED_SHAPES = {
    "start": {"kind", "secs", "id", "provider", "format", "model", "stream"},
    "keyreq": {"kind", "secs", "id", "key_index", "status"},
    "error": {"kind", "secs", "id", "status", "detail"},
    "warn": {"kind", "secs", "id", "key_index", "status", "detail"},
    "done": {"kind", "secs", "id", "ok", "status", "tail"},
}


def _rust_log_tail_binary() -> Path:
    override = os.environ.get(RUST_LOG_TAIL_BIN_ENV, "")
    if override:
        return Path(override)
    repo = Path(__file__).resolve().parents[3]
    name = "atlas-cli-helper.exe" if os.name == "nt" else "atlas-cli-helper"
    installed = repo / "rust" / "bin" / name
    if installed.is_file():
        return installed
    built = repo / "rust" / "target" / "release" / name
    return built if built.is_file() else installed


def _valid_secs(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and 0 <= value <= _MAX_SECS)


def _valid_count(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and value >= 0)


def _valid_field(value: Any, max_len: int) -> bool:
    return (isinstance(value, str) and len(value) <= max_len
            and _WS_RE.search(value) is None)


def _backfill_rust(
    path: Path, max_lines: int, max_bytes: int
) -> tuple[list[tuple[dict[str, Any] | None, dict[str, Any] | None]], int] | None:
    """(entries, handover) from the Rust helper, or None for Python.

    Entries are (raw, parsed) dicts in exactly the shapes _ingest
    builds, timestamps already applied."""
    if max_lines < _RUST_LOG_TAIL_MIN_LINES:
        return None
    payload = json.dumps({
        "path": str(path), "max_lines": max_lines, "max_bytes": max_bytes,
    }) + "\n"
    try:
        proc = subprocess.run(
            [str(_rust_log_tail_binary()), "logtail"],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_RUST_LOG_TAIL_TIMEOUT_S,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    try:
        row = json.loads(lines[0])
    except ValueError:
        return None
    if not isinstance(row, dict) or set(row) != {
        "entries", "count", "handover", "size",
    }:
        return None  # includes the helper's {"__fallback__": true}
    entries_raw, handover, size = row["entries"], row["handover"], row["size"]
    if (
        not isinstance(entries_raw, list)
        or row["count"] != len(entries_raw)
        or len(entries_raw) > max_lines
        or not _valid_count(handover)
        or not _valid_count(size)
        or handover > size
    ):
        return None
    # One _wallclock snapshot for the batch (the per-line reference is
    # itself timing-dependent across a midnight boundary).
    now = time.localtime()
    base = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, 0, 0, 0, 0, 0, -1))
    now_epoch = time.time()

    def wallclock(secs: int) -> float:
        ts = base + secs
        return ts - 86400 if ts > now_epoch + 60 else ts

    entries: list[tuple[dict[str, Any] | None, dict[str, Any] | None]] = []
    for item in entries_raw:
        if not isinstance(item, dict) or set(item) != {"raw", "parsed"}:
            return None
        raw_in, parsed_in = item["raw"], item["parsed"]
        raw: dict[str, Any] | None = None
        if raw_in is not None:
            if not isinstance(raw_in, dict) or set(raw_in) != {
                "secs", "level", "msg", "ck",
            }:
                return None
            level, msg, ck = raw_in["level"], raw_in["msg"], raw_in["ck"]
            if (
                not _valid_secs(raw_in["secs"])
                or not _valid_field(level, 1024) or not level
                or not isinstance(msg, str) or len(msg) > 8192
                or not isinstance(ck, str) or len(ck) > 16384
                or _SECRET_ANY.search(msg)  # never trust an unredacted field
            ):
                return None
            raw = {
                "ts": wallclock(raw_in["secs"]),
                "level": level,
                "msg": msg,
                "_ck": (level, ck),
            }
        parsed: dict[str, Any] | None = None
        if parsed_in is not None:
            if not isinstance(parsed_in, dict):
                return None
            kind = parsed_in.get("kind")
            if kind not in _PARSED_SHAPES or set(parsed_in) != _PARSED_SHAPES[kind]:
                return None
            if (
                not _valid_secs(parsed_in["secs"])
                or not isinstance(parsed_in["id"], str)
                or _RID_RE.fullmatch(parsed_in["id"]) is None
                or (raw_in is not None and raw_in["secs"] != parsed_in["secs"])
            ):
                return None
            ts = wallclock(parsed_in["secs"])
            rid = parsed_in["id"]
            if kind == "start":
                if (
                    not _valid_field(parsed_in["provider"], 4096)
                    or parsed_in["format"] not in ("", "OPENAI", "ANTHROPIC", "KILO")
                    or not _valid_field(parsed_in["model"], 8192)
                    or not parsed_in["model"]
                    or not isinstance(parsed_in["stream"], bool)
                ):
                    return None
                parsed = {
                    "kind": kind, "ts": ts, "id": rid,
                    "provider": parsed_in["provider"],
                    "format": parsed_in["format"],
                    "model": parsed_in["model"],
                    "stream": parsed_in["stream"],
                }
            elif kind == "keyreq":
                if not _valid_count(parsed_in["key_index"]) or not _valid_count(
                    parsed_in["status"]
                ):
                    return None
                parsed = {
                    "kind": kind, "ts": ts, "id": rid,
                    "key_index": parsed_in["key_index"],
                    "status": parsed_in["status"],
                }
            elif kind in ("error", "warn"):
                detail = parsed_in["detail"]
                if (
                    not isinstance(detail, str) or len(detail) > 300
                    or _SECRET_ANY.search(detail)
                ):
                    return None
                if kind == "error":
                    if not _valid_count(parsed_in["status"]):
                        return None
                    parsed = {
                        "kind": kind, "ts": ts, "id": rid,
                        "status": parsed_in["status"], "detail": detail,
                    }
                else:
                    if not _valid_count(parsed_in["key_index"]) or not (
                        parsed_in["status"] is None
                        or _valid_count(parsed_in["status"])
                    ):
                        return None
                    parsed = {
                        "kind": kind, "ts": ts, "id": rid,
                        "key_index": parsed_in["key_index"],
                        "status": parsed_in["status"], "detail": detail,
                    }
            else:  # done
                if (
                    not isinstance(parsed_in["ok"], bool)
                    or not (parsed_in["status"] is None
                            or _valid_count(parsed_in["status"]))
                    or not _valid_field(parsed_in["tail"], 8192)
                ):
                    return None
                parsed = {
                    "kind": kind, "ts": ts, "id": rid,
                    "ok": parsed_in["ok"],
                    "status": parsed_in["status"],
                    "tail": parsed_in["tail"],
                }
        entries.append((raw, parsed))
    return entries, handover


# ---------------------------------------------------------------------------
# In-memory tail: a rolling window assembled from the file
# ---------------------------------------------------------------------------
class LogTail:
    """Reads the proxy log incrementally and keeps assembled request records."""

    MAX_RECORDS = 400
    MAX_RAW = 5000  # errors must survive the success-line flood
    # Bounds so a huge/backlogged log can never make one poll (or the
    # initial backfill) read unboundedly into memory: leftover lines are
    # picked up by the next poll.
    MAX_POLL_LINES = 5000
    MAX_LINE_CHARS = 1024 * 1024
    MAX_BACKFILL_BYTES = 16 * 1024 * 1024

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._fh: Any = None
        self._inode: Any = None
        self._records: deque[dict[str, Any]] = deque(maxlen=self.MAX_RECORDS)
        self._by_id: dict[str, dict[str, Any]] = {}
        self._raw: deque[dict[str, Any]] = deque(maxlen=self.MAX_RAW)
        self._errors: deque[dict[str, Any]] = deque(maxlen=200)
        self._offset = 0
        self._backfill_done = False

    # -- file handling ------------------------------------------------------
    def _open(self, offset: int | None = None) -> None:
        """Open the log; seek to ``offset`` (default: EOF, history already
        backfilled). An explicit offset is how backfill hands over without
        dropping lines appended between its read and this open."""
        try:
            self._fh = self.path.open("r", encoding="utf-8", errors="replace")
            st = self.path.stat()
            self._inode = st.st_ino
            if offset is None:
                self._fh.seek(0, 2)
            else:
                self._fh.seek(max(0, min(offset, st.st_size)))
            self._offset = self._fh.tell()
        except OSError:
            self._fh = None
            self._inode = None

    def _reopen_if_rotated(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            return
        if self._fh is None or self._inode != st.st_ino:
            was_open = self._fh is not None
            if self._fh:
                self._fh.close()
            # Rotated to a new file: read it from the start. First-ever
            # open after a backfill that found no file: also from the
            # start, or everything written since creation is skipped.
            # Only a plain first open with no backfill seeks to EOF.
            if was_open or self._backfill_done:
                self._open(offset=0)
            else:
                self._open()
            return
        if self._offset > st.st_size:  # truncated
            self._fh.seek(0)
            self._offset = 0

    def _ingest(self, line: str) -> None:
        # EVERY line lands in the raw tail, parsed or not: excluding the
        # parsed request lines is why ERROR filtering showed 0 — the
        # failures were exactly the lines parse_line claimed. Level is
        # normalised/upgraded here so filters mean what they say.
        raw = None
        m = RE_GENERIC.match(line.rstrip("\n"))
        if m:
            msg = redact(m.group(5))[:300]
            # Error bodies can carry prompt content: raw tail gets the
            # same summarised shape as request detail, never the body.
            eb = RE_ERRBODY.match(line.rstrip("\n"))
            if eb:
                msg = (f"req={eb.group(4)} upstream_error_body "
                       f"status={eb.group(5)} {summarize_error_body(eb.group(6))}")
            level = normalize_level(m.group(4), msg)
            raw = {
                "ts": _wallclock(_secs(m.group(1), m.group(2), m.group(3))),
                "level": level,
                "msg": msg,
                # Collapse key computed ONCE on ingest, not for all
                # 5,000 raw lines on every raw_lines() call/tick.
                "_ck": (level, _collapse_key(msg)),
            }
        self._ingest_entry(raw, parse_line(line))

    def _ingest_entry(
        self,
        raw: dict[str, Any] | None,
        parsed: dict[str, Any] | None,
    ) -> None:
        """Assemble one line's (raw, parsed) entry into the tail state.

        Shared by the Python _ingest above and the Rust backfill batch
        (phase 5), so record assembly cannot diverge between them."""
        if raw is not None:
            self._raw.append(raw)
        if parsed is None:
            return

        kind = parsed["kind"]
        if kind in ("warn", "error"):
            self._errors.append(parsed)

        rid = parsed.get("id")
        if not rid:
            return
        # _records is bounded but _by_id is not: without this the index grows
        # for the lifetime of the process. Drop ids whose record has already
        # been evicted so the two stay the same size.
        if len(self._by_id) > len(self._records) + 1024:
            live = {r["id"] for r in self._records}
            self._by_id = {k: v for k, v in self._by_id.items() if k in live}
        rec = self._by_id.get(rid)
        if rec is None:
            rec = RequestRecord(
                id=rid, ts=parsed["ts"], provider="", format="", model="", stream=False,
                key_index=None, status=None, ok=None, duration_ms=None,
                detail="", state="open",
            )
            self._by_id[rid] = rec
            self._records.append(rec)

        if kind == "start":
            rec["provider"] = parsed["provider"]
            rec["format"] = parsed.get("format", "")
            rec["model"] = parsed["model"]
            rec["stream"] = parsed["stream"]
        elif kind == "keyreq":
            rec["key_index"] = parsed["key_index"]
            rec["status"] = parsed["status"]
        elif kind in ("warn", "error"):
            if parsed.get("status"):
                rec["status"] = parsed["status"]
            if parsed.get("key_index") is not None:
                rec["key_index"] = parsed["key_index"]
            rec["detail"] = parsed.get("detail", "")
            # Retryable rejection (429/408) is not yet a failure: a later
            # key may succeed. Terminal status / error body is.
            st = parsed.get("status")
            if kind == "error" or (isinstance(st, int) and st >= 400
                                   and st not in (408, 429)):
                rec["ok"] = False
        elif kind == "done":
            if parsed.get("status"):
                rec["status"] = parsed["status"]
            # A success completion after a retryable rejection is a
            # success; detail stays as the note of what was retried.
            rec["ok"] = parsed["ok"]
            rec["state"] = "done" if rec["ok"] else "failed"
            rec["duration_ms"] = max(0, int((parsed["ts"] - rec["ts"]) * 1000))

    def poll(self) -> int:
        """Read new complete lines (bounded per call). Returns lines ingested.

        A trailing partial line (writer mid-write, no newline yet) is NOT
        ingested and the offset is rewound to its start, so the completed
        line is read whole next poll instead of being split/lost. An
        overlong line is ingested truncated and its remainder discarded in
        bounded chunks, so one giant line cannot exhaust memory.
        """
        with self._lock:
            self._reopen_if_rotated()
            if self._fh is None:
                return 0
            n = 0
            while n < self.MAX_POLL_LINES:
                pos = self._fh.tell()
                line = self._fh.readline(self.MAX_LINE_CHARS + 1)
                if not line:
                    break
                if not line.endswith("\n"):
                    if len(line) <= self.MAX_LINE_CHARS:
                        # Partial line at EOF: wait for the rest of it.
                        self._fh.seek(pos)
                        self._offset = pos
                        break
                    # Overlong line: ingest the capped head, then discard
                    # through its newline (or EOF) in bounded chunks. If
                    # EOF comes first the line is still being written, but
                    # its head is already ingested — discarding to EOF is
                    # the only choice that cannot re-ingest it forever.
                    self._ingest(line)
                    n += 1
                    while True:
                        chunk = self._fh.readline(self.MAX_LINE_CHARS + 1)
                        if not chunk or chunk.endswith("\n"):
                            break
                    self._offset = self._fh.tell()
                    continue
                self._offset = self._fh.tell()
                self._ingest(line)
                n += 1
            return n

    def backfill(self, max_lines: int = 4000) -> int:
        """Initial read of the tail of the file so the UI has history.

        Seeks backwards from EOF in chunks until ``max_lines`` lines (or
        the byte cap) are covered — never readlines() of the whole file,
        which on a multi-GB proxy log would spike memory at boot. Only
        complete (newline-terminated) lines are ingested; a trailing
        partial line is left for poll() via the handover offset.
        """
        with self._lock:
            self._backfill_done = True
            try:
                size = self.path.stat().st_size
            except OSError:
                return 0
            if size == 0:
                self._open(offset=0)
                return 0
            rust = _backfill_rust(self.path, max_lines, self.MAX_BACKFILL_BYTES)
            if rust is not None:
                entries, handover = rust
                for raw, parsed in entries:
                    self._ingest_entry(raw, parsed)
                self._open(offset=handover)
                return len(entries)
            chunks: list[bytes] = []
            newlines = 0
            pos = size
            with self.path.open("rb") as fh:
                while pos > 0 and newlines <= max_lines:
                    step = min(65536, pos, self.MAX_BACKFILL_BYTES
                               - sum(len(c) for c in chunks))
                    if step <= 0:
                        break
                    pos -= step
                    fh.seek(pos)
                    chunk = fh.read(step)
                    chunks.append(chunk)
                    newlines += chunk.count(b"\n")
            data = b"".join(reversed(chunks))
            text = data.decode("utf-8", errors="replace")
            lines = text.split("\n")
            # Last element is "" (file ends with newline) or a partial
            # line still being written: either way it is not a complete
            # line. poll() re-reads from the handover offset below.
            complete = lines[:-1]
            if pos > 0 and complete:
                complete = complete[1:]  # first line may start mid-line
            complete = complete[-max_lines:] if max_lines > 0 else []
            for line in complete:
                self._ingest(line)
            # Hand over at the last newline within the snapshot we read:
            # bytes appended after `size` (or the partial tail) are then
            # picked up by poll() instead of being skipped by an EOF seek.
            last_nl = data.rfind(b"\n")
            handover = pos + last_nl + 1 if last_nl >= 0 else pos
            self._open(offset=handover)
            return len(complete)

    # -- readers ------------------------------------------------------------
    def requests(self, limit: int = 100, only_errors: bool = False,
                 query: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._records)
        out = []
        for r in items:
            d = dict(r)
            d["state"] = derived_state(r)
            out.append(d)
        if only_errors:
            out = [r for r in out if r.get("state") in ("failed", "stalled")]
        if query:
            q = query.lower()
            out = [r for r in out if q in r["id"]
                   or q in (r.get("model") or "").lower()
                   or q in (r.get("provider") or "").lower()]
        out.reverse()
        return out[:limit]

    def raw_lines(self, limit: int = 200, level: str = "",
                  query: str = "") -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._raw)
        if level:
            items = [r for r in items if r["level"] == level.upper()]
        if query:
            q = query.lower()
            items = [r for r in items if q in r["msg"].lower()]
        # Collapse repeats across the WHOLE window, not just
        # consecutive ones (swarm3): spam interleaved with real lines
        # (health check, request, health check…) flooded the tail
        # because each repeat was its own row. Same level + same
        # message modulo numbers/ids becomes one row with a count,
        # positioned at its LATEST occurrence so chronology by last
        # sighting holds. Status codes are preserved in the key: a
        # 400 and a 500 with the same template are different events.
        by_key: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        for r in items:
            key = r.get("_ck") or (r["level"], _collapse_key(r["msg"]))
            hit = by_key.get(key)
            if hit is not None:
                hit["count"] += 1
                hit["ts"] = r["ts"]
                hit["msg"] = r["msg"]
                by_key.move_to_end(key)
            else:
                row = {k: v for k, v in r.items() if k != "_ck"}
                by_key[key] = {**row, "count": 1, "first_ts": r["ts"]}
        collapsed = list(by_key.values())
        return collapsed[-limit:]

    def recent_errors(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._errors)
        return [dict(r) for r in items[-limit:]]

    def summary(self) -> dict[str, Any]:
        with self._lock:
            recs = list(self._records)
        total = len(recs)
        failed = sum(1 for r in recs
                     if derived_state(r) in ("failed", "stalled"))
        lat = [r["duration_ms"] for r in recs if r.get("duration_ms")]
        return {
            "total": total,
            "failed": failed,
            "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else None,
            "window": "session",
        }


TAIL = LogTail(PROXY_LOG)


def bootstrap() -> None:
    TAIL.backfill()


def poll() -> None:
    TAIL.poll()
