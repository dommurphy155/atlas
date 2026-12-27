"""In-place download progress + installation stages (pure stdlib).

The selector / local-install flow can run before the project venv
exists, so this must not depend on rich/textual (selector.py has the
same constraint).  Rendering is plain ANSI:

- TTY: one block redrawn in place — stage list ``[✓]/[▶]/[ ]`` plus a
  single download bar (current file, and an overall bar when several
  files).  No repeated lines in the scrollback.
- non-TTY (pipe/log): no ANSI, no spam — one line per stage
  transition, a progress line at most every ``non_tty_interval``
  seconds (or each 10% bucket), and the final line.
- Unknown total (no Content-Length / catalogue size): bytes, speed
  and elapsed only — never a fabricated percentage or ETA.
- Resize-safe: terminal width is re-read on every frame and lines are
  truncated to fit, so a resize never wraps the block into garbage.

Feed it the progress-event dicts the installer/deployment already
emit (``state``/``stage``/``done_bytes``/``total_bytes``/
``speed_bps``/``eta_seconds``/``file``/``file_index``/``file_count``/
``file_done_bytes``/``file_total_bytes``); it is a drop-in
``progress_cb``.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import time

DEFAULT_STAGES = (
    ("runtime", "Install llama.cpp runtime"),
    ("download", "Download model"),
    ("verify", "Verify checksum"),
    ("install", "Register model"),
)
RUNTIME_STAGES = (("runtime", "Install llama.cpp runtime"),)

_MARKERS = {"done": "[✓]", "active": "[▶]", "pending": "[ ]",
            "skipped": "[✓]", "failed": "[!]"}
_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def format_bytes(n) -> str:
    if n is None:
        return "unknown size"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def format_clock(seconds) -> str:
    if seconds is None:
        return "--:--"
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def bar(fraction, width: int = 24, tick: int = 0) -> str:
    """``████░░░░`` for a known fraction; an indeterminate sliding
    block when ``fraction`` is None (unknown total — no fake %)."""
    width = max(4, int(width))
    if fraction is None:
        seg = max(2, width // 4)
        pos = tick % max(1, width - seg + 1)
        cells = ["░"] * width
        for i in range(pos, pos + seg):
            cells[i] = "█"
        return "".join(cells)
    frac = max(0.0, min(1.0, float(fraction)))
    filled = int(round(frac * width))
    return "█" * filled + "░" * (width - filled)


def _truncate(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    return text[:width - 1] + "…"


def _shorten_name(name: str, width: int) -> str:
    if len(name) <= width:
        return name
    if width < 8:
        return _truncate(name, width)
    keep = width - 1
    head = keep // 2
    return name[:head] + "…" + name[-(keep - head):]


def progress_line(label: str, done, total, speed_bps=None,
                  eta_seconds=None, elapsed_seconds=None,
                  width: int = 80, tick: int = 0) -> str:
    """One bar line fitted to ``width``.

    Known total: ``label ████░░ 42%  1.2 GB/2.9 GB  18.0 MB/s  ETA 1:35``
    Unknown:     ``label ⠋ ██░░  1.2 GB  18.0 MB/s  0:42 elapsed``
    Narrow terminals drop ETA, then speed, then shrink label/bar —
    the percentage and byte counts are the last things to go.
    """
    width = max(20, int(width))
    known = bool(total)
    fraction = (done or 0) / total if known else None
    stats = []
    if known:
        stats.append(f"{100 * min(1.0, fraction):.0f}%")
        stats.append(f"{format_bytes(done)}/{format_bytes(total)}")
    elif done is not None:
        stats.append(format_bytes(done))
    speed = f"{format_bytes(speed_bps)}/s" if speed_bps else None
    eta = f"ETA {format_clock(eta_seconds)}" \
        if known and eta_seconds is not None \
        and (done or 0) < total else None
    elapsed = f"{format_clock(elapsed_seconds)} elapsed" \
        if not known and elapsed_seconds is not None else None
    extras = [x for x in (speed, eta or elapsed) if x]
    spinner = "" if known else _SPINNER[tick % len(_SPINNER)] + " "

    # Try richest layout first; drop extras before mangling the bar.
    for drop in range(len(extras) + 1):
        parts = stats + extras[:len(extras) - drop]
        suffix = "  ".join(parts)
        # label + space + spinner + bar + two spaces + suffix
        room = width - len(suffix) - len(spinner) - 3
        if room < 14:  # bar(>=8) + some label
            continue
        bar_width = max(8, min(32, room - min(len(label), 28) - 1))
        label_width = room - bar_width - 1
        if label_width < 4:
            bar_width = max(8, room - 5)
            label_width = room - bar_width - 1
        shown = _shorten_name(label, max(0, label_width)) if label else ""
        line = f"{shown} {spinner}{bar(fraction, bar_width, tick)}"
        if suffix:
            line += f"  {suffix}"
        return _truncate(line.strip(), width)
    # Extremely narrow: stats only, truncated.
    return _truncate("  ".join(stats) or label, width)


def _enable_windows_vt(stream) -> bool:
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


class InstallProgress:
    """Stage list + download bar, redrawn in place on a TTY.

    Usage::

        progress = InstallProgress()          # or RUNTIME_STAGES
        try:
            deploy(..., progress_cb=progress)
        except Cancelled:
            progress.cancelled(); raise
        except Exception as exc:
            progress.fail(str(exc)); raise
        progress.finish()
    """

    def __init__(self, stages=DEFAULT_STAGES, stream=None, *,
                 tty: bool | None = None, interval: float = 0.1,
                 non_tty_interval: float = 5.0, clock=time.monotonic,
                 width_fn=None, colour: bool | None = None):
        self.stream = stream if stream is not None else sys.stdout
        if tty is None:
            try:
                tty = bool(self.stream.isatty())
            except Exception:
                tty = False
        self.tty = bool(tty) and _enable_windows_vt(self.stream)
        self.interval = interval
        self.non_tty_interval = non_tty_interval
        self._clock = clock
        self._width_fn = width_fn or (
            lambda: shutil.get_terminal_size((80, 24)).columns)
        if colour is None:
            colour = self.tty and not os.environ.get("NO_COLOR") \
                and os.environ.get("TERM") != "dumb"
        self.colour = bool(colour) and self.tty
        self._stages = [{"key": k, "label": label, "status": "pending",
                         "detail": None} for k, label in stages]
        # Per-stage completion 0..1 for the TRUE overall bar: every
        # stage (runtime/download/verify/register) weights equally,
        # download stages fill from real bytes. Monotonic — a later
        # phase resetting its byte counter can never drag overall
        # backwards, and 100% only when every stage is done.
        self._stage_fraction: dict[str, float] = {}
        self._event: dict | None = None     # latest download event
        self._drawn = 0                     # lines in the live block
        self._last_render = None
        self._tick = 0
        self._closed = False
        self._non_tty_bucket = None
        self._non_tty_last = None
        self._non_tty_file = None

    # -- stage state ---------------------------------------------------
    def _stage(self, key):
        return next((s for s in self._stages if s["key"] == key), None)

    def set_stage(self, key: str, status: str = "active",
                  detail: str | None = None) -> None:
        stage = self._stage(key)
        if stage is None:
            return
        if status == "active":
            # Anything still pending before this stage was not needed
            # (e.g. runtime already installed) — mark it done, honestly
            # labelled, instead of leaving it spinning forever.
            for earlier in self._stages:
                if earlier is stage:
                    break
                if earlier["status"] == "active":
                    earlier["status"] = "done"
                elif earlier["status"] == "pending":
                    earlier["status"] = "skipped"
                    earlier["detail"] = earlier["detail"] or "already done"
            if stage["status"] != "done":
                stage["status"] = "active"
        else:
            stage["status"] = status
        if stage["status"] in ("done", "skipped"):
            self._stage_fraction[key] = 1.0
        if detail is not None:
            stage["detail"] = detail
        self._render(force=True)

    def _complete_through(self, key: str) -> None:
        for stage in self._stages:
            if stage["status"] in ("pending", "active"):
                stage["status"] = "done"
                self._stage_fraction[stage["key"]] = 1.0
            if stage["key"] == key:
                break

    # -- event intake ----------------------------------------------------
    def __call__(self, event) -> None:
        if self._closed or not isinstance(event, dict):
            return
        state = str(event.get("state") or "")
        stage_key = event.get("stage")
        if state == "installing_runtime":
            stage_key = stage_key or "runtime"
            self.set_stage(stage_key, "active",
                           event.get("detail") or (
                               f"backend {event['backend']}"
                               if event.get("backend") else None))
            return
        if state == "downloading":
            stage_key = stage_key or (
                "runtime" if event.get("backend") else "download")
            self._event = event
            done_b, total_b = event.get("done_bytes"), event.get("total_bytes")
            if total_b and done_b is not None:
                frac = max(0.0, min(1.0, done_b / total_b))
                # Cap below 1: bytes done != stage done (verify etc).
                frac = min(frac, 0.99)
                prev = self._stage_fraction.get(stage_key, 0.0)
                self._stage_fraction[stage_key] = max(prev, frac)
            stage = self._stage(stage_key)
            if stage is not None and stage["status"] != "active":
                self.set_stage(stage_key, "active", event.get("detail"))
            elif event.get("detail") and stage is not None:
                stage["detail"] = event["detail"]
            self._render()
            return
        if state in ("verifying", "installing", "loading", "registering"):
            key = stage_key or {"verifying": "verify",
                                "installing": "install",
                                "registering": "install",
                                "loading": "install"}[state]
            # A sub-step of the runtime stage (extract/smoke) arrives
            # with stage="runtime" + detail; it must not light up the
            # model verify/install stages.
            if self._stage(key) is not None:
                if stage_key and event.get("detail"):
                    self.set_stage(key, "active", event["detail"])
                else:
                    # Download finished before verify/register begins.
                    self._complete_through("download") \
                        if key != "runtime" else None
                    self.set_stage(key, "active", event.get("detail"))
            return
        if state in ("ready", "done", "complete"):
            if stage_key and self._stage(stage_key) is not None \
                    and stage_key != self._stages[-1]["key"]:
                self._complete_through(stage_key)
                self._render(force=True)
            else:
                self.finish()
            return
        if state in ("error", "failed"):
            self.fail(event.get("error") or event.get("message"))
            return
        if state == "cancelled":
            self.cancelled(event.get("message"))
            return
        if state in ("skipped", "stage_done") and stage_key \
                and self._stage(stage_key) is not None:
            self.set_stage(stage_key,
                           "skipped" if state == "skipped" else "done",
                           event.get("detail"))
            return
        if stage_key and self._stage(stage_key) is not None:
            self.set_stage(stage_key, "active", event.get("detail"))

    # -- final states ------------------------------------------------------
    def finish(self, message: str | None = None) -> None:
        if self._closed:
            return
        for stage in self._stages:
            if stage["status"] == "active":
                stage["status"] = "done"
                self._stage_fraction[stage["key"]] = 1.0
            elif stage["status"] == "pending":
                stage["status"] = "skipped"
                self._stage_fraction[stage["key"]] = 1.0
                stage["detail"] = stage["detail"] or "not needed"
        self._close_block(message)

    def fail(self, message: str | None = None) -> None:
        if self._closed:
            return
        if not any(s["status"] == "active" for s in self._stages):
            for stage in self._stages:
                if stage["status"] == "pending":
                    stage["status"] = "active"
                    break
        for stage in self._stages:
            if stage["status"] == "active":
                stage["status"] = "failed"
                if message:
                    stage["detail"] = _truncate(str(message), 60)
                break
        self._close_block(None)

    def cancelled(self, message: str | None = None) -> None:
        if self._closed:
            return
        if not any(s["status"] == "active" for s in self._stages):
            for stage in self._stages:
                if stage["status"] == "pending":
                    stage["status"] = "active"
                    break
        for stage in self._stages:
            if stage["status"] == "active":
                stage["status"] = "failed"
                stage["detail"] = message or \
                    "cancelled — partial download kept, re-run to resume"
                break
        self._close_block(None)

    def note(self, message: str) -> None:
        """Print a line without corrupting the live block."""
        if self.tty and self._drawn and not self._closed:
            self._erase_block()
            self._write(str(message) + "\n")
            self._render(force=True)
        else:
            self._write(str(message) + "\n")

    def close(self) -> None:
        if not self._closed:
            self.finish()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            if exc_type.__name__ == "Cancelled" or \
                    issubclass(exc_type, KeyboardInterrupt):
                self.cancelled()
            else:
                self.fail(str(exc) if exc else None)
        else:
            self.finish()
        return False

    # -- rendering ---------------------------------------------------------
    def _width(self) -> int:
        try:
            return max(20, min(80, int(self._width_fn())))
        except Exception:
            return 80

    def render_lines(self, width: int | None = None) -> list[str]:
        """Plain-text block (no ANSI) — also what tests assert on."""
        width = max(20, min(80, width)) if width else self._width()
        lines = []
        for stage in self._stages:
            line = f"{_MARKERS[stage['status']]} {stage['label']}"
            if stage["detail"]:
                line += f" — {stage['detail']}"
            lines.append(_truncate(line, width - 1))
        lines.extend(self._bar_lines(width - 1))
        return lines

    def overall_fraction(self) -> float:
        """Aggregate across ALL stages, monotonic, 1.0 only at true
        completion (every stage done/skipped)."""
        if not self._stages:
            return 1.0
        total = 0.0
        for stage in self._stages:
            if stage["status"] in ("done", "skipped"):
                total += 1.0
            else:
                total += self._stage_fraction.get(stage["key"], 0.0)
        frac = total / len(self._stages)
        if frac >= 1.0 and not all(
                s["status"] in ("done", "skipped")
                for s in self._stages):
            frac = 0.99
        return max(0.0, min(1.0, frac))

    def _bar_lines(self, width: int) -> list[str]:
        event = self._event
        if not event:
            return []
        done, total = event.get("done_bytes"), event.get("total_bytes")
        file_done = event.get("file_done_bytes")
        file_total = event.get("file_total_bytes")
        count = event.get("file_count") or 1
        index = event.get("file_index") or 1
        name = event.get("file") or event.get("backend") or "download"
        speed, eta = event.get("speed_bps"), event.get("eta_seconds")
        elapsed = event.get("elapsed_seconds")
        lines = []
        # Per-file bar: real bytes/speed/ETA for the current file.
        label = f"{name} ({index}/{count})" \
            if count and int(count) > 1 else name
        lines.append("  " + progress_line(
            label,
            file_done if file_done is not None else done,
            file_total if file_total is not None else total,
            speed, eta, elapsed, width - 2, self._tick))
        # Overall bar: aggregate across every install stage
        # (runtime+download+verify+register), NOT this phase's bytes
        # — phase byte counters reset and previously showed a fake
        # 100% mid-install. % only; bytes belong to the file bar.
        if len(self._stages) > 1:
            frac = self.overall_fraction()
            pct = f"{100 * frac:.0f}%"
            bar_w = max(8, min(32, width - 2 - len("overall") - 1
                               - len(pct) - 2))
            lines.append(f"  overall {bar(frac, bar_w, self._tick)}"
                         f"  {pct}")
        return lines

    def _colourise(self, line: str) -> str:
        if not self.colour:
            return line
        line = line.replace("[✓]", "\x1b[32m[✓]\x1b[0m", 1)
        line = line.replace("[▶]", "\x1b[36m[▶]\x1b[0m", 1)
        line = line.replace("[!]", "\x1b[31m[!]\x1b[0m", 1)
        return re.sub(r"[█░]+", lambda m: f"\x1b[36m{m.group(0)}\x1b[0m",
                      line, count=1)

    def _write(self, text: str) -> None:
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            pass  # a dead pipe must never kill the download

    def _erase_block(self) -> None:
        if not self._drawn:
            return
        out = "\r"
        if self._drawn > 1:
            out += f"\x1b[{self._drawn - 1}A"
        for i in range(self._drawn):
            out += "\x1b[2K"
            if i < self._drawn - 1:
                out += "\r\n"
        if self._drawn > 1:
            out += f"\r\x1b[{self._drawn - 1}A"
        else:
            out += "\r"
        self._write(out)
        self._drawn = 0

    def _render(self, force: bool = False) -> None:
        if self._closed:
            return
        now = self._clock()
        if not self.tty:
            self._render_non_tty(now, force)
            return
        if not force and self._last_render is not None \
                and now - self._last_render < self.interval:
            return
        self._last_render = now
        self._tick += 1
        # In-place even across a resize (frames are truncated to
        # width-1, re-read every frame): abandoning the block like
        # the selector would spam a copy per resize frame at 10fps.
        lines = [self._colourise(line) for line in self.render_lines()]
        out = []
        if self._drawn:
            out.append("\r")
            if self._drawn > 1:
                out.append(f"\x1b[{self._drawn - 1}A")
        for i, line in enumerate(lines):
            out.append("\x1b[2K" + line)
            if i < len(lines) - 1:
                out.append("\r\n")
        # Block shrank (bar line gone): clear the leftover rows below.
        for _ in range(len(lines), self._drawn):
            out.append("\r\n\x1b[2K")
        if self._drawn > len(lines):
            out.append(f"\r\x1b[{self._drawn - len(lines)}A")
        self._write("".join(out))
        self._drawn = len(lines)

    def _render_non_tty(self, now: float, force: bool) -> None:
        # Stage transitions always print (once each — set_stage calls
        # with force); download progress is periodic, never per-chunk.
        event = self._event
        stage_lines = [f"{_MARKERS[s['status']]} {s['label']}"
                       + (f" — {s['detail']}" if s["detail"] else "")
                       for s in self._stages
                       if s["status"] in ("active", "done", "failed",
                                          "skipped")]
        printed = getattr(self, "_non_tty_stages", None)
        if printed is None:
            printed = self._non_tty_stages = set()
        for line in stage_lines:
            # Key on label+status so detail churn cannot spam lines.
            key = line.split(" — ")[0]
            if key not in printed:
                printed.add(key)
                self._write(line + "\n")
        if not event or (not force and self._non_tty_last is not None
                         and now - self._non_tty_last
                         < self.non_tty_interval
                         and not self._bucket_changed(event)):
            return
        if not force and self._non_tty_last is not None \
                and now - self._non_tty_last < 1.0 \
                and event.get("file") == self._non_tty_file:
            return  # hard floor: never more than ~1 line/sec
        self._non_tty_last = now
        self._non_tty_file = event.get("file")
        self._tick += 1
        for line in self._bar_lines(80):
            text = line.strip()
            if text != getattr(self, "_non_tty_bar", None):
                self._non_tty_bar = text
                self._write(text + "\n")

    def _bucket_changed(self, event) -> bool:
        total, done = event.get("total_bytes"), event.get("done_bytes")
        if not total or done is None:
            return False
        bucket = int(10 * min(1.0, done / total))
        if bucket != self._non_tty_bucket:
            self._non_tty_bucket = bucket
            return True
        return False

    def _close_block(self, message: str | None) -> None:
        if self.tty:
            self._render(force=True)
            self._write("\n")
            self._drawn = 0
        else:
            # Final bar first, then the stage summary (once;
            # never-reached pending stages stay out of the log).
            if self._event:
                for line in self._bar_lines(80):
                    text = line.strip()
                    if text != getattr(self, "_non_tty_bar", None):
                        self._non_tty_bar = text
                        self._write(text + "\n")
            if not hasattr(self, "_non_tty_stages"):
                self._non_tty_stages = set()
            for stage in self._stages:
                if stage["status"] == "pending":
                    continue
                line = f"{_MARKERS[stage['status']]} {stage['label']}"
                if stage["detail"]:
                    line += f" — {stage['detail']}"
                key = line.split(" — ")[0]
                if key not in getattr(self, "_non_tty_stages", set()):
                    self._non_tty_stages.add(key)
                    self._write(line + "\n")
        if message:
            self._write(str(message) + "\n")
        self._closed = True


__all__ = ["DEFAULT_STAGES", "RUNTIME_STAGES", "InstallProgress",
           "bar", "format_bytes", "format_clock", "progress_line"]
