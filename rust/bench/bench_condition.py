"""Conditioning benchmark: NumPy reference vs Rust voice sidecar.

Run from the repo root after a release build:
    cargo build --release --offline --manifest-path rust/Cargo.toml
    python3 rust/bench/bench_condition.py [path-to-atlas-voice-sidecar]

NumPy is timed in-process (the voice.py reference algorithm);
Rust is timed end-to-end over its TCP protocol, one connection
per request as the Python client does, so its numbers include
IPC and thread-spawn latency. For pure Rust compute time use
the in-process benchmark:
    cargo test --release -p atlas-voice-sidecar bench_condition \
        -- --ignored --nocapture
Reps are interleaved NumPy/Rust to reduce drift on a loaded
machine, and parity (max abs diff) is reported per size.
"""
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

PORT = 18799
REPO = Path(__file__).resolve().parents[2]
BIN = sys.argv[1] if len(sys.argv) > 1 else str(
    REPO / "rust/target/release/atlas-voice-sidecar")


def numpy_condition(samples):
    """voice.py::_condition_audio_python, verbatim algorithm."""
    x = samples.astype(np.float32, copy=True).reshape(-1)
    x -= float(np.mean(x))
    pad = np.zeros(4000, dtype=np.float32)
    x = np.concatenate((pad, x, pad))
    spectrum = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(x.size, d=1.0 / 16000)
    spectrum *= np.clip((freqs - 50.0) / 40.0, 0.0, 1.0)
    x = np.fft.irfft(spectrum, n=x.size).astype(np.float32)
    peak = float(np.max(np.abs(x)))
    if peak > 0.95:
        x *= 0.95 / peak
    elif 0.0015 < peak < 0.45:
        x *= min(0.9 / peak, 40.0)
    return x


def rust_condition(samples):
    payload = samples.astype("<f4").tobytes()
    with socket.create_connection(("127.0.0.1", PORT)) as sock:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.sendall(f"CONDITION {len(samples)}\n".encode() + payload)
        buf = b""
        while b"\n" not in buf:
            buf += sock.recv(65536)
        head, rest = buf.split(b"\n", 1)
        m = int(head.split()[1])
        while len(rest) < m * 4:
            chunk = sock.recv(1 << 20)
            if not chunk:
                break
            rest += chunk
    return np.frombuffer(rest[: m * 4], dtype="<f4").copy()


def signal(n, rng):
    t = np.arange(n, dtype=np.float32) / 16000
    return (0.3 * np.sin(2 * np.pi * 200 * t)
            + 0.1 * rng.standard_normal(n)).astype(np.float32)


def main():
    proc = subprocess.Popen([BIN, f"127.0.0.1:{PORT}"],
                            stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.3)
        rng = np.random.default_rng(7)
        print(f"{'n':>8} {'total':>8} {'numpy_med':>10} {'rust_med':>10} "
              f"{'numpy_min':>10} {'rust_min':>10} {'maxdiff':>10}")
        for n in [4000, 8000, 16000, 16001, 32000, 47999, 48000,
                  80000, 160000, 960000]:
            x = signal(n, rng)
            reps = 100 if n <= 80000 else 30 if n <= 160000 else 10
            expected = numpy_condition(x)
            got = rust_condition(x)
            diff = float(np.max(np.abs(
                expected.astype(np.float64) - got.astype(np.float64))))
            numpy_ms, rust_ms = [], []
            for _ in range(reps):
                start = time.perf_counter()
                numpy_condition(x)
                numpy_ms.append((time.perf_counter() - start) * 1000)
                start = time.perf_counter()
                rust_condition(x)
                rust_ms.append((time.perf_counter() - start) * 1000)
            print(f"{n:>8} {n + 8000:>8} "
                  f"{statistics.median(numpy_ms):>10.3f} "
                  f"{statistics.median(rust_ms):>10.3f} "
                  f"{min(numpy_ms):>10.3f} {min(rust_ms):>10.3f} "
                  f"{diff:>10.2e}", flush=True)
        # Varying lengths (plan-cache misses, like cumulative
        # partial-STT buffers), 200 distinct lengths around 1-2 s.
        numpy_ms, rust_ms = [], []
        for i in range(200):
            x = signal(16000 + (i * 997) % 16000, rng)
            start = time.perf_counter()
            numpy_condition(x)
            numpy_ms.append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            rust_condition(x)
            rust_ms.append((time.perf_counter() - start) * 1000)
        print(f"varying 1-2s: numpy median "
              f"{statistics.median(numpy_ms):.3f} ms, rust socket median "
              f"{statistics.median(rust_ms):.3f} ms")
    finally:
        proc.terminate()


if __name__ == "__main__":
    main()
