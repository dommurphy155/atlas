"""Compatibility tests for the Rust voice sidecar.

Contract under test (rust/README.md): Rust is always attempted (no
enable flag) and the client auto-spawns the sidecar when nothing is
listening; healthy sidecar = Rust result with identical core fields /
conditioned samples; missing binary / dead or malformed sidecar =
automatic Python fallback. ``voice.py`` wires conditioning through
the client with no flag in between.
The real-binary fuzz test compares Rust against the Python reference
over silence, clipping, negative-heavy and seeded random audio; it
builds the sidecar when cargo is available and skips without one.
"""
from __future__ import annotations

import math
import os
import random
import shutil
import socket
import struct
import subprocess
import threading
import time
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
                                 else b"OK atlas-voice-sidecar 0.2\n")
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
                elif line.startswith(b"CONDITION"):
                    n = int(line.split()[1])
                    while len(rest) < n * 4:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        rest += chunk
                    if self.mode == "garbage":
                        conn.sendall(b"WHAT is this\n")
                    elif self.mode == "wrong_length":
                        conn.sendall(b"CONDITION 1\n" + struct.pack("<f", 0.0))
                    elif self.mode == "nonfinite":
                        m = n + 2 * rust_sidecar.PAD_SAMPLES
                        conn.sendall(
                            f"CONDITION {m}\n".encode()
                            + struct.pack("<f", math.nan)
                            + b"\x00" * ((m - 1) * 4))
                    else:
                        # Deterministic transform, deliberately not the
                        # Python conditioning algorithm: a result equal
                        # to this proves the Rust path was taken and
                        # the fallback was not. Real parity is the
                        # real-binary fuzz test below.
                        samples = struct.unpack(f"<{n}f", rest[:n * 4])
                        out = ([0.0] * rust_sidecar.PAD_SAMPLES
                               + [x * 0.5 for x in samples]
                               + [0.0] * rust_sidecar.PAD_SAMPLES)
                        conn.sendall(
                            f"CONDITION {len(out)}\n".encode()
                            + struct.pack(f"<{len(out)}f", *out))

    def close(self):
        self.sock.close()


@pytest.fixture()
def sidecar_env(monkeypatch):
    servers = []

    def make(mode="ok"):
        server = _FakeSidecar(mode)
        servers.append(server)
        monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{server.port}")
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture(scope="module")
def real_sidecar_binary():
    """Build the real sidecar if cargo exists; skip if unavailable.

    Building (rather than trusting a stale binary) is the point:
    parity must hold for the source in this checkout.
    """
    cargo = os.environ.get("CARGO") or shutil.which("cargo")
    if not cargo:
        home_cargo = Path.home() / ".cargo" / "bin" / "cargo"
        cargo = str(home_cargo) if home_cargo.exists() else None
    if cargo and (shutil.which(cargo) or Path(cargo).exists()):
        subprocess.run(
            [cargo, "build", "--offline",
             "--manifest-path", str(REPO / "rust" / "Cargo.toml")],
            check=True, capture_output=True, text=True, timeout=180)
        binary = REPO / "rust" / "target" / "debug" / "atlas-voice-sidecar"
        assert binary.exists()
        return binary
    for candidate in (REPO / "rust" / "bin" / "atlas-voice-sidecar",
                      REPO / "rust" / "target" / "release"
                      / "atlas-voice-sidecar",
                      REPO / "rust" / "target" / "debug"
                      / "atlas-voice-sidecar"):
        if candidate.exists():
            return candidate
    pytest.skip("no cargo and no prebuilt atlas-voice-sidecar binary")


