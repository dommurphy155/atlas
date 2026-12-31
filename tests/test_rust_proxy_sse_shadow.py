"""Parity tests for the Rust proxy SSE shadow analyzer.

Contract (rust/README.md, proxy/rust_sse_shadow.py): flag off = pure
Python, no subprocess; flag on = Rust analysis compared field-for-field
and byte-for-byte against the Python reference, but the output bytes
are ALWAYS the Python bytes; missing/dead/garbage/mismatched Rust =
Python fallback. The live streaming path must not import the client
yet.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from proxy import rust_sse_shadow as shadow

REPO = Path(__file__).resolve().parents[1]


def _frame(payload) -> bytes:
    if isinstance(payload, bytes):
        return b"data: " + payload + b"\n\n"
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


OPENAI_TEXT = _frame({
    "model": "nvidia/nemotron-3.5-super-vl:free",
    "choices": [{"delta": {"content": "hello world token"},
                 "finish_reason": None}],
})
OPENAI_TOOL = _frame({
    "model": "openrouter/some-model",
    "choices": [{"delta": {"tool_calls": [{
        "index": 0, "id": "call_1",
        "function": {"name": "read_file",
                     "arguments": "{\"path\": \"/tmp/x\"}"},
    }]}, "finish_reason": "tool_calls"}],
})
OPENAI_EMPTY_FINISH = _frame({
    "choices": [{"delta": {"content": "", "reasoning": None},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 0,
              "total_tokens": 10},
})
ANTHROPIC_TEXT = (
    b"event: content_block_delta\n"
    + _frame({"type": "content_block_delta", "index": 0,
              "delta": {"type": "text_delta", "text": "partial answer"}})
)
ANTHROPIC_TOOL = (
    b"event: content_block_delta\n"
    + _frame({"type": "content_block_delta", "index": 1,
              "delta": {"type": "input_json_delta",
                        "partial_json": "{\"cmd\": \"ls\"}"}})
)
ANTHROPIC_STOP = (
    b"event: message_delta\n"
    + _frame({"type": "message_delta",
              "delta": {"stop_reason": "tool_use"},
              "usage": {"output_tokens": 7}})
    + b"event: message_stop\n"
    + _frame({"type": "message_stop"})
)
ERROR_RATE = (
    b"event: error\n"
    + _frame({"type": "error",
              "error": {"type": "rate_limit_error",
                        "message": "rate limit exceeded"}})
)
ERROR_POLICY = (
    b"event: error\n"
    + _frame({"type": "error",
              "error": {"type": "invalid_request_error",
                        "message": "The response was filtered due to the "
                                   "prompt triggering our content "
                                   "management policy."}})
)
CONTENT_MENTIONS_ERROR = _frame({
    "choices": [{"delta": {
        "content": "rate limit capacity overloaded concurrent rpm"}}],
})
DONE = b"data: [DONE]\n\n"
KEEPALIVE = b": keepalive\n\n"

STREAMS = {
    "openai_text_done": OPENAI_TEXT + DONE,
    "openai_tool": OPENAI_TOOL + OPENAI_EMPTY_FINISH + DONE,
    "anthropic": ANTHROPIC_TEXT + ANTHROPIC_TOOL + ANTHROPIC_STOP,
    "errors": ERROR_RATE,
    "policy_error": ERROR_POLICY,
    "content_mentions_error": CONTENT_MENTIONS_ERROR + DONE,
    "keepalive_and_empty": KEEPALIVE + b"\n\n" + OPENAI_TEXT + DONE,
    "crlf": (OPENAI_TEXT + DONE).replace(b"\n", b"\r\n"),
    "malformed_mid_stream": OPENAI_TEXT + b"data: {not json}\n\n" + DONE,
    "non_object_frame": b"data: [1, 2, 3]\n\n" + DONE,
    "named_error_non_json": b"event: error\ndata: upstream exploded\n\n",
    "partial_tail": OPENAI_TEXT + b"data: {\"choices\": [{\"delta\":",
    "partial_done": OPENAI_TEXT + b"data: [DON",
    "no_terminator": OPENAI_TEXT.rstrip(b"\n"),
    "empty": b"",
    "only_separators": b"\n\n\n\n",
    "unicode_and_escapes": _frame({
        "choices": [{"delta": {"content": "héllo \U0001f600 \"quoted\" \\ /"}}],
    }) + DONE,
    "multi_data_lines": (
        b"data: {\"choices\": [{\"delta\":\n"
        b"data: {\"content\": \"split\"}}]}\n\n"
    ),
    "usage_anthropic_start": (
        b"event: message_start\n"
        + _frame({"type": "message_start",
                  "message": {"model": "claude-x",
                              "usage": {"input_tokens": 42,
                                        "output_tokens": 1}}})
    ),
}


@pytest.fixture(scope="session")
def rust_binary():
    """Real binary if present or buildable; skip parity otherwise."""
    binary = shadow._binary()
    if binary is not None:
        return binary
    cargo = shutil.which("cargo") or str(Path.home() / ".cargo" / "bin" / "cargo")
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


@pytest.fixture()
def shadow_on(monkeypatch, rust_binary):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(rust_binary))
    return rust_binary


def test_flag_off_is_pure_python_and_spawns_nothing(monkeypatch):
    monkeypatch.delenv(shadow.FLAG_ENV, raising=False)

    def boom(*a, **k):
        raise AssertionError("subprocess spawned while flag off")

    monkeypatch.setattr(subprocess, "run", boom)
    stream = OPENAI_TEXT + DONE
    result = shadow.analyze_shadow([stream])
    assert result.parity is None
    assert result.rust is None
    assert result.served_from == "python"
    assert result.output == stream


@pytest.mark.parametrize("name", sorted(STREAMS))
def test_rust_parity_byte_identical(shadow_on, name):
    stream = STREAMS[name]
    result = shadow.analyze_shadow([stream])
    assert result.parity is True, (result.python, result.rust)
    # Served bytes are the Python bytes, identical to the input.
    assert result.output == stream
    assert result.served_from == "python"
    assert result.rust is not None
    assert result.rust.output == stream
    assert [f.frame_bytes for f in result.rust.frames] == [
        f.frame_bytes for f in result.python.frames
    ]


@pytest.mark.parametrize("name", sorted(STREAMS))
def test_chunk_boundaries_do_not_change_parity(shadow_on, name):
    stream = STREAMS[name]
    whole = shadow.analyze_shadow([stream])
    bytewise = shadow.analyze_shadow([bytes([b]) for b in stream])
    # Split inside frame separators and inside the JSON payload.
    thirds = [stream[i:i + 3] for i in range(0, len(stream), 3)] or [b""]
    chunked = shadow.analyze_shadow(thirds)
    for result in (whole, bytewise, chunked):
        assert result.parity is True, (name, result.python, result.rust)
        assert result.output == stream
        assert result.python == whole.python


def test_python_reference_routes_and_tokens():
    result = shadow.python_analysis(
        [OPENAI_TOOL + OPENAI_EMPTY_FINISH + DONE])
    routes = [frame.route for frame in result.frames]
    assert routes == ["content", "other", "done"]
    assert result.frames[0].provider == "openrouter"
    assert result.frames[0].finish_reason == "tool_calls"
    assert result.frames[0].estimated_tokens > 0
    assert result.last_usage == (10, 0, 10)
    assert result.done_frames == 1
    assert result.error_frames == 0


def test_python_reference_error_and_partial():
    result = shadow.python_analysis([ERROR_POLICY + b"data: {\"cho"])
    assert result.frames[0].route == "error"
    assert result.frames[0].error_kind == "content_filtered"
    assert result.frames[0].error_status == 400
    assert result.frames[1].partial is True
    assert result.frames[1].malformed is True


def _fake_binary(tmp_path, body: str) -> Path:
    path = tmp_path / "fake-atlas-proxy-sse"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def test_missing_binary_falls_back_to_python(monkeypatch, tmp_path):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(tmp_path / "does-not-exist"))
    stream = OPENAI_TEXT + DONE
    result = shadow.analyze_shadow([stream])
    assert result.parity is False
    assert result.rust is None
    assert result.output == stream


@pytest.mark.parametrize("body", [
    "echo garbage\n",
    "exit 3\n",
    # Well-formed shape, wrong bytes: must be a parity failure, and
    # the wrong Rust bytes must never be served.
    "cat >/dev/null\n"
    "echo 'SUMMARY frames=0 content=0 errors=0 done=0 "
    "estimated_tokens=0 prompt=- completion=- total=- input_len=3'\n"
    "echo 'OUTPUT eHl6'\n"
    "echo END\n",
])
def test_bad_binary_falls_back_to_python(monkeypatch, tmp_path, body):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(shadow.BIN_ENV, str(_fake_binary(tmp_path, body)))
    stream = OPENAI_TEXT + DONE
    result = shadow.analyze_shadow([stream])
    assert result.parity is False
    assert result.output == stream
    assert result.served_from == "python"


def test_slow_binary_times_out_to_python(monkeypatch, tmp_path):
    monkeypatch.setenv(shadow.FLAG_ENV, "1")
    monkeypatch.setenv(
        shadow.BIN_ENV, str(_fake_binary(tmp_path, "sleep 5\n")))
    monkeypatch.setattr(shadow, "TIMEOUT_S", 0.2)
    stream = OPENAI_TEXT + DONE
    result = shadow.analyze_shadow([stream])
    assert result.parity is False
    assert result.output == stream


def test_live_streaming_path_is_shadow_tap_only():
    # Wired live, but only as a tap: the loop feeds raw upstream
    # chunks in and finishes the tap; it never calls the analyzer
    # inline and nothing Rust-produced can reach a yield.
    streaming = (REPO / "proxy" / "streaming.py").read_text()
    assert "LiveShadowTap" in streaming
    assert "shadow_tap.feed(raw)" in streaming
    assert "shadow_tap.finish(" in streaming
    assert "analyze_shadow" not in streaming


def test_rust_crate_is_stdlib_only():
    crate = (REPO / "rust/crates/atlas-proxy-sse/Cargo.toml").read_text()
    assert not any(line.strip() == "[dependencies]"
                   for line in crate.splitlines())
    workspace = (REPO / "rust/Cargo.toml").read_text()
    assert "atlas-proxy-sse" in workspace


def test_build_script_copies_both_sidecars():
    script = (REPO / "scripts/build_rust_sidecars.sh").read_text()
    assert "atlas-voice-sidecar" in script
    assert "atlas-proxy-sse" in script
    env = dict(os.environ, CARGO="/nonexistent/cargo")
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/build_rust_sidecars.sh")],
        capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0
    assert "Python fallback" in proc.stdout
