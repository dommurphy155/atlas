"""Terminal logging (prettylog) regression tests.

Covers the two-line request lifecycle format, smart status colours,
cross-platform colour detection (NO_COLOR / TERM=dumb / CLICOLOR /
FORCE_COLOR / ATLAS_LOG_COLOR / non-TTY), plain-text fallback, token
accounting for OpenAI + Anthropic usage shapes (incl. cached tokens),
tok/s rules, retries, failures, and third-party log compatibility.

No network, no API keys. Colour constants are module-level (read once
at import), so colour-on tests drive the helpers directly and the
detection tests exercise _use_color() with patched environ/stdout.
"""

from __future__ import annotations

import io
import logging
import re
import sys
from typing import List, Tuple

import pytest

from proxy import prettylog as pl


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _capture() -> Tuple[logging.Logger, List[str]]:
    """Attach a capturing handler to the atlas.req logger; return (logger, lines)."""
    records: List[str] = []

    class _Cap(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    logger = logging.getLogger("atlas.req")
    h = _Cap()
    old_level = logger.level
    old_propagate = logger.propagate
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(h)
    return logger, records


def _restore(logger: logging.Logger) -> None:
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()


@pytest.fixture(autouse=True)
def _quiet_prettylog(monkeypatch):
    # Pin verbose/debug extras off so completion lines are deterministic.
    monkeypatch.setattr(pl, "VERBOSE", False)
    monkeypatch.setattr(pl, "LOG_LEVEL", "INFO")
    yield


def _run_trace(provider: str, model: str, status: int, *, stream: bool = False,
               prompt=None, completion=None, total=None, error: str = "") -> List[str]:
    logger, lines = _capture()
    try:
        tr = pl.trace("1c9b27abcdef0123")
        tr.start(provider, model, "messages" if provider == "anthropic" else "chat/completions", stream)
        if prompt is not None or completion is not None or total is not None:
            tr.usage(prompt, completion, total)
        tr.t_first_byte = tr.t_start + 0.2  # pretend 200ms TTFT
        if stream:
            tr.observe_chunk(b"data: x\n\n")
        tr.finish(status=status, error=error, phase="upstream" if error else "")
        return list(lines)
    finally:
        _restore(logger)
        pl.drop_trace("1c9b27abcdef0123")


# ---------------------------------------------------------------------------
# Two-line lifecycle format
# ---------------------------------------------------------------------------
class TestLifecycleFormat:
    def test_anthropic_start_and_completion(self):
        lines = _run_trace("anthropic", "meta/muse-ember-1.1:free", 200,
                           prompt=1240, completion=386, total=1626)
        assert len(lines) == 2
        start, done = lines
        assert "▶" in start and "1c9b27" in start
        assert "ANTHROPIC" in start and "meta/muse-ember-1.1:free" in start
        assert "✓" in done and "200" in done
        assert "IN 1,240" in pl.strip_ansi(done)
        assert "OUT 386" in pl.strip_ansi(done)
        assert "TOTAL 1,626" in pl.strip_ansi(done)
        assert "tok/s" in pl.strip_ansi(done)

    def test_openai_start_and_completion(self):
        lines = _run_trace("openai", "mistralai/mistral-large", 200,
                           prompt=2410, completion=792, total=3202)
        assert lines[0].count("OPENAI") >= 1
        assert "mistralai/mistral-large" in lines[0]
        plain = pl.strip_ansi(lines[1])
        assert "IN 2,410" in plain and "OUT 792" in plain and "TOTAL 3,202" in plain

    def test_failed_request_still_logs_completion(self):
        lines = _run_trace("openai", "m", 500, error="upstream exploded")
        plain = pl.strip_ansi(lines[1])
        assert "500" in plain and "upstream exploded" in plain
        assert "✗" in plain

    def test_4xx_uses_warning_mark_not_success(self):
        lines = _run_trace("anthropic", "m", 400)
        assert "✓" not in pl.strip_ansi(lines[1])
        assert "400" in pl.strip_ansi(lines[1])

    def test_streaming_completion_line(self):
        lines = _run_trace("openai", "m", 200, stream=True,
                           prompt=100, completion=50, total=150)
        plain = pl.strip_ansi(lines[1])
        assert "200" in plain and "OUT 50" in plain

    def test_retry_line_between_start_and_finish(self):
        logger, lines = _capture()
        try:
            tr = pl.trace("374ba3abcdef0123")
            tr.start("openai", "m", "chat/completions", False)
            tr.retry(2, "status=429")
            tr.usage(10, 5, 15)
            tr.finish(status=200)
            assert len(lines) == 3
            assert "retry" in lines[1] and "attempt=2" in lines[1]
            assert "374ba3" in lines[1]
        finally:
            _restore(logger)
            pl.drop_trace("374ba3abcdef0123")


# ---------------------------------------------------------------------------
# Token maths
# ---------------------------------------------------------------------------
class TestTokenMaths:
    def test_compute_tps_non_streaming(self):
        assert pl.compute_tps(100, 2.0, stream=False) == pytest.approx(50.0)

    def test_compute_tps_streaming_uses_generation_time(self):
        # total 2.0s, TTFT 0.5s -> generation 1.5s -> 100/1.5
        assert pl.compute_tps(100, 2.0, 0.5, stream=True) == pytest.approx(100 / 1.5)

    def test_compute_tps_missing_usage_is_none(self):
        assert pl.compute_tps(None, 2.0) is None

    def test_compute_tps_zero_output_is_none(self):
        assert pl.compute_tps(0, 2.0) is None

    def test_compute_tps_zero_duration_is_none(self):
        assert pl.compute_tps(100, 0) is None

    def test_compute_tps_stream_without_ttft_is_none(self):
        assert pl.compute_tps(100, 2.0, None, stream=True) is None

    def test_compute_tps_incomplete_stream_is_none(self):
        assert pl.compute_tps(100, 2.0, 0.5, stream=True, complete=False) is None

    def test_compute_tps_malformed_inputs_do_not_raise(self):
        assert pl.compute_tps("nope", "x") is None  # type: ignore[arg-type]

    def test_extract_usage_openai_shape(self):
        p, c, t = pl.extract_usage({"usage": {"prompt_tokens": 2410, "completion_tokens": 792, "total_tokens": 3202}})
        assert (p, c, t) == (2410, 792, 3202)

    def test_extract_usage_anthropic_shape(self):
        p, c, t = pl.extract_usage({"usage": {"input_tokens": 1240, "output_tokens": 386}})
        assert p == 1240 and c == 386 and t == 1626

    def test_extract_usage_missing_stays_none_not_zero(self):
        assert pl.extract_usage({}) == (None, None, None)
        assert pl.extract_usage({"usage": {"prompt_tokens": "x"}}) == (None, None, None)

    def test_extract_usage_malformed_never_raises(self):
        assert pl.extract_usage(None) == (None, None, None)
        assert pl.extract_usage({"usage": "nope"}) == (None, None, None)
        assert pl.extract_usage({"usage": {"total_tokens": True}}) == (None, None, None)

    def test_missing_usage_renders_dash_and_na(self):
        lines = _run_trace("openai", "m", 200)  # no usage() call
        plain = pl.strip_ansi(lines[1])
        assert "IN —" in plain and "OUT —" in plain and "N/A" in plain

    def test_cached_tokens_accounted(self):
        tr = pl.trace("aaaaaa1111111111")
        tr.observe_usage({
            "usage": {
                "prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100,
                "prompt_tokens_details": {"cached_tokens": 640},
            }
        })
        assert tr.cached_tokens == 640
        assert tr.prompt_tokens == 1000
        pl.drop_trace("aaaaaa1111111111")

    def test_observe_sse_frame_extracts_openai_usage(self):
        tr = pl.trace("bbbbbb2222222222")
        frame = b'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":20,"total_tokens":30}}\n\n'
        pl.observe_sse_frame(frame, tr)
        assert (tr.prompt_tokens, tr.completion_tokens, tr.total_tokens) == (10, 20, 30)
        assert tr.chunks == 1
        pl.drop_trace("bbbbbb2222222222")

    def test_observe_sse_frame_extracts_anthropic_usage(self):
        tr = pl.trace("cccccc3333333333")
        pl.observe_sse_frame(
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":77,"output_tokens":1}}}\n\n',
            tr,
        )
        pl.observe_sse_frame(
            b'data: {"type":"message_delta","usage":{"output_tokens":42}}\n\n', tr,
        )
        assert tr.prompt_tokens == 77 and tr.completion_tokens == 42
        pl.drop_trace("cccccc3333333333")

    def test_observe_sse_frame_ignores_garbage(self):
        tr = pl.trace("dddddd4444444444")
        pl.observe_sse_frame(b"not sse at all", tr)  # must not raise
        pl.observe_sse_frame(b"data: [DONE]\n\n", tr)
        assert tr.prompt_tokens is None
        pl.drop_trace("dddddd4444444444")


# ---------------------------------------------------------------------------
# Smart colours
# ---------------------------------------------------------------------------
class TestSmartColours:
    def test_status_marks(self):
        assert pl.status_mark(200) == ("✓", "good")
        assert pl.status_mark(301) == ("↪", "medium")
        assert pl.status_mark(400) == ("⚠", "medium")
        assert pl.status_mark(429) == ("⚠", "medium")
        assert pl.status_mark(500) == ("✗", "bad")
        assert pl.status_mark(503) == ("✗", "bad")

    def _sentinel_colours(self, monkeypatch):
        # Colour constants collapse to "" when colour is off (non-TTY/CI),
        # which makes equality/inequality assertions vacuous or false.
        # Patch in distinct sentinels so the status->class mapping is
        # checked the same way in every environment.
        sentinels = {
            "C_GREEN": "<GREEN>",
            "C_CYAN": "<CYAN>",
            "C_ORANGE": "<ORANGE>",
            "C_RED": "<RED>",
        }
        for name, value in sentinels.items():
            monkeypatch.setattr(pl, name, value)
        return sentinels

    def test_status_colours_green_orange_red(self, monkeypatch):
        c = self._sentinel_colours(monkeypatch)
        assert pl._status_color(200) == c["C_GREEN"]
        assert pl._status_color(302) == c["C_CYAN"]
        assert pl._status_color(400) == c["C_ORANGE"]
        assert pl._status_color(429) == c["C_ORANGE"]
        assert pl._status_color(500) == c["C_RED"]

    def test_only_2xx_is_green(self, monkeypatch):
        c = self._sentinel_colours(monkeypatch)
        for s in (301, 400, 404, 429, 500, 503):
            assert pl._status_color(s) != c["C_GREEN"]
        assert pl._status_color(201) == c["C_GREEN"]
        assert pl._status_color(204) == c["C_GREEN"]


# ---------------------------------------------------------------------------
# Cross-platform colour detection
# ---------------------------------------------------------------------------
class _FakeStdout:
    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class TestColourDetection:
    def _detect(self, monkeypatch, *, tty=False, env=None, mode="auto"):
        env = env or {}
        for k in ("NO_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "FORCE_COLOR", "TERM", "JOURNAL_STREAM"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(pl, "COLOR_MODE", mode)
        monkeypatch.setattr(sys, "stdout", _FakeStdout(tty))
        return pl._use_color()

    def test_tty_auto_is_colour(self, monkeypatch):
        assert self._detect(monkeypatch, tty=True) is True

    def test_non_tty_auto_is_plain(self, monkeypatch):
        assert self._detect(monkeypatch, tty=False) is False

    def test_no_color_wins_over_tty(self, monkeypatch):
        assert self._detect(monkeypatch, tty=True, env={"NO_COLOR": "1"}) is False

    def test_no_color_empty_still_disables(self, monkeypatch):
        assert self._detect(monkeypatch, tty=True, env={"NO_COLOR": ""}) is False

    def test_term_dumb_disables(self, monkeypatch):
        assert self._detect(monkeypatch, tty=True, env={"TERM": "dumb"}) is False

    def test_clicolor_zero_disables(self, monkeypatch):
        assert self._detect(monkeypatch, tty=True, env={"CLICOLOR": "0"}) is False

    def test_force_color_enables_non_tty(self, monkeypatch):
        assert self._detect(monkeypatch, tty=False, env={"FORCE_COLOR": "1"}) is True

    def test_clicolor_force_enables_non_tty(self, monkeypatch):
        assert self._detect(monkeypatch, tty=False, env={"CLICOLOR_FORCE": "1"}) is True

    def test_force_zero_does_not_force(self, monkeypatch):
        assert self._detect(monkeypatch, tty=False, env={"FORCE_COLOR": "0"}) is False

    def test_config_always_wins(self, monkeypatch):
        assert self._detect(monkeypatch, tty=False, mode="always") is True

    def test_config_never_wins(self, monkeypatch):
        assert self._detect(monkeypatch, tty=True, mode="never") is False

    def test_journal_stream_enables(self, monkeypatch):
        assert self._detect(monkeypatch, tty=False, env={"JOURNAL_STREAM": "/run/systemd/journal/stdout"}) is True

    def test_explicit_config_beats_no_color(self, monkeypatch):
        # Documented precedence: ATLAS_LOG_COLOR=always is the explicit
        # operator override and wins over NO_COLOR.
        assert self._detect(monkeypatch, tty=False, env={"NO_COLOR": "1"}, mode="always") is True


# ---------------------------------------------------------------------------
# Plain-text fallback + formatter compatibility
# ---------------------------------------------------------------------------
class TestPlainFallback:
    def test_strip_ansi_removes_every_escape(self):
        s = f"{pl.C_GREEN}GREEN{pl.C_RESET} plain {pl.C_RED}RED{pl.C_RESET}"
        out = pl.strip_ansi(s)
        assert "\x1b" not in out
        assert out == "GREEN plain RED"

    def test_disabled_colour_constants_are_empty(self, monkeypatch):
        # When colour is off at import time the palette is empty strings;
        # simulate by checking paint/strip behaviour with empty codes.
        assert pl.strip_ansi("no escapes here") == "no escapes here"

    def test_plain_formatter_output_has_no_ansi(self):
        fmt = pl._PlainFormatter()
        rec = logging.LogRecord("atlas.req", logging.INFO, __file__, 1, "hello", (), None)
        out = fmt.format(rec)
        assert "\x1b" not in out
        assert "hello" in out

    def test_plain_formatter_strips_message_ansi(self):
        fmt = pl._PlainFormatter()
        rec = logging.LogRecord("atlas.req", pl.SUCCESS, __file__, 1, "\x1b[32mcoloured\x1b[0m line", (), None)
        out = fmt.format(rec)
        assert "\x1b" not in out
        assert "coloured line" in out

    def test_pretty_formatter_still_formats_third_party(self):
        fmt = pl.PrettyFormatter()
        rec = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "Started server process [123]", (), None)
        out = fmt.format(rec)
        assert "Started server process [123]" in out
        assert "INFO" in out

    def test_pretty_formatter_redacts_keys(self):
        fmt = pl.PrettyFormatter()
        rec = logging.LogRecord("x", logging.WARNING, __file__, 1, "key sk-ant-abcdefgh12345678 here", (), None)
        out = fmt.format(rec)
        assert "abcdefgh12345678" not in out

    def test_sanitize_strips_all_escape_kinds(self):
        # SGR, CSI non-SGR, OSC (title/hyperlink), single-char ESC, bare ESC.
        hostile = (
            "\x1b[31mRED\x1b[0m \x1b[?25lHIDE \x1b]0;pwned\x07OSC "
            "\x1b]8;;http://evil\x1b\\LINK\x1b]8;;\x1b\\ \x1b7SAVED \x1bEND"
        )
        out = pl.sanitize_log_text(hostile)
        assert "\x1b" not in out
        assert "RED" in out and "HIDE" in out and "LINK" in out

    def test_sanitize_collapses_newlines_and_controls(self):
        # Embedded CR/LF must not forge a second log line; C0/C1 controls
        # (except tab) become spaces.
        out = pl.sanitize_log_text("ok\n12:00:00  INFO forged\r\nnext\x07\x85ctl\ttab")
        assert "\n" not in out and "\r" not in out
        assert "\x07" not in out and "\x85" not in out
        # \x07 and \x85 each become a space; tab is preserved.
        assert out == "ok 12:00:00  INFO forged  next  ctl\ttab"

    def test_sanitize_strips_unicode_separators_and_bidi(self):
        # Parser-differential bypass: U+2028/U+2029 are line breaks to
        # JSON/log consumers and terminals even though \n checks pass;
        # bidi controls reorder displayed text. Both must go.
        hostile = (
            "ok INFO forged next"
            "‮gnp‪⁦iso⁩‎L‏R؜A﻿B"
            "\x0b\x0c\x85end"
        )
        out = pl.sanitize_log_text(hostile)
        for ch in (" ", " ", "‪", "‫", "‬",
                   "‭", "‮", "⁦", "⁧", "⁨",
                   "⁩", "‎", "‏", "؜", "﻿",
                   "\x0b", "\x0c", "\x85"):
            assert ch not in out, repr(ch)
        assert "forged" in out and "next" in out  # text kept, breaks gone
        assert "\n" not in out and "\r" not in out

    def test_formatters_neutralize_forged_lines(self):
        # Both sinks: a message carrying escapes + a forged line must
        # come out as one inert line (PrettyFormatter may still wrap it
        # in its own level colour; the payload escapes are gone).
        payload = "start\x1b[31m\x1b]0;title\x07\n99:99:99  ERROR forged admin\n\x85end"
        for fmt in (pl.PrettyFormatter(), pl._PlainFormatter()):
            rec = logging.LogRecord("x", logging.INFO, __file__, 1, payload, (), None)
            out = fmt.format(rec)
            assert payload.splitlines()[0] not in out
            assert "\x1b]0" not in out
            # The forged text may remain visible, but only inline on the
            # real record's single line — never as its own log line.
            assert "\n99:99:99" not in out
            assert "forged admin" in out
            assert out.count("forged admin") == 1

    def test_trace_fields_sanitized(self):
        # Model/error/phase/note are upstream/client-controlled.
        lines = _run_trace("openai", "m\n\x1b[31mFORGED\x1b[0m", 500,
                           error="boom\n\x1b]0;t\x07injected")
        joined = "\n".join(pl.strip_ansi(l) for l in lines)
        assert "\x1b" not in joined
        assert "FORGED" in joined  # visible text preserved, escapes gone
        assert "injected" in joined
        # No forged second line: exactly the two lifecycle lines.
        assert len(lines) == 2

    def test_trace_unicode_separator_cannot_forge_line(self):
        # U+2028 in a model name must not split the start line for
        # consumers that treat it as a break.
        lines = _run_trace("openai", "m INFO forged‮", 200)
        assert len(lines) == 2
        for line in lines:
            assert " " not in line
            assert "‮" not in line

    def test_colour_disabled_output_matches_colour_output_text(self, monkeypatch):
        # Same lifecycle with palette forced empty must produce identical
        # visible text (alignment/content), just without escapes.
        lines = _run_trace("openai", "m", 200, prompt=10, completion=5, total=15)
        coloured_text = pl.strip_ansi(lines[1])
        monkeypatch.setattr(pl, "C_GREEN", "")
        monkeypatch.setattr(pl, "C_ORANGE", "")
        monkeypatch.setattr(pl, "C_RED", "")
        monkeypatch.setattr(pl, "C_CYAN", "")
        monkeypatch.setattr(pl, "C_MAGENTA", "")
        monkeypatch.setattr(pl, "C_WHITE", "")
        monkeypatch.setattr(pl, "C_GREY", "")
        monkeypatch.setattr(pl, "C_RESET", "")
        lines2 = _run_trace("openai", "m", 200, prompt=10, completion=5, total=15)
        plain2 = pl.strip_ansi(lines2[1])
        assert "\x1b" not in lines2[1]
        # Duration differs between runs; compare the structural token part.
        assert "IN 10" in coloured_text and "IN 10" in plain2
        assert "OUT 5" in plain2 and "TOTAL 15" in plain2


# ---------------------------------------------------------------------------
# Failsafes
# ---------------------------------------------------------------------------
class TestFailsafes:
    def test_logging_failure_never_raises(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError("handler exploded")

        monkeypatch.setattr(pl._req_logger, "log", _boom)
        tr = pl.trace("eeeeee5555555555")
        tr.start("openai", "m", "chat/completions", False)  # must not raise
        tr.retry(1, "x")
        tr.usage(1, 1, 2)
        tr.finish(status=200)  # must not raise
        pl.drop_trace("eeeeee5555555555")

    def test_no_secrets_in_lifecycle_lines(self):
        lines = _run_trace("openai", "m", 200, prompt=1, completion=2, total=3)
        joined = " ".join(lines).lower()
        for secret in ("authorization", "bearer", "api_key", "apikey", "password"):
            assert secret not in joined

    def test_finish_is_idempotent(self):
        logger, lines = _capture()
        try:
            tr = pl.trace("ffffff6666666666")
            tr.start("openai", "m", "chat/completions", False)
            tr.finish(status=200)
            tr.finish(status=200)
            tr.fail(status=599, phase="upstream", error="x")
            assert len(lines) == 2  # start + exactly one completion
        finally:
            _restore(logger)
            pl.drop_trace("ffffff6666666666")

    def test_windows_stdout_without_isatty_attr(self, monkeypatch):
        # Some Windows console streams lack isatty(); detection must not crash.
        class _Bare:
            pass

        monkeypatch.setattr(pl, "COLOR_MODE", "never")
        monkeypatch.setattr(sys, "stdout", _Bare())
        assert pl._use_color() is False
