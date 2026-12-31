"""Live-loop wiring tests for the Rust proxy SSE shadow tap.

Contract: ``proxy/streaming.py`` taps raw upstream chunks into
``LiveShadowTap``. Flag off (default) = zero behaviour change: no
buffering, no task, no subprocess, identical served bytes. Flag on =
the comparison runs async/bounded after the stream ends and only
logs metadata; served bytes are always the Python loop's own, even
when Rust is missing, slow, garbage, mismatched or exploding, and
shadow logs never contain stream content.
"""
from __future__ import annotations

import asyncio
import json
import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from proxy import rust_sse_shadow as shadow
from proxy.streaming import _StreamForwardMixin

REPO = Path(__file__).resolve().parents[1]
MARKER = "SECRET_MARKER_do_not_log_9f3a"
SHADOW_LOGGER = "atlas-proxy.proxy.rust_sse_shadow"


def _frame(payload) -> bytes:
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


OPENAI_STREAM = (
    _frame({"model": "openrouter/some-model",
            "choices": [{"delta": {"content": MARKER},
                         "finish_reason": None}]})
    + _frame({"choices": [{"delta": {"content": " tail"},
                            "finish_reason": "stop"}],
              "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                        "total_tokens": 5}})
    + b"data: [DONE]\n\n"
)
ANTHROPIC_STREAM = (
    b"event: content_block_delta\n"
    + _frame({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": MARKER}})
    + b"event: message_stop\n"
    + _frame({"type": "message_stop"})
)
ERROR_STREAM = (
    b"event: content_block_delta\n"
    + _frame({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "hi"}})
    + b"event: error\n"
    + _frame({"type": "error",
              "error": {"type": "rate_limit_error", "message": MARKER}})
)
PARTIAL_STREAM = _frame(
    {"choices": [{"delta": {"content": MARKER}, "finish_reason": None}]}
).rstrip(b"\n")


@pytest.fixture(scope="session")
def rust_binary():
    binary = shadow._binary()
    if binary is not None:
        return binary
    cargo = shutil.which("cargo") or str(
        Path.home() / ".cargo" / "bin" / "cargo")
    if not Path(cargo).exists():
        pytest.skip("no cargo and no prebuilt atlas-proxy-sse binary")
    proc = subprocess.run(
        [cargo, "build", "--offline", "--manifest-path",
         str(REPO / "rust" / "Cargo.toml"), "-p", "atlas-proxy-sse"],
        capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        pytest.skip(f"cargo build failed: {proc.stderr[-500:]}")
    binary = shadow._binary()
    if binary is None:
        pytest.skip("binary not found after cargo build")
    return binary


class FakeUpstream:
    headers = {"content-type": "text/event-stream"}
    status_code = 200

    def __init__(self, chunks, hang_after=False):
        self.chunks = chunks
        self.hang_after = hang_after
        self.closed = False

    async def aiter_raw(self):
        for chunk in self.chunks:
            yield chunk
        if self.hang_after:
            await asyncio.sleep(3600)

    async def aclose(self):
        self.closed = True


class FakePool:
    def __init__(self):
        self.in_flight = 1
        self.success = 0
        self.errors = []

    async def mark_success(self, idx, ms):
        self.success += 1

    async def mark_error(self, idx, status):
        self.errors.append(status)

    async def release(self, idx):
        self.in_flight -= 1


def _host(upstream):
    class Host(_StreamForwardMixin):
        pass

    host = Host()
    host.pool = FakePool()
    host._free_sem = asyncio.Semaphore(5)

    async def fake_open(*a, **k):
        await host._free_sem.acquire()
        return (upstream, 0, time.perf_counter(), True)

    async def fake_probe(up, idx, rid, free_sem_acquired=False):
        # Mirrors the real probe's replay: buffered prefix + live tail
        # reach the loop exactly once, in order.
        return up.aiter_raw()

    host._open_upstream_stream = fake_open
    host._probe_empty_openai_stream = fake_probe
    return host


async def _drain(timeout=10.0):
    deadline = time.monotonic() + timeout
    while shadow.pending_count():
        assert time.monotonic() < deadline, "shadow task never finished"
        await asyncio.sleep(0.01)


async def _serve(chunks, url="https://x/v1/chat/completions",
                 hang_after=False):
    upstream = FakeUpstream(chunks, hang_after=hang_after)
    host = _host(upstream)
    resp = await host._stream_forward(
        "POST", url, {}, b"{}", 0, "rid-live-shadow",
        time.perf_counter())
    served = b""
    async for chunk in resp.body_iterator:
        served += chunk
    return served, host, upstream


def _shadow_log(caplog) -> str:
    return "\n".join(
        record.getMessage() for record in caplog.records
        if record.name == SHADOW_LOGGER
    )


def _chunks(stream: bytes, size: int) -> list[bytes]:
    return [stream[i:i + size] for i in range(0, len(stream), size)]


# ---------------------------------------------------------------------------
# Flag off: zero behaviour change
# ---------------------------------------------------------------------------

def test_flag_off_serves_identical_and_spawns_nothing(monkeypatch, caplog):
    monkeypatch.delenv(shadow.FLAG_ENV, raising=False)

    def boom(*a, **k):
        raise AssertionError("shadow work happened while flag off")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(shadow, "analyze_shadow", boom)

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, host, upstream = await _serve(_chunks(OPENAI_STREAM, 7))
        assert served == OPENAI_STREAM
        assert shadow.pending_count() == 0
        assert host.pool.in_flight == 0
        assert host._free_sem._value == 5
        assert upstream.closed is True

    asyncio.run(main())
    assert _shadow_log(caplog) == ""


def test_flag_off_tap_retains_nothing(monkeypatch):
    monkeypatch.delenv(shadow.FLAG_ENV, raising=False)
    tap = shadow.LiveShadowTap("rid-off")
    tap.feed(OPENAI_STREAM)
    assert tap._chunks == []
    assert tap._total_bytes == 0
    tap.finish()  # no running loop, no task, no raise
    assert shadow.pending_count() == 0


# ---------------------------------------------------------------------------
# Flag on: parity / failure modes never touch served bytes or logs
# ---------------------------------------------------------------------------

def test_flag_on_real_binary_parity_ok(monkeypatch, caplog, rust_binary):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(rust_binary))

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            # 7-byte chunks split frames, separators and [DONE].
            served, host, _ = await _serve(_chunks(OPENAI_STREAM, 7))
            assert served == OPENAI_STREAM
            await _drain()
        assert host.pool.in_flight == 0

    asyncio.run(main())
    log_text = _shadow_log(caplog)
    assert "rust_sse_shadow parity=ok" in log_text
    assert "outcome=complete" in log_text
    assert f"bytes={len(OPENAI_STREAM)}" in log_text
    assert MARKER not in log_text


@pytest.mark.parametrize("stream,url", [
    (OPENAI_STREAM, "https://x/v1/chat/completions"),
    (ANTHROPIC_STREAM, "https://x/v1/messages"),
    (ERROR_STREAM, "https://x/v1/messages"),
    (PARTIAL_STREAM, "https://x/v1/chat/completions"),
])
def test_flag_on_missing_binary_served_bytes_unchanged(
        monkeypatch, tmp_path, stream, url):
    async def main():
        monkeypatch.delenv(shadow.FLAG_ENV, raising=False)
        served_off, _, _ = await _serve(_chunks(stream, 11), url=url)
        monkeypatch.setenv(shadow.FLAG_ENV, "1")
        monkeypatch.setenv(shadow.BIN_ENV, str(tmp_path / "missing"))
        served_on, _, _ = await _serve(_chunks(stream, 11), url=url)
        await _drain()
        assert served_on == served_off
        assert MARKER.encode() not in served_on or stream is not ERROR_STREAM

    asyncio.run(main())


def test_flag_on_missing_binary_logs_unavailable_no_content(
        monkeypatch, caplog, tmp_path):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(tmp_path / "missing"))

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, _, _ = await _serve([OPENAI_STREAM])
            assert served == OPENAI_STREAM
            await _drain()

    asyncio.run(main())
    log_text = _shadow_log(caplog)
    assert "parity=unavailable" in log_text
    assert MARKER not in log_text


def test_flag_on_mismatch_logs_metadata_only(monkeypatch, caplog, tmp_path):
    fake = tmp_path / "fake-atlas-proxy-sse"
    fake.write_text(
        "#!/bin/sh\n"
        "cat >/dev/null\n"
        "echo 'SUMMARY frames=0 content=0 errors=0 done=0 "
        "estimated_tokens=0 prompt=- completion=- total=- input_len=3'\n"
        "echo 'OUTPUT eHl6'\n"
        "echo END\n")
    fake.chmod(0o755)
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(fake))

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, _, _ = await _serve([OPENAI_STREAM])
            assert served == OPENAI_STREAM
            await _drain()

    asyncio.run(main())
    log_text = _shadow_log(caplog)
    assert "parity=mismatch" in log_text
    assert "frames_py=3" in log_text
    assert "frames_rust=0" in log_text
    assert "fields=frame_count" in log_text
    assert MARKER not in log_text
    assert "some-model" not in log_text


def test_flag_on_error_frame_tapped_but_served_normalized(
        monkeypatch, caplog, rust_binary):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(rust_binary))

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, _, _ = await _serve(
                _chunks(ERROR_STREAM, 13), url="https://x/v1/messages")
            await _drain()
        # Python loop served content + its normalized error frame;
        # the upstream error message never reaches the client.
        assert MARKER.encode() not in served
        assert b"event: error" in served

    asyncio.run(main())
    log_text = _shadow_log(caplog)
    assert "parity=ok" in log_text
    assert "outcome=error" in log_text
    assert "errors=1" in log_text
    assert MARKER not in log_text


