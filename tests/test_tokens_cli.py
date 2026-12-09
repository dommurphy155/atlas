"""Tests for `atlas tokens` (atlas/bin/tokens_cli.py).

The command aggregates the proxy's existing log mirror at read time —
no new storage, no proxy changes. These tests pin the parser against
real line shapes, the aggregation maths, honest degradation (empty
logs, pre-token rotations, unattributed models), and width handling.

Run:
    cd ~/atlas && .venv/bin/python -m pytest tests/test_tokens_cli.py -v
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import tokens_cli as tc  # noqa: E402


START = "11:48:37  INFO    ▶ 402e39 ANTHROPIC nvidia/nemotron-3-ultra-550b-a55b:free STREAM"
START2 = "00:12:40  INFO    ▶ 19d0d3 OPENAI meta/muse-ember-1.1:free STREAM"
DONE = (
    "00:12:48  SUCCESS ✓ 19d0d3  200  8.08s  │ IN 140,151 │ OUT 1,359 "
    "│ TOTAL 141,510 │ 389 tok/s  │ cached 116"
)
DONE_NO_CACHE = (
    "00:13:20  SUCCESS ✓ 024ce7  200  3.24s  │ IN 109,320 │ OUT 100 "
    "│ TOTAL 109,420 │ 473 tok/s"
)
DONE_NVIDIA = (
    "11:49:01  SUCCESS ✓ 402e39  200  2.10s  │ IN 1,000 │ OUT 500 "
    "│ TOTAL 1,500 │ 700 tok/s  │ cached 900"
)


def _write_log(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _repo_with_log(tmp_path: Path, main_text: str, rotated: dict[str, str] | None = None) -> Path:
    logdir = tmp_path / "proxy" / "logs"
    logdir.mkdir(parents=True, exist_ok=True)
    (logdir / "atlas-proxy.log").write_text(main_text, encoding="utf-8")
    for suffix, text in (rotated or {}).items():
        (logdir / f"atlas-proxy.log{suffix}").write_text(text, encoding="utf-8")
    return tmp_path


class TestCollect:
    def test_parses_tokens_and_joins_start_line(self, tmp_path):
        repo = _repo_with_log(tmp_path, START2 + "\n" + DONE + "\n")
        now = datetime(2026, 12, 9, 0, 13, 0)
        data = tc.collect_usage(repo, now=now)
        assert data.token_records == 1
        assert data.requests_seen == 1
        rec = data.records[0]
        assert rec.model == "meta/muse-ember-1.1:free"
        assert rec.protocol == "OPENAI"
        assert rec.input_tokens == 140151
        assert rec.output_tokens == 1359
        assert rec.total_tokens == 141510
        assert rec.cached_tokens == 116
        assert rec.status == 200

    def test_cached_absent_is_none_not_zero(self, tmp_path):
        repo = _repo_with_log(tmp_path, DONE_NO_CACHE + "\n")
        data = tc.collect_usage(repo, now=datetime(2026, 12, 9, 0, 14, 0))
        assert data.records[0].cached_tokens is None
        s = tc.summarize(data, "openrouter", now=datetime(2026, 12, 9, 0, 14, 0))
        assert s.cached_known is False
        assert s.cached_tokens == 0

    def test_rotations_count_requests_without_tokens(self, tmp_path):
        # Pre-token-logging rotations: starts with no IN/OUT lines.
        rotated = {".1": START + "\n18:12:05  SUCCESS ✓ fcb62f 200 ANTHROPIC/x  duration=2.30s  usage=unavailable\n"}
        repo = _repo_with_log(tmp_path, START2 + "\n" + DONE + "\n", rotated)
        data = tc.collect_usage(repo, now=datetime(2026, 12, 9, 1, 0, 0))
        assert data.files_scanned == 2
        assert data.requests_seen == 2
        assert data.token_records == 1
        assert len(data.records) == 2  # joined by rid across files

    def test_missing_logs_empty(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ATLAS_PROXY_LOG", raising=False)
        data = tc.collect_usage(tmp_path, now=datetime(2026, 12, 9))
        assert data.files_scanned == 0
        assert data.records == []
        assert data.earliest is None


class TestSummarize:
    def _data(self, tmp_path) -> tc.UsageData:
        text = "\n".join([START2, DONE, DONE_NO_CACHE, START, DONE_NVIDIA]) + "\n"
        repo = _repo_with_log(tmp_path, text)
        return tc.collect_usage(repo, now=datetime(2026, 12, 9, 12, 0, 0))

    def test_totals_reconcile(self, tmp_path):
        data = self._data(tmp_path)
        s = tc.summarize(data, "openrouter", now=datetime(2026, 12, 9, 12, 0, 0))
        assert s.requests == 3
        assert s.input_tokens == 140151 + 109320 + 1000
        assert s.output_tokens == 1359 + 100 + 500
        assert s.total == s.input_tokens + s.output_tokens
        assert sum(s.by_provider.values()) == s.total
        assert sum(v["tokens"] for v in s.by_model.values()) == s.total
        assert sum(v["requests"] for v in s.by_model.values()) == s.requests

    def test_provider_derivation(self, tmp_path):
        data = self._data(tmp_path)
        s = tc.summarize(data, "openrouter", now=datetime(2026, 12, 9, 12, 0, 0))
        # meta/... rides OpenRouter; nvidia/... is NVIDIA NIM.
        assert s.by_provider["OPENROUTER"] == 141510 + 109420
        assert s.by_provider["NVIDIA"] == 1500
        assert tc.provider_for("nvidia/llama-3.3-70b-instruct", "openrouter") == "NVIDIA"
        assert tc.provider_for("plain-model", "nvidia") == "NVIDIA"
        assert tc.provider_for("", "openrouter") == "OPENROUTER"

    def test_windows_bucket(self, tmp_path):
        data = self._data(tmp_path)
        now = datetime(2026, 12, 9, 12, 0, 0)  # all sample lines are "today"
        s = tc.summarize(data, "openrouter", now=now)
        assert s.today == s.total
        assert s.last7 == s.total
        assert s.month == s.total


class TestSanitize:
    """Regression: log-derived protocol/model must never inject escapes."""

    HOSTILE_MODEL = "evil\x1b[31mRED\x1b]0;pwned\x07‮m\x85odel"
    HOSTILE_PROTO = "OPENAI\x1b[?25l\x1b]8;;http://evil\x07"

    def test_sanitize_strips_escapes_and_controls(self):
        out = tc.sanitize_log_field(self.HOSTILE_MODEL)
        assert "\x1b" not in out
        assert "\x07" not in out and "\x85" not in out
        assert "‮" not in out
        assert "RED" in out and "odel" in out  # visible text preserved

    def test_collect_sanitizes_protocol_and_model(self, tmp_path):
        line = (
            f"11:48:37  INFO    ▶ 402e39 {self.HOSTILE_PROTO} "
            f"{self.HOSTILE_MODEL} STREAM\n"
        )
        repo = _repo_with_log(tmp_path, line + DONE_NVIDIA + "\n")
        data = tc.collect_usage(repo, now=datetime(2026, 12, 9, 12, 0, 0))
        rec = data.records[0]
        for field in (rec.protocol, rec.model):
            assert "\x1b" not in field
            assert "‮" not in field and "\x85" not in field
        assert rec.model.startswith("evil")

    def test_rendered_output_has_no_payload_escapes(self, tmp_path):
        line = (
            f"11:48:37  INFO    ▶ 402e39 ANTHROPIC {self.HOSTILE_MODEL} STREAM\n"
        )
        repo = _repo_with_log(tmp_path, line + DONE_NVIDIA + "\n")
        now = datetime(2026, 12, 9, 12, 0, 0)
        data = tc.collect_usage(repo, now=now)
        s = tc.summarize(data, "openrouter", now=now)
        text = tc.render(s, data, "openrouter", width=80).renderable.plain
        assert "\x1b" not in text
        assert "‮" not in text
        assert "pwned" not in text  # OSC payload gone entirely


class TestFormat:
    def test_compact(self):
        assert tc.fmt_compact(999) == "999"
        assert tc.fmt_compact(3386) == "3,386"
        assert tc.fmt_compact(12345) == "12.3K"
        assert tc.fmt_compact(96400000) == "96.4M"
        assert tc.fmt_compact(2_500_000_000) == "2.5B"

    def test_full(self):
        assert tc.fmt_tokens(128492816) == "128,492,816"

    def test_bar_bounds(self):
        assert tc.bar(0, 10) == "░" * 10
        assert tc.bar(1, 10) == "█" * 10
        assert tc.bar(9, 10) == "█" * 10
        assert tc.bar(-1, 5) == "░" * 5
        assert tc.bar(0.5, 0) == ""


class TestRender:
    def _summary(self, tmp_path):
        text = "\n".join([START2, DONE, START, DONE_NVIDIA]) + "\n"
        repo = _repo_with_log(tmp_path, text)
        now = datetime(2026, 12, 9, 12, 0, 0)
        data = tc.collect_usage(repo, now=now)
        return tc.summarize(data, "openrouter", now=now), data

    def test_render_contains_sections(self, tmp_path):
        s, data = self._summary(tmp_path)
        panel = tc.render(s, data, "openrouter", width=80)
        text = panel.renderable.plain
        for needle in ("TOTAL TOKENS", "PROVIDER BREAKDOWN", "TOP MODELS",
                       "TOKEN DISTRIBUTION", "USAGE", "OPENROUTER", "NVIDIA"):
            assert needle in text

    def test_distribution_sums_to_total(self, tmp_path):
        # Cached is within INPUT: fresh+cached+output shares == TOTAL.
        s, data = self._summary(tmp_path)
        fresh = s.input_tokens - s.cached_tokens
        assert fresh + s.cached_tokens + s.output_tokens == s.total

    def test_empty_render(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ATLAS_PROXY_LOG", raising=False)
        data = tc.collect_usage(tmp_path, now=datetime(2026, 12, 9))
        s = tc.summarize(data, "openrouter", now=datetime(2026, 12, 9))
        text = tc.render(s, data, "openrouter", width=80).renderable.plain
        assert "No token usage recorded yet" in text

    def test_narrow_width_no_overflow(self, tmp_path):
        s, data = self._summary(tmp_path)
        for width in (50, 40, 30):
            panel = tc.render(s, data, "openrouter", width=width)
            from rich.console import Console

            con = Console(width=width, force_terminal=False)
            with con.capture() as cap:
                con.print(panel)
            for line in cap.get().splitlines():
                assert len(line) <= width, (width, line)

    def test_dispatch_missing_repo_is_graceful(self, tmp_path, monkeypatch):
        # dispatch resolves the repo from its own file location, so it
        # runs against this checkout; with no log env it must still
        # print the empty dashboard (or data) and return 0 — never crash.
        monkeypatch.setenv("ATLAS_PROXY_LOG", str(tmp_path / "nope" / "atlas-proxy.log"))
        assert tc.dispatch(None) == 0