@pytest.fixture()
def real_sidecar_env(monkeypatch, real_sidecar_binary):
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    proc = subprocess.Popen(
        [str(real_sidecar_binary), f"127.0.0.1:{port}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{port}")
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if rust_sidecar.health():
                break
            if proc.poll() is not None:
                pytest.fail("atlas-voice-sidecar exited during startup")
            time.sleep(0.05)
        else:
            pytest.fail("atlas-voice-sidecar did not become healthy")
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_missing_binary_is_pure_python(monkeypatch, tmp_path):
    # Nothing listening + no binary to auto-spawn = Python fallback,
    # with no flag set anywhere.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{port}")
    monkeypatch.setenv(rust_sidecar.BIN_ENV, str(tmp_path / "no-sidecar"))
    result = rust_sidecar.audio_summary(_tone())
    assert result.via == "python"
    assert rust_sidecar.health() is False


def test_missing_binary_conditioning_is_python(monkeypatch, tmp_path):
    np = pytest.importorskip("numpy")
    from dashboard.api.services.atlas import voice

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{port}")
    monkeypatch.setenv(rust_sidecar.BIN_ENV, str(tmp_path / "no-sidecar"))
    t = np.arange(16000, dtype=np.float32) / 16000
    samples = (0.3 + 0.02 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)
    result = voice._condition_audio(samples)
    assert np.array_equal(result, voice._condition_audio_python(samples))
    # API identity guarantees survive the wrapper.
    sentinel = object()
    assert voice._condition_audio(sentinel) is sentinel
    empty = np.zeros(0, dtype=np.float32)
    assert voice._condition_audio(empty) is empty


def test_python_reference_known_values():
    # 9600 stereo frames -> 3200 mono -> 10 frames of 20 ms.
    assert _core(rust_sidecar.python_summary([0] * 19_200)) == (10, 0, 0.0)
    assert _core(rust_sidecar.python_summary([1000] * 19_200)) == (10, 10, 1000.0)
    assert _core(rust_sidecar.python_summary([])) == (0, 0, 0.0)
    # Negative odd sum floors like Rust div_euclid: (-1+0)//2 == -1.
    assert _core(rust_sidecar.python_summary([-1, 0])) == (1, 0, 1.0)
    # Clipping rails: opposite rails floor to -1, same rails stay railed.
    assert _core(rust_sidecar.python_summary(
        [32767, -32768] * 9600)) == (10, 0, 1.0)
    assert _core(rust_sidecar.python_summary(
        [32767] * 19_200)) == (10, 10, 32767.0)
    assert _core(rust_sidecar.python_summary(
        [-32768] * 19_200)) == (10, 10, 32768.0)


def test_healthy_sidecar_matches_python(sidecar_env):
    sidecar_env("ok")
    samples = _tone()
    result = rust_sidecar.audio_summary(samples)
    assert result.via == "rust"
    assert _core(result) == _core(rust_sidecar.python_summary(samples))
    assert rust_sidecar.health() is True


def test_healthy_sidecar_conditions_without_fallback(sidecar_env, monkeypatch):
    np = pytest.importorskip("numpy")
    from dashboard.api.services.atlas import voice

    sidecar_env("ok")
    samples = np.linspace(-0.5, 0.5, 17, dtype=np.float32)
    sentinel = object()
    result = rust_sidecar.condition_audio(samples, lambda _: sentinel)
    expected = np.concatenate((
        np.zeros(rust_sidecar.PAD_SAMPLES, dtype=np.float32),
        samples * np.float32(0.5),
        np.zeros(rust_sidecar.PAD_SAMPLES, dtype=np.float32)))
    assert result.dtype == np.float32
    assert np.array_equal(result, expected)
    # voice.py really delegates: with the Python reference rigged to
    # explode, a healthy sidecar still conditions the audio.
    monkeypatch.setattr(
        voice, "_condition_audio_python",
        lambda _: (_ for _ in ()).throw(AssertionError("fallback used")))
    assert np.array_equal(voice._condition_audio(samples), expected)


def test_dead_sidecar_falls_back_to_python(monkeypatch, tmp_path):
    # Bind then release a port so nothing is listening there, and point
    # the binary override at nothing so auto-spawn cannot heal it.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{port}")
    monkeypatch.setenv(rust_sidecar.BIN_ENV, str(tmp_path / "no-sidecar"))
    samples = _tone()
    result = rust_sidecar.audio_summary(samples)
    assert result.via == "python"
    assert _core(result) == _core(rust_sidecar.python_summary(samples))
    sentinel = object()
    assert rust_sidecar.condition_audio(
        [0.0] * 16000, lambda _: sentinel) is sentinel


@pytest.mark.parametrize("mode", ["garbage"])
def test_bad_sidecar_falls_back_to_python(sidecar_env, mode):
    sidecar_env(mode)
    samples = _tone()
    result = rust_sidecar.audio_summary(samples)
    assert result.via == "python"
    assert _core(result) == _core(rust_sidecar.python_summary(samples))


@pytest.mark.parametrize(
    "mode", ["garbage", "wrong_length", "nonfinite"])
def test_bad_sidecar_conditioning_falls_back(sidecar_env, mode):
    np = pytest.importorskip("numpy")
    from dashboard.api.services.atlas import voice

    sidecar_env(mode)
    samples = np.linspace(-0.5, 0.5, 16000, dtype=np.float32)
    sentinel = object()
    assert rust_sidecar.condition_audio(
        samples, lambda _: sentinel) is sentinel
    # Through voice.py the fallback output is the Python reference.
    assert np.array_equal(
        voice._condition_audio(samples),
        voice._condition_audio_python(samples))


def test_invalid_addr_falls_back(monkeypatch):
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, "not-an-addr")
    assert rust_sidecar.health() is False
    assert rust_sidecar.audio_summary(_tone()).via == "python"
    sentinel = object()
    assert rust_sidecar.condition_audio(
        [0.0] * 16000, lambda _: sentinel) is sentinel


