"""atlas tokens — token-usage analytics from the proxy's own records.

Usage:
    atlas tokens                -> one terminal dashboard

Data source (no second tracking system, no new storage): the proxy
already records every completed request in its mirrored log
(``proxy/logs/atlas-proxy.log``, written by proxy/prettylog.py):

    11:48:37  INFO    ▶ 402e39 ANTHROPIC nvidia/nemotron-3-ultra-550b-a55b:free STREAM
    00:12:48  SUCCESS ✓ 19d0d3  200  8.08s  │ IN 140,151 │ OUT 1,359 │ TOTAL 141,510
                                          │ 389 tok/s  │ cached 116

This module aggregates those existing records at read time — the same
lines dashboard/api/services/log_service.py already parses. Rotated
logs (.1/.2/.3) predate per-request token logging, so they contribute
request counts/history only; every projected number is computed from
log lines actually present, and unsupported dimensions are omitted
rather than invented. The proxy itself is untouched.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from _console import make_console as _make_console  # shared factory (atlas/bin/_console.py)
from rich.panel import Panel
from rich.text import Text

CONSOLE = _make_console()

# ---------------------------------------------------------------------------
# Locations (same resolution the dashboard uses: ATLAS_PROXY_LOG env,
# else <repo>/proxy/logs/atlas-proxy.log; data dir via ATLAS_DATA_DIR)
# ---------------------------------------------------------------------------


def _find_repo_root() -> Path:
    here = Path(__file__).resolve().parent  # atlas/bin
    candidate = here.parent.parent
    if (candidate / "proxy" / "main.py").is_file():
        return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "proxy" / "main.py").is_file():
        return cwd
    raise RuntimeError("Could not locate proxy repo root")


def _data_dir(repo_root: Path) -> Path:
    override = os.environ.get("ATLAS_DATA_DIR")
    return Path(override) if override else repo_root / "data"


def log_files(repo_root: Path) -> list[Path]:
    """Proxy log mirror + rotations, oldest first. Existing files only."""
    env_log = os.environ.get("ATLAS_PROXY_LOG")
    main = Path(env_log) if env_log else repo_root / "proxy" / "logs" / "atlas-proxy.log"
    files: list[Path] = []
    for suffix in (".3", ".2", ".1", ""):
        p = Path(f"{main}{suffix}")
        if p.is_file():
            files.append(p)
    return files


def active_provider(repo_root: Path) -> str:
    """Upstream provider from runtime_provider.json (written by `atlas switch`)."""
    path = _data_dir(repo_root) / "proxy_data" / "runtime_provider.json"
    try:
        import json

        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        provider = str(data.get("provider") or "").strip().lower()
        if provider in ("openrouter", "nvidia", "groq", "kilo", "dahl", "inferaft",
                        "openai", "anthropic", "google", "xai", "deepseek",
                        "zai", "moonshot", "minimax", "alibaba", "mistral",
                        "cohere", "local"):
            return provider
    except Exception:
        pass
    return "openrouter"


# ---------------------------------------------------------------------------
# Log parsing — mirrors dashboard log_service line shapes, plus tokens
# ---------------------------------------------------------------------------
_TS = r"(\d{2}):(\d{2}):(\d{2})"
RE_START = re.compile(rf"^{_TS}\s+\w+\s+▶\s+([0-9a-f]{{4,12}})\s+(\S+)\s+(\S+)(?:\s+(\S+))?")
_NUM = r"([0-9][0-9,]*)"
RE_TOKENS = re.compile(
    rf"{_TS}\s+(?:SUCCESS|INFO|WARNING|ERROR)\s+[✓✗]\s+([0-9a-f]{{4,12}})\s+(\d+)?\s+"
    rf"[\d.]+s\s+│\s+IN\s+{_NUM}\s+│\s+OUT\s+{_NUM}\s+│\s+TOTAL\s+{_NUM}"
    rf"(?:\s+│\s+[\d,]+\s+tok/s)?(?:\s+│\s+cached\s+{_NUM})?"
)
RE_DONE = re.compile(
    rf"^{_TS}\s+(\w+)\s+[✓✗]\s+(?:REQ\s+)?([0-9a-f]{{4,12}})\s+(\d+)?"
)

# Log-derived strings (protocol/model) are upstream/request-controlled
# and rendered to the operator's terminal: strip every ANSI CSI/OSC/
# ESC sequence and all C0/C1 + Cf format controls (incl. bidi and
# U+2028/U+2029 separators) at parse time — same semantics as
# proxy.prettylog.sanitize_log_text, kept local so this CLI stays
# dependency-free of the proxy package.
_ANSI_ANY_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
    r"|\x1b"
)
_CTRL_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f"
    r"​-‏‪-‮⁠-⁤﻿]"
)


def sanitize_log_field(value: Any) -> str:
    """Strip terminal escapes/controls from a log-derived field."""
    s = "" if value is None else str(value)
    s = _ANSI_ANY_RE.sub("", s)
    s = _CTRL_RE.sub("", s)
    return " ".join(s.split())[:128]


def _secs(h: str, m: str, s: str) -> int:
    return int(h) * 3600 + int(m) * 60 + int(s)


def _wallclock(secs: int, now: datetime) -> datetime:
    """Epoch for a HH:MM:SS within the file's era, rolling back days.

    Rotated logs span weeks, so a bare time-of-day is ambiguous.
    Anchor to *now*, then roll back while the result is in the future
    (mirrors the dashboard parser's approach, extended to multiple
    days so month-old rotations bucket correctly).
    """
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    ts = base + timedelta(seconds=secs)
    while ts > now + timedelta(seconds=60):
        ts -= timedelta(days=1)
    return ts


def _to_int(text: str | None) -> int | None:
    if text is None:
        return None
    try:
        return int(text.replace(",", ""))
    except ValueError:
        return None


@dataclass
class TokenRecord:
    ts: datetime
    rid: str
    protocol: str = ""      # OPENAI / ANTHROPIC (from the start line)
    model: str = ""         # model id (from the start line)
    status: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None


@dataclass
class UsageData:
    records: list[TokenRecord] = field(default_factory=list)
    requests_seen: int = 0          # start lines across all files
    token_records: int = 0          # completion lines with token counts
    files_scanned: int = 0
    earliest: datetime | None = None


def _collect_usage_python(files: list[Path], now: datetime) -> UsageData:
    """Reference scan (and fallback): regex over the resolved log files."""
    data = UsageData()
    starts: dict[str, TokenRecord] = {}
    for path in files:
        data.files_scanned += 1
        try:
            fh = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                data.earliest = data.earliest or None
                m = RE_TOKENS.search(line)
                if m:
                    rec = starts.get(m.group(4))
                    ts = _wallclock(_secs(m.group(1), m.group(2), m.group(3)), now)
                    if rec is None:
                        rec = TokenRecord(ts=ts, rid=m.group(4))
                        starts[m.group(4)] = rec
                    rec.ts = ts
                    rec.status = _to_int(m.group(5))
                    rec.input_tokens = _to_int(m.group(6))
                    rec.output_tokens = _to_int(m.group(7))
                    rec.total_tokens = _to_int(m.group(8))
                    rec.cached_tokens = _to_int(m.group(9))
                    data.token_records += 1
                    continue
                m = RE_START.match(line)
                if m:
                    rid = m.group(4)
                    rec = starts.get(rid)
                    if rec is None:
                        rec = TokenRecord(
                            ts=_wallclock(_secs(m.group(1), m.group(2), m.group(3)), now),
                            rid=rid,
                        )
                        starts[rid] = rec
                    rec.protocol = sanitize_log_field(m.group(5))
                    rec.model = sanitize_log_field(m.group(6))
                    data.requests_seen += 1
                    continue
                m = RE_DONE.match(line)
                if m and m.group(5):
                    rec = starts.get(m.group(5))
                    if rec is not None and rec.status is None:
                        rec.status = _to_int(m.group(6))
    data.records = sorted(starts.values(), key=lambda r: r.ts)
    if data.records:
        data.earliest = data.records[0].ts
    return data


# ---------------------------------------------------------------------------
# Rust tokens helper (phase 4) — on by default, Python fallback
#
# The log scan above is swapped for one spawn of the
# atlas-cli-helper `tokens` subcommand (rust/crates/atlas-cli-helper),
# which reproduces RE_TOKENS/RE_START/RE_DONE + sanitize_log_field
# exactly or declines with {"__fallback__": true} for input it cannot
# reproduce bit-for-bit (invalid UTF-8, a match that consumed a
# non-ASCII digit/word char, over-long lines/numbers). Anything else —
# binary missing, timeout, non-zero exit, malformed or shape-mismatched
# output — also falls back, so the dashboard is identical either way.
# There is no enable flag: Rust is attempted on every scan.
# ATLAS_RUST_CLI_HELPER_BIN overrides the binary (same helper as the
# phase-3 meta scan); default <repo>/rust/bin/atlas-cli-helper, then
# rust/target/release/atlas-cli-helper for cargo-build checkouts.
# The helper returns records in first-seen order with raw HH:MM:SS
# seconds; _wallclock + the stable sort stay here, so date bucketing
# cannot diverge. Env is read on every call.
# ---------------------------------------------------------------------------

RUST_TOKENS_BIN_ENV = "ATLAS_RUST_CLI_HELPER_BIN"
_RUST_TOKENS_TIMEOUT_S = 30.0
_RID_RE = re.compile(r"[0-9a-f]{4,12}")
# Anything sanitize_log_field would change (escapes/controls/Cf, any
# whitespace — fields are \S+ captures) or the 128-char cap: a correct
# helper never returns it, so its presence means a broken helper.
_FIELD_DIRTY_RE = re.compile(
    r"[\s\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]"
)
_RECORD_KEYS = {
    "rid", "secs", "protocol", "model", "status",
    "input_tokens", "output_tokens", "total_tokens", "cached_tokens",
}


def _rust_tokens_binary(repo_root: Path) -> Path:
    override = os.environ.get(RUST_TOKENS_BIN_ENV, "")
    if override:
        return Path(override)
    name = "atlas-cli-helper.exe" if os.name == "nt" else "atlas-cli-helper"
    installed = Path(repo_root) / "rust" / "bin" / name
    if installed.is_file():
        return installed
    built = Path(repo_root) / "rust" / "target" / "release" / name
    return built if built.is_file() else installed


def _valid_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _valid_opt_count(value: Any) -> bool:
    return value is None or _valid_count(value)


def _collect_usage_rust(
    repo_root: Path, files: list[Path], now: datetime
) -> UsageData | None:
    """UsageData from the Rust helper, or None to redo it in Python."""
    if not files:
        return None
    if now.tzinfo is not None and now.utcoffset() is not None:
        return None  # aware `now` stays on the Python reference
    payload = "".join(json.dumps({"path": str(p)}) + "\n" for p in files)
    try:
        proc = subprocess.run(
            [str(_rust_tokens_binary(repo_root)), "tokens"],
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_RUST_TOKENS_TIMEOUT_S,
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
        "records", "requests_seen", "token_records", "files_scanned",
    }:
        return None  # includes the helper's {"__fallback__": true}
    if not (
        _valid_count(row["requests_seen"])
        and _valid_count(row["token_records"])
        and row["files_scanned"] == len(files)
        and isinstance(row["records"], list)
    ):
        return None
    records: list[TokenRecord] = []
    seen_rids: set[str] = set()
    for item in row["records"]:
        if not isinstance(item, dict) or set(item) != _RECORD_KEYS:
            return None
        rid, secs = item["rid"], item["secs"]
        protocol, model = item["protocol"], item["model"]
        if (
            not isinstance(rid, str)
            or _RID_RE.fullmatch(rid) is None
            or rid in seen_rids
            or not _valid_count(secs)
            or secs > 99 * 3600 + 99 * 60 + 99
            or not isinstance(protocol, str)
            or not isinstance(model, str)
            or len(protocol) > 128
            or len(model) > 128
            or _FIELD_DIRTY_RE.search(protocol) is not None
            or _FIELD_DIRTY_RE.search(model) is not None
            or not _valid_opt_count(item["status"])
            or not _valid_opt_count(item["input_tokens"])
            or not _valid_opt_count(item["output_tokens"])
            or not _valid_opt_count(item["total_tokens"])
            or not _valid_opt_count(item["cached_tokens"])
        ):
            return None
        seen_rids.add(rid)
        records.append(TokenRecord(
            ts=_wallclock(secs, now),
            rid=rid,
            protocol=protocol,
            model=model,
            status=item["status"],
            input_tokens=item["input_tokens"],
            output_tokens=item["output_tokens"],
            total_tokens=item["total_tokens"],
            cached_tokens=item["cached_tokens"],
        ))
    data = UsageData(
        requests_seen=row["requests_seen"],
        token_records=row["token_records"],
        files_scanned=row["files_scanned"],
    )
    data.records = sorted(records, key=lambda r: r.ts)  # stable, as Python
    if data.records:
        data.earliest = data.records[0].ts
    return data


def collect_usage(repo_root: Path, now: datetime | None = None) -> UsageData:
    """Aggregate existing log records. Read-only; never writes anything."""
    now = now or datetime.now()
    files = log_files(repo_root)
    data = _collect_usage_rust(repo_root, files, now)
    if data is not None:
        return data
    return _collect_usage_python(files, now)


# ---------------------------------------------------------------------------
# Aggregation — every figure derives from TokenRecords above
# ---------------------------------------------------------------------------


def _sum(records: list[TokenRecord], attr: str) -> int:
    return sum(getattr(r, attr) or 0 for r in records)


def provider_for(model: str, active: str) -> str:
    """Upstream label for a model id.

    OpenRouter model ids are namespaced (`vendor/model`); NVIDIA NIM
    ids start with `nvidia/`. Kilo serves the same namespaced ids, so
    active=kilo is labelled KILO for any id (kilo-auto/* included).
    Anything else is reported as its owner prefix, falling back to the
    active provider for unnamespaced ids.
    """
    m = (model or "").strip()
    if (active or "").lower() == "kilo":
        return "KILO"
    if (active or "").lower() == "groq":
        return "GROQ"
    if (active or "").lower() == "dahl":
        return "DAHL"
    if (active or "").lower() == "inferaft":
        return "INFERAFT"
    if (active or "").lower() in ("openai", "anthropic", "google", "xai",
                                  "deepseek", "zai", "moonshot", "minimax",
                                  "alibaba", "mistral", "cohere"):
        return active.upper()
    if (active or "").lower() == "local":
        return "LOCAL"
    if not m:
        return active.upper() if active else "UNKNOWN"
    if "/" in m:
        owner = m.split("/", 1)[0].lower()
        if owner == "nvidia":
            return "NVIDIA"
        return "OPENROUTER"
    return active.upper() if active else "UNKNOWN"


@dataclass
class Summary:
    total: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cached_known: bool = False
    requests: int = 0
    by_provider: dict[str, int] = field(default_factory=dict)
    by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    today: int = 0
    last7: int = 0
    month: int = 0


def summarize(data: UsageData, provider: str, now: datetime | None = None) -> Summary:
    now = now or datetime.now()
    s = Summary()
    counted = [r for r in data.records if r.total_tokens is not None]
    s.requests = len(counted)
    s.input_tokens = _sum(counted, "input_tokens")
    s.output_tokens = _sum(counted, "output_tokens")
    s.total = _sum(counted, "total_tokens") or (s.input_tokens + s.output_tokens)
    cached_vals = [r.cached_tokens for r in counted if r.cached_tokens is not None]
    s.cached_known = bool(cached_vals)
    s.cached_tokens = sum(cached_vals)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_ago = day_start - timedelta(days=6)
    month_start = day_start.replace(day=1)
    for r in counted:
        prov = provider_for(r.model, provider)
        s.by_provider[prov] = s.by_provider.get(prov, 0) + (r.total_tokens or 0)
        entry = s.by_model.setdefault(
            r.model or "unknown", {"requests": 0, "tokens": 0, "provider": prov}  # type: ignore[dict-item]
        )
        entry["requests"] += 1
        entry["tokens"] += r.total_tokens or 0
        if r.ts >= day_start:
            s.today += r.total_tokens or 0
        if r.ts >= week_ago:
            s.last7 += r.total_tokens or 0
        if r.ts >= month_start:
            s.month += r.total_tokens or 0
    return s


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def fmt_tokens(n: int) -> str:
    """128,492,816 style — full comma-grouped integer (headlines)."""
    return f"{n:,}"


def fmt_compact(n: int) -> str:
    """96.4M / 21.2M / 3,386 style — compact for rows and bars."""
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}K"
    return f"{n:,}"


def bar(frac: float, width: int) -> str:
    if width <= 0:
        return ""
    filled = max(0, min(width, round(frac * width)))
    return "█" * filled + "░" * (width - filled)


def _pct(part: int, whole: int) -> float:
    return (part / whole * 100.0) if whole else 0.0


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _section(title: str) -> Text:
    return Text(title, style="bold cyan")


# Restrained palette (matches the rest of the Atlas CLI): cyan
# headings, white numbers, dim labels, one accent colour per bar
# category. Rich strips all styling when piped / NO_COLOR is set.
C_HEAD = "bold cyan"
C_LABEL = "dim"
C_NUM = "white"
C_ACCENT = "bold white"
_BAR_STYLES = {
    "INPUT": "cyan",
    "OUTPUT": "magenta",
    "CACHED*": "green",
    "CACHED": "green",
}
_PROVIDER_STYLES = {
    "OPENROUTER": "cyan",
    "NVIDIA": "green",
    "GROQ": "yellow",
    "OTHER": "yellow",
}


def render(summary: Summary, data: UsageData, provider: str,
           width: int | None = None) -> Panel:
    if width is None:
        width = CONSOLE.width or 80
    inner = max(20, width - 4)
    body = Text()

    def add(text: Any = "", style: str | None = None) -> None:
        body.append(str(text) + "\n", style=style or "")

    def add_parts(*parts: tuple[str, str]) -> None:
        for txt, sty in parts:
            body.append(str(txt), style=sty)
        body.append("\n")

    def two_col(left: str, right: str, gap: int = 2) -> None:
        avail = inner - len(right) - gap
        left = (left or "")[:avail]
        add_parts((left + " " * (avail - len(left) + gap), C_LABEL),
                  (right, C_NUM))

    has_data = summary.total > 0 and summary.requests > 0
    add("ATLAS / TOKEN USAGE", "bold white")
    add("Usage analytics", C_LABEL)
    add("")

    if not has_data:
        add("No token usage recorded yet.", "bold yellow")
        add("")
        add("Requests are recorded in the proxy log", C_LABEL)
        add(f"({data.files_scanned} file(s) scanned, {data.requests_seen} request "
            f"line(s) seen" + (f", from {data.earliest:%Y-%m-%d}" if data.earliest else "") + ").", C_LABEL)
        add("Token counts appear here once requests complete", C_LABEL)
        add("with usage data (IN/OUT/TOTAL lines).", C_LABEL)
        return Panel(body, title=Text("ATLAS / TOKEN USAGE", style="bold cyan"), subtitle="Atlas Token Analytics",
                     border_style="cyan",
                     box=_panel_box(), expand=False, width=width)

    add("TOTAL TOKENS", C_HEAD)
    add("")
    add_parts(("  ", ""), (fmt_tokens(summary.total), "bold white"))
    add("")
    tree_rows = [
        ("INPUT", summary.input_tokens, "cyan"),
        ("OUTPUT", summary.output_tokens, "magenta"),
    ]
    if summary.cached_known:
        tree_rows.append(("CACHED (within input)", summary.cached_tokens, "green"))
    for i, (label, val, sty) in enumerate(tree_rows):
        branch = "└──" if i == len(tree_rows) - 1 else "├──"
        add_parts((f"  {branch} ", C_LABEL),
                  (f"{label:<34}", sty),
                  (fmt_tokens(val), C_NUM))
    add("")
    avg_total = summary.total // summary.requests if summary.requests else 0
    avg_in = summary.input_tokens // summary.requests if summary.requests else 0
    avg_out = summary.output_tokens // summary.requests if summary.requests else 0
    two_col("REQUESTS", fmt_tokens(summary.requests))
    two_col("AVG TOKENS", fmt_tokens(avg_total))
    two_col(f"AVG INPUT  {fmt_tokens(avg_in)}", f"AVG OUTPUT  {fmt_tokens(avg_out)}")
    add("")

    add("PROVIDER BREAKDOWN", C_HEAD)
    add("")
    # Adaptive: provider rows carry name+count+pct beside the bar, so
    # shrink the bar first at narrow widths instead of wrapping.
    bar_w = max(4, min(24, (inner - 34) // 2)) if inner >= 60 else max(4, inner // 6)
    for prov, toks in sorted(summary.by_provider.items(), key=lambda kv: -kv[1]):
        pct = _pct(toks, summary.total)
        sty = _PROVIDER_STYLES.get(prov, "white")
        add_parts((f"{prov:<12}", f"bold {sty}"),
                  (f"{fmt_compact(toks):>10} tokens  ", C_NUM),
                  (bar(pct / 100, bar_w), sty),
                  (f"  {pct:5.1f}%", C_NUM))
    add("")

    add("TOP MODELS", C_HEAD)
    add("")
    add_parts((f"{'MODEL':<34}", C_LABEL),
              (f"{'REQUESTS':>10}  {'TOKENS':>10}", C_LABEL))
    add("─" * min(inner, 56), C_LABEL)
    top = sorted(summary.by_model.items(), key=lambda kv: -kv[1]["tokens"])[:5]
    rest_tokens = sum(v["tokens"] for _, v in
                      sorted(summary.by_model.items(), key=lambda kv: -kv[1]["tokens"])[5:])
    rest_reqs = sum(v["requests"] for _, v in
                    sorted(summary.by_model.items(), key=lambda kv: -kv[1]["tokens"])[5:])
    for model, vals in top:
        add_parts((f"{model[:33]:<34}", "white"),
                  (f"{fmt_tokens(vals['requests']):>10}  ", C_NUM),
                  (f"{fmt_compact(vals['tokens']):>10}", C_ACCENT))
    if rest_tokens:
        add_parts((f"{'Other':<34}", "white"),
                  (f"{fmt_tokens(rest_reqs):>10}  ", C_NUM),
                  (f"{fmt_compact(rest_tokens):>10}", C_ACCENT))
    add("")

    add("TOKEN DISTRIBUTION", C_HEAD)
    add("")
    # Cached tokens are a *subset* of input (prompt-cache reads), not
    # an additive third slice — presenting them as shares of
    # input+output+cached would double-count. Split input honestly:
    # cached-within-input vs fresh input, plus output. Shares are of
    # TOTAL (= fresh + cached + output), so they sum to 100%.
    if summary.cached_known and summary.cached_tokens <= summary.input_tokens:
        dist = [
            ("CACHED*", summary.cached_tokens),
            ("INPUT", summary.input_tokens - summary.cached_tokens),
            ("OUTPUT", summary.output_tokens),
        ]
        foot = "* cached = prompt-cache reads, counted within INPUT"
    else:
        dist = [("INPUT", summary.input_tokens), ("OUTPUT", summary.output_tokens)]
        foot = None
    for label, val in dist:
        pct = _pct(val, summary.total)
        sty = _BAR_STYLES.get(label, "white")
        add_parts((f"{label:<9}", f"bold {sty}"),
                  (bar(pct / 100, bar_w + 4), sty),
                  (f"  {pct:5.1f}%", C_NUM))
    if foot:
        add(f"  {foot}", C_LABEL)
    add("")

    add("USAGE", C_HEAD)
    add("")
    two_col("TODAY", f"{fmt_compact(summary.today)} tokens")
    two_col("LAST 7 DAYS", f"{fmt_compact(summary.last7)} tokens")
    two_col("THIS MONTH", f"{fmt_compact(summary.month)} tokens")
    two_col("ALL TIME", f"{fmt_compact(summary.total)} tokens")

    subtitle = (
        f"Atlas Token Analytics · {summary.requests:,} requests with token records"
        + (f" · since {data.earliest:%Y-%m-%d}" if data.earliest else "")
        + f" · Updated {time.strftime('%H:%M:%S')}"
    )
    return Panel(body, title=Text("ATLAS / TOKEN USAGE", style="bold cyan"), subtitle=subtitle,
                 border_style="cyan",
                 box=_panel_box(), expand=False, width=width)


def _panel_box():
    from rich import box

    return box.ROUNDED


def dispatch(args: Any = None) -> int:
    """`atlas tokens` — single dashboard, no subcommands."""
    try:
        repo_root = _find_repo_root()
    except RuntimeError as exc:
        CONSOLE.print(f"[red]{exc}[/red]")
        return 1
    now = datetime.now()
    data = collect_usage(repo_root, now=now)
    provider = active_provider(repo_root)
    summary = summarize(data, provider, now=now)
    CONSOLE.print(render(summary, data, provider))
    if data.files_scanned == 0:
        CONSOLE.print("[dim]No proxy log found — start the proxy to record usage.[/dim]")
    elif data.token_records == 0 and data.requests_seen:
        CONSOLE.print(
            f"[dim]Token counts are recorded only in the current log file; "
            f"{data.requests_seen:,} earlier requests predate token logging.[/dim]"
        )
    return 0