def test_flag_on_exploding_analyzer_is_swallowed(
        monkeypatch, caplog):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")

    def explode(chunks):
        raise RuntimeError(MARKER)

    monkeypatch.setattr(shadow, "analyze_shadow", explode)

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, host, _ = await _serve([OPENAI_STREAM])
            assert served == OPENAI_STREAM
            await _drain()
        assert host.pool.in_flight == 0

    asyncio.run(main())
    log_text = _shadow_log(caplog)
    assert "parity=error" in log_text
    assert "error_type=RuntimeError" in log_text
    assert MARKER not in log_text


# ---------------------------------------------------------------------------
# Async + bounds
# ---------------------------------------------------------------------------

def test_comparison_does_not_block_serving(monkeypatch, caplog):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    release = threading.Event()
    real_analyze = shadow.analyze_shadow

    def blocking(chunks):
        assert release.wait(timeout=10)
        monkeypatch.delenv(shadow.FLAG_ENV, raising=False)
        return real_analyze(chunks)

    monkeypatch.setattr(shadow, "analyze_shadow", blocking)

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, _, _ = await _serve([OPENAI_STREAM])
            # Stream fully served while the comparison is still stuck.
            assert served == OPENAI_STREAM
            assert shadow.pending_count() == 1
            release.set()
            await _drain()

    asyncio.run(main())