def test_unconditionable_input_falls_back_without_socket(monkeypatch):
    np = pytest.importorskip("numpy")

    def boom(*a, **k):
        raise AssertionError("socket opened for unconditionable input")

    monkeypatch.setattr(socket, "create_connection", boom)
    sentinel = object()
    fallback = lambda _: sentinel  # noqa: E731
    assert rust_sidecar.condition_audio(
        np.array([math.nan], dtype=np.float32), fallback) is sentinel
    assert rust_sidecar.condition_audio(
        np.zeros(rust_sidecar.MAX_CONDITION_SAMPLES + 1, dtype=np.float32),
        fallback) is sentinel
    assert rust_sidecar.condition_audio(
        np.array([1 + 2j], dtype=np.complex64), fallback) is sentinel


def test_real_sidecar_parity_fuzz(real_sidecar_env, monkeypatch):
    """Real Rust binary vs Python: silence/clipping/negative/random."""
    np = pytest.importorskip("numpy")
    from dashboard.api.services.atlas import voice

    # --- AUDIO summary / VAD: exact field parity ---
    rng = random.Random(20261231)
    summary_cases = {
        "silence": [0] * 19_200,
        "clipping-rails": [32767, -32768] * 9600,
        "clipping-positive": [32767] * 19_200,
        "clipping-negative": [-32768] * 19_200,
        "negative": [-1000, -999] * 9600,
        "negative-odd": [-1, 0],
        "empty": [],
    }
    for n in (1, 2, 5, 6, 7, 1919, 1920, 1921, 12345, 96000):
        summary_cases[f"random-{n}"] = [
            rng.randint(-32768, 32767) for _ in range(n)]
    summary_cases["negative-random"] = [
        rng.randint(-32768, -1) for _ in range(48000)]
    for name, samples in summary_cases.items():
        result = rust_sidecar.audio_summary(samples)
        assert result.via == "rust", name
        assert _core(result) == _core(
            rust_sidecar.python_summary(samples)), name

    # --- CONDITION: same algorithm, float32 FFT rounding only ---
    nrng = np.random.default_rng(20261231)
    t = np.arange(16000, dtype=np.float32) / 16000
    condition_cases = {
        "silence": np.zeros(16000, dtype=np.float32),
        "clipping": np.clip(
            1.4 * np.sin(2 * np.pi * 200 * t), -1, 1).astype(np.float32),
        "negative": (-0.7 + 0.1 * np.sin(2 * np.pi * 200 * t)
                     ).astype(np.float32),
        "negative-random": (-np.abs(nrng.standard_normal(16000))
                            ).astype(np.float32),
        "quiet-dc": (0.3 + 0.02 * np.sin(2 * np.pi * 200 * t)
                     ).astype(np.float32),
        "loud-random": (2.0 * nrng.standard_normal(16000)).astype(np.float32),
    }
    for n in (1, 17, 999, 16001, 47999):
        condition_cases[f"random-{n}"] = (
            0.2 * nrng.standard_normal(n)).astype(np.float32)

    for name, samples in condition_cases.items():
        expected = voice._condition_audio_python(samples)
        # Rig the fallback to explode so a silent fallback cannot
        # masquerade as Rust parity.
        with monkeypatch.context() as patched:
            patched.setattr(
                voice, "_condition_audio_python",
                lambda _, name=name: (_ for _ in ()).throw(
                    AssertionError(f"fallback used for {name}")))
            result = voice._condition_audio(samples)
        assert result.dtype == np.float32, name
        assert result.shape == expected.shape, name
        if name == "silence":
            assert np.array_equal(result, expected), name
        else:
            # Measured worst case over this fuzz family is ~7e-7
            # (f64 Bluestein FFT vs NumPy f32 FFT); 2e-6 leaves
            # margin without hiding an algorithmic difference.
            assert np.allclose(result, expected, atol=2e-6, rtol=0), (
                name, float(np.max(np.abs(
                    result.astype(np.float64)
                    - expected.astype(np.float64)))))

    # The full prepare path (PCM16 decode -> stats -> condition)
    # also runs through Rust by default.
    pcm = (condition_cases["quiet-dc"] * 32767).astype("<i2").tobytes()
    expected = voice._condition_audio_python(
        voice._pcm16_samples(pcm))
    with monkeypatch.context() as patched:
        patched.setattr(
            voice, "_condition_audio_python",
            lambda _: (_ for _ in ()).throw(
                AssertionError("fallback used for _prepare_samples")))
        stats = {}
        result = voice._prepare_samples(pcm, True, stats)
    assert stats["duration_s"] == 1.0
    assert np.allclose(result, expected, atol=2e-6, rtol=0)


