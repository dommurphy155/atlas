"""Compatibility tests for the Rust voice sidecar checkpoint.

Contract under test (rust/README.md): flag off = pure Python and no
socket is ever opened; flag on + healthy sidecar = Rust result with
identical core fields; flag on + dead/malformed sidecar = automatic
Python fallback with identical core fields. The live call path
(voice.py) must not import this module yet.
"""
from __future__ import annotations

import math
import os
import socket
import struct
import subprocess
import threading
from pathlib import Path

import pytest

from dashboard.api.services.atlas import rust_sidecar

REPO = Path(__file__).resolve().parents[1]


def _tone(n_frames=9600):
    samples = []
    for i in range(n_frames):
        v = int(math.sin(i * 0.01) * 8000)
        samples += [v, v // 2]
    return samples


def _core(summary):
    return summary.frames, summary.speech, summary.mean_rms


class _FakeSidecar:
    """Minimal protocol server; mode picks the failure being tested."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                line, _, rest = data.partition(b"\n")
                if line.startswith(b"HEALTH"):
                    conn.sendall(b"ERR nope\n" if self.mode == "unhealthy"
                                 else b"OK atlas-voice-sidecar 0.1\n")
                elif line.startswith(b"AUDIO"):
                    n = int(line.split()[1])
                    while len(rest) < n * 2:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        rest += chunk
                    if self.mode == "garbage":
                        conn.sendall(b"WHAT is this\n")
                        continue
                    samples = list(struct.unpack(f"<{n}h", rest[:n * 2]))
                    ref = rust_sidecar.python_summary(samples)
                    conn.sendall(
                        f"AUDIO frames={ref.frames} speech={ref.speech} "
                        f"mean_rms={ref.mean_rms:.1f}\n".encode())

    def close(self):
        self.sock.close()


@pytest.fixture()
def sidecar_env(monkeypatch):
    servers = []

    def make(mode="ok"):
        server = _FakeSidecar(mode)
        servers.append(server)
        monkeypatch.setenv(rust_sidecar.FLAG_ENV, "1")
        monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{server.port}")
        return server

    yield make
    for server in servers:
        server.close()


def test_flag_off_is_pure_python_and_opens_no_socket(monkeypatch):
    monkeypatch.delenv(rust_sidecar.FLAG_ENV, raising=False)

    def boom(*a, **k):
        raise AssertionError("socket opened while flag off")

    monkeypatch.setattr(socket, "create_connection", boom)
    result = rust_sidecar.audio_summary(_tone())
    assert result.via == "python"
    assert rust_sidecar.health() is False


def test_python_reference_known_values():
    # 9600 stereo frames -> 3200 mono -> 10 frames of 20 ms.
    assert _core(rust_sidecar.python_summary([0] * 19_200)) == (10, 0, 0.0)
    assert _core(rust_sidecar.python_summary([1000] * 19_200)) == (10, 10, 1000.0)
    assert _core(rust_sidecar.python_summary([])) == (0, 0, 0.0)
    # Negative odd sum floors like Rust div_euclid: (-1+0)//2 == -1.
    assert _core(rust_sidecar.python_summary([-1, 0])) == (1, 0, 1.0)


def test_healthy_sidecar_matches_python(sidecar_env):
    sidecar_env("ok")
    samples = _tone()
    result = rust_sidecar.audio_summary(samples)
    assert result.via == "rust"
    assert _core(result) == _core(rust_sidecar.python_summary(samples))
    assert rust_sidecar.health() is True


def test_dead_sidecar_falls_back_to_python(monkeypatch):
    # Bind then release a port so nothing is listening there.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv(rust_sidecar.FLAG_ENV, "1")
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{port}")
    samples = _tone()
    result = rust_sidecar.audio_summary(samples)
    assert result.via == "python"
    assert _core(result) == _core(rust_sidecar.python_summary(samples))


@pytest.mark.parametrize("mode", ["unhealthy", "garbage"])
def test_bad_sidecar_falls_back_to_python(sidecar_env, mode):
    sidecar_env(mode)
    samples = _tone()
    result = rust_sidecar.audio_summary(samples)
    assert result.via == "python"
    assert _core(result) == _core(rust_sidecar.python_summary(samples))


def test_invalid_addr_falls_back(monkeypatch):
    monkeypatch.setenv(rust_sidecar.FLAG_ENV, "1")
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, "not-an-addr")
    assert rust_sidecar.health() is False
    assert rust_sidecar.audio_summary(_tone()).via == "python"


def test_live_call_path_not_wired_yet():
    voice = (REPO / "dashboard/api/services/atlas/voice.py").read_text()
    assert "rust_sidecar" not in voice


def test_rust_workspace_is_stdlib_only():
    crate = (REPO / "rust/crates/atlas-voice-sidecar/Cargo.toml").read_text()
    assert not any(line.strip() == "[dependencies]"
                   for line in crate.splitlines())
    workspace = (REPO / "rust/Cargo.toml").read_text()
    assert "atlas-voice-sidecar" in workspace
    main_rs = (REPO / "rust/crates/atlas-voice-sidecar/src/main.rs").read_text()
    assert "div_euclid" in main_rs  # floor-division parity with Python


def test_build_script_without_cargo_keeps_python():
    env = dict(os.environ, CARGO="/nonexistent/cargo")
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/build_rust_sidecars.sh")],
        capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0
    assert "Python fallback" in proc.stdout