def test_pending_bound_skips_instead_of_queueing(monkeypatch, caplog):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setattr(shadow, "MAX_PENDING", 1)
    release = threading.Event()
    calls = []

    def blocking(chunks):
        calls.append(chunks)
        assert release.wait(timeout=10)
        reference = shadow.python_analysis(chunks)
        return shadow.ShadowResult(
            output=reference.output, python=reference, rust=None,
            parity=None)

    monkeypatch.setattr(shadow, "analyze_shadow", blocking)

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            first = shadow.LiveShadowTap("rid-first")
            first.feed(OPENAI_STREAM)
            first.finish()
            await asyncio.sleep(0.05)
            second = shadow.LiveShadowTap("rid-second")
            second.feed(OPENAI_STREAM)
            second.finish()  # over the bound: skipped, not queued
            assert shadow.pending_count() == 1
            release.set()
            await _drain()

    asyncio.run(main())
    assert len(calls) == 1
    assert "parity=skipped reason=busy" in _shadow_log(caplog)


def test_overflow_skips_and_frees_buffer(monkeypatch, caplog):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setattr(shadow, "MAX_LIVE_BYTES", 16)

    def boom(*a, **k):
        raise AssertionError("subprocess spawned for overflow stream")

    monkeypatch.setattr(subprocess, "run", boom)

    async def main():
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            served, _, _ = await _serve([OPENAI_STREAM])
            assert served == OPENAI_STREAM
            assert shadow.pending_count() == 0

    asyncio.run(main())
    log_text = _shadow_log(caplog)
    assert "parity=skipped reason=overflow" in log_text
    assert MARKER not in log_text


def test_tap_finish_is_idempotent_and_captures_chunks_once(monkeypatch):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    captured = []

    def capture(chunks):
        captured.append(list(chunks))
        reference = shadow.python_analysis(chunks)
        return shadow.ShadowResult(
            output=reference.output, python=reference, rust=None,
            parity=None)

    monkeypatch.setattr(shadow, "analyze_shadow", capture)
    chunks = _chunks(OPENAI_STREAM, 9)

    async def main():
        served, _, _ = await _serve(chunks)
        assert served == OPENAI_STREAM
        await _drain()

    asyncio.run(main())
    assert len(captured) == 1
    assert captured[0] == chunks
    assert b"".join(captured[0]) == OPENAI_STREAM


# ---------------------------------------------------------------------------
# Disconnect / cancel paths
# ---------------------------------------------------------------------------

def test_aclose_mid_stream_schedules_once_and_releases(
        monkeypatch, caplog):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    captured = []

    def capture(chunks):
        captured.append(list(chunks))
        reference = shadow.python_analysis(chunks)
        return shadow.ShadowResult(
            output=reference.output, python=reference,
            rust=reference, parity=True)

    monkeypatch.setattr(shadow, "analyze_shadow", capture)

    async def main():
        upstream = FakeUpstream(
            [_frame({"choices": [{"delta": {"content": MARKER}}]})],
            hang_after=True)
        host = _host(upstream)
        resp = await host._stream_forward(
            "POST", "https://x/v1/chat/completions", {}, b"{}", 0,
            "rid-aclose", time.perf_counter())
        iterator = resp.body_iterator
        first = await iterator.__anext__()
        assert MARKER.encode() in first
        with caplog.at_level(logging.DEBUG, logger=SHADOW_LOGGER):
            await iterator.aclose()
            await _drain()
        assert upstream.closed is True
        assert host.pool.in_flight == 0
        assert host._free_sem._value == 5

    asyncio.run(main())
    assert len(captured) == 1
    log_text = _shadow_log(caplog)
    assert "parity=ok" in log_text
    assert "outcome=interrupted" in log_text
    assert MARKER not in log_text