def test_live_call_path_wired_default_on():
    voice = (REPO / "dashboard/api/services/atlas/voice.py").read_text()
    assert "from . import rust_sidecar" in voice
    assert "rust_sidecar.condition_audio(samples, _condition_audio_python)" \
        in voice
    client = (REPO / "dashboard/api/services/atlas/rust_sidecar.py").read_text()
    # No enable flag anywhere; auto-spawn is the self-healing path.
    assert "FLAG_ENV" not in client
    assert "ATLAS_RUST_VOICE_SIDECAR=" not in voice
    assert "_ensure_sidecar" in client


def test_auto_spawn_starts_real_sidecar(monkeypatch, real_sidecar_binary):
    """Nothing listening + real binary = client spawns it, Rust runs."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    monkeypatch.setenv(rust_sidecar.ADDR_ENV, f"127.0.0.1:{port}")
    monkeypatch.setenv(rust_sidecar.BIN_ENV, str(real_sidecar_binary))
    try:
        assert rust_sidecar.health() is False  # probe alone spawns nothing
        result = rust_sidecar.audio_summary(_tone())
        assert result.via == "rust"
        assert _core(result) == _core(rust_sidecar.python_summary(_tone()))
        assert rust_sidecar.health() is True  # spawned sidecar stays up
    finally:
        rust_sidecar.shutdown_spawned()
    assert rust_sidecar.health() is False


def test_rust_workspace_is_stdlib_only():
    crate = (REPO / "rust/crates/atlas-voice-sidecar/Cargo.toml").read_text()
    assert not any(line.strip() == "[dependencies]"
                   for line in crate.splitlines())
    workspace = (REPO / "rust/Cargo.toml").read_text()
    assert "atlas-voice-sidecar" in workspace
    main_rs = (REPO / "rust/crates/atlas-voice-sidecar/src/main.rs").read_text()
    assert "div_euclid" in main_rs  # floor-division parity with Python
    assert '"CONDITION"' in main_rs  # conditioning protocol wired


def test_build_script_without_cargo_keeps_python():
    env = dict(os.environ, CARGO="/nonexistent/cargo")
    proc = subprocess.run(
        ["bash", str(REPO / "scripts/build_rust_sidecars.sh")],
        capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0
    assert "Python fallback" in proc.stdout
