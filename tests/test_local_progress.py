"""Download progress + installation stages (localmodels.progress).

Covers progress math, unknown length (no fabricated %), interrupted
download (.part preserved + Range resume), multi-file individual +
overall, non-TTY fallback (no spam), resize safety, and simulated
TTY frames captured through a tiny terminal emulator: the final
screen must hold each stage exactly once.
"""
from __future__ import annotations

import hashlib
import io
import re
import sys
import tarfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))
sys.path.insert(0, str(REPO / "atlas" / "bin" / "localmodels"))

import installer  # noqa: E402
import progress as prog  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class TtyStream(io.StringIO):
    def isatty(self):
        return True


def final_screen(raw: str) -> list[str]:
    """Replay \\r, \\n, CSI A (up) and CSI 2K (clear line)."""
    screen: list[str] = []
    row = 0
    i = 0
    raw = re.sub(r"\x1b\[(?:3[0-9]|0)m", "", raw)  # colours
    while i < len(raw):
        ch = raw[i]
        if ch == "\x1b":
            m = re.match(r"\x1b\[([0-9;]*)([A-Za-z])", raw[i:])
            assert m, raw[i:i + 10]
            n, cmd = m.group(1), m.group(2)
            if cmd == "A":
                row = max(0, row - int(n or 1))
            elif cmd == "K":
                while len(screen) <= row:
                    screen.append("")
                screen[row] = ""
            i += m.end()
        elif ch == "\r":
            i += 1
        elif ch == "\n":
            row += 1
            i += 1
        else:
            while len(screen) <= row:
                screen.append("")
            screen[row] += ch
            i += 1
    return [line for line in screen if line.strip()]


# ---------------------------------------------------------------------------
# Progress math
# ---------------------------------------------------------------------------

def test_tracker_speed_eta_and_fraction():
    clock = FakeClock()
    tracker = prog_tracker = installer.ProgressTracker(10_000, clock=clock)
    event = tracker.update(0)
    assert event["fraction"] == 0.0 and event["speed_bps"] is None
    assert event["eta_seconds"] is None
    clock.advance(1.0)
    event = tracker.update(2_000)  # 2000 B/s
    assert event["fraction"] == pytest.approx(0.2)
    assert event["speed_bps"] == pytest.approx(2_000)
    assert event["eta_seconds"] == pytest.approx(4.0)
    clock.advance(1.0)
    event = tracker.update(5_000)  # inst 3000, EMA 0.7*2000+0.3*3000
    assert event["speed_bps"] == pytest.approx(2_300)
    assert event["eta_seconds"] == pytest.approx(5_000 / 2_300)
    assert event["fraction_known"] is True
    del prog_tracker


def test_tracker_unknown_total_no_fabricated_percent_or_eta():
    clock = FakeClock()
    tracker = installer.ProgressTracker(None, clock=clock)
    tracker.update(0)
    clock.advance(2.0)
    event = tracker.update(4_000)
    assert event["total_bytes"] is None
    assert event["fraction_known"] is False
    assert event["eta_seconds"] is None
    assert event["speed_bps"] == pytest.approx(2_000)
    line = prog.progress_line("m.gguf", event["done_bytes"],
                              event["total_bytes"], event["speed_bps"],
                              event["eta_seconds"],
                              event["elapsed_seconds"], width=80)
    assert "%" not in line and "ETA" not in line
    assert "3.9 KB" in line and "elapsed" in line


def test_tracker_restart_resets_speed():
    clock = FakeClock()
    tracker = installer.ProgressTracker(10_000, clock=clock)
    tracker.update(5_000)  # resumed bytes: not speed
    clock.advance(1.0)
    assert tracker.update(6_000)["speed_bps"] == pytest.approx(1_000)
    event = tracker.update(100)  # Range ignored, restarted
    assert event["speed_bps"] is None and event["eta_seconds"] is None


def test_bar_and_line_known_total():
    assert prog.bar(0.5, 10) == "█████░░░░░"
    assert prog.bar(2.0, 4) == "████"  # clamped
    line = prog.progress_line("model-Q4_K_M.gguf", 1_200_000_000,
                              2_900_000_000, 18_000_000, 95, 60, width=100)
    assert "41%" in line and "1.1 GB/2.7 GB" in line
    assert "17.2 MB/s" in line and "ETA 1:35" in line
    assert len(line) <= 100


@pytest.mark.parametrize("width", [24, 32, 40, 60, 80, 120])
def test_progress_line_fits_any_width(width):
    for total in (2_900_000_000, None):
        line = prog.progress_line(
            "a-very-long-model-name-Q4_K_M-00001-of-00002.gguf",
            1_200_000_000, total, 18_000_000, 95, 60, width=width)
        assert len(line) <= width, (width, line)


# ---------------------------------------------------------------------------
# TTY stages + bar, in place
# ---------------------------------------------------------------------------

def _feed_install(renderer, clock):
    renderer({"state": "installing_runtime", "stage": "runtime",
              "backend": "cpu"})
    for done in (0, 2_500_000, 5_000_000, 10_000_000):
        clock.advance(0.5)
        renderer({"state": "downloading", "stage": "runtime",
                  "file": "llama.tar.gz", "done_bytes": done,
                  "total_bytes": 10_000_000, "speed_bps": 5_000_000,
                  "eta_seconds": (10_000_000 - done) / 5_000_000,
                  "elapsed_seconds": done / 5_000_000})
    renderer({"state": "installing", "stage": "runtime",
              "detail": "extracting"})
    renderer({"state": "stage_done", "stage": "runtime",
              "detail": "llama.cpp b13120 (cpu)"})
    for done in (0, 1_000_000, 2_000_000):
        clock.advance(0.5)
        renderer({"state": "downloading", "stage": "download",
                  "file": "m.gguf", "done_bytes": done,
                  "total_bytes": 2_000_000, "speed_bps": 2_000_000,
                  "eta_seconds": (2_000_000 - done) / 2_000_000,
                  "elapsed_seconds": done / 2_000_000})
    renderer({"state": "verifying", "stage": "verify"})
    renderer({"state": "registering", "stage": "install",
              "detail": "m-q4"})
    renderer.finish()


def test_tty_frames_update_in_place_no_repeated_lines():
    clock = FakeClock()
    stream = TtyStream()
    renderer = prog.InstallProgress(stream=stream, clock=clock,
                                    width_fn=lambda: 80)
    _feed_install(renderer, clock)
    raw = stream.getvalue()
    assert "\x1b[" in raw and "A" in raw  # cursor-up redraws happened
    screen = final_screen(raw)
    assert screen == [
        "[✓] Install llama.cpp runtime — llama.cpp b13120 (cpu)",
        "[✓] Download model",
        "[✓] Verify checksum",
        "[✓] Register model — m-q4",
        screen[4],
        screen[5],
    ]
    assert "100%" in screen[4] and "m.gguf" in screen[4]
    assert "overall" in screen[5] and "100%" in screen[5]
    # Each stage appears once on the final screen (no scrollback spam).
    for label in ("Install llama.cpp runtime", "Download model",
                  "Verify checksum", "Register model"):
        assert sum(label in line for line in screen) == 1


def test_tty_mid_download_stage_markers():
    clock = FakeClock()
    renderer = prog.InstallProgress(stream=TtyStream(), clock=clock,
                                    width_fn=lambda: 80)
    renderer({"state": "skipped", "stage": "runtime",
              "detail": "already installed"})
    clock.advance(0.5)
    renderer({"state": "downloading", "stage": "download",
              "file": "m.gguf", "done_bytes": 500, "total_bytes": 1000,
              "speed_bps": 100, "eta_seconds": 5,
              "elapsed_seconds": 5})
    lines = renderer.render_lines()
    assert lines[0] == "[✓] Install llama.cpp runtime — already installed"
    assert lines[1] == "[▶] Download model"
    assert lines[2] == "[ ] Verify checksum"
    assert lines[3] == "[ ] Register model"
    assert "50%" in lines[4]


def test_tty_resize_safe():
    clock = FakeClock()
    width = [100]
    stream = TtyStream()
    renderer = prog.InstallProgress(stream=stream, clock=clock,
                                    width_fn=lambda: width[0])
    event = {"state": "downloading", "stage": "download",
             "file": "a-very-long-model-name-Q4_K_M.gguf",
             "done_bytes": 1_200_000_000, "total_bytes": 2_900_000_000,
             "speed_bps": 18_000_000, "eta_seconds": 95,
             "elapsed_seconds": 60}
    renderer(event)
    for w in (40, 28, 120, 60):  # resize between frames
        width[0] = w
        clock.advance(0.5)
        renderer(event)
        assert all(len(line) < w for line in renderer.render_lines())
    renderer.finish()
    screen = final_screen(stream.getvalue())
    assert all(len(line) < 60 for line in screen)


def test_tty_cancelled_leaves_resume_note():
    clock = FakeClock()
    stream = TtyStream()
    renderer = prog.InstallProgress(stream=stream, clock=clock,
                                    width_fn=lambda: 90)
    renderer({"state": "downloading", "stage": "download",
              "file": "m.gguf", "done_bytes": 10, "total_bytes": 100,
              "speed_bps": 5, "eta_seconds": 18, "elapsed_seconds": 2})
    renderer.cancelled()
    screen = final_screen(stream.getvalue())
    assert any(line.startswith("[!] Download model")
               and "resume" in line for line in screen)


def test_multi_file_individual_and_overall_lines():
    renderer = prog.InstallProgress(stream=TtyStream(),
                                    clock=FakeClock(),
                                    width_fn=lambda: 100)
    renderer({"state": "downloading", "stage": "download",
              "file": "m-00002-of-00002.gguf", "file_index": 2,
              "file_count": 2, "file_done_bytes": 500,
              "file_total_bytes": 1000, "done_bytes": 1500,
              "total_bytes": 2000, "speed_bps": 100,
              "eta_seconds": 5, "elapsed_seconds": 15})
    lines = renderer.render_lines()
    assert "(2/2)" in lines[-2] and "50%" in lines[-2]
    # overall aggregates all 4 stages: runtime skipped(1)+download .75 /4 = 44%
    assert "overall" in lines[-1] and "44%" in lines[-1]


# ---------------------------------------------------------------------------
# Non-TTY fallback
# ---------------------------------------------------------------------------

def test_non_tty_periodic_no_spam_no_ansi():
    clock = FakeClock()
    stream = io.StringIO()
    renderer = prog.InstallProgress(stream=stream, clock=clock)
    renderer({"state": "skipped", "stage": "runtime",
              "detail": "already installed"})
    for i in range(200):  # 200 chunks over 20 seconds
        clock.advance(0.1)
        done = (i + 1) * 5_000
        renderer({"state": "downloading", "stage": "download",
                  "file": "m.gguf", "done_bytes": done,
                  "total_bytes": 1_000_000, "speed_bps": 50_000,
                  "eta_seconds": (1_000_000 - done) / 50_000,
                  "elapsed_seconds": i * 0.1})
    renderer({"state": "verifying", "stage": "verify"})
    renderer({"state": "registering", "stage": "install"})
    renderer.finish()
    out = stream.getvalue()
    assert "\x1b" not in out
    lines = [line for line in out.splitlines() if line.strip()]
    # Stage transitions (<= 2 per stage) + periodic progress only.
    assert len(lines) <= 35, lines
    assert lines[0].startswith("[✓] Install llama.cpp runtime")
    assert any(line.startswith("[▶] Download model") for line in lines)
    assert any("100%" in line for line in lines)
    assert lines[-1].startswith("[✓] Register model")


def test_non_tty_unknown_size_periodic_only():
    clock = FakeClock()
    stream = io.StringIO()
    renderer = prog.InstallProgress(stream=stream, clock=clock)
    for i in range(100):  # 10 seconds of chunks, unknown total
        clock.advance(0.1)
        renderer({"state": "downloading", "stage": "download",
                  "file": "m.gguf", "done_bytes": (i + 1) * 1000,
                  "total_bytes": None, "speed_bps": 10_000,
                  "eta_seconds": None, "elapsed_seconds": i * 0.1})
    renderer.finish()
    out = stream.getvalue()
    # No fabricated download %/ETA; overall stage % is allowed.
    assert "ETA" not in out
    assert all("%" not in l for l in out.splitlines() if "m.gguf" in l)
    progress_lines = [line for line in out.splitlines()
                      if "m.gguf" in line]
    assert 1 <= len(progress_lines) <= 4  # ~one per 5s + final


# ---------------------------------------------------------------------------
# Download producers: unknown size, multi-file, interrupt/resume
# ---------------------------------------------------------------------------

class _Resp(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers if headers is not None else {
            "Content-Length": str(len(data))}


class _Opener:
    """Serves per-URL payloads; honours Range like a real server."""

    def __init__(self, payloads, headers=True):
        self.payloads = payloads  # filename -> bytes
        self.requests = []
        self.headers = headers

    def open(self, req, timeout=None):
        self.requests.append(req)
        name = req.full_url.rsplit("/", 1)[-1]
        data = self.payloads[name]
        rng = req.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].rstrip("-"))
            body = data[start:]
            return _Resp(body, status=206,
                         headers={"Content-Length": str(len(body))}
                         if self.headers else {})
        return _Resp(data, headers={"Content-Length": str(len(data))}
                     if self.headers else {})


def test_download_unknown_size_events(tmp_path):
    payload = b"G" * 5000
    events = []
    files = [{"filename": "m.gguf",
              "download_url": "https://example.test/m.gguf"}]
    installer.download_descriptor_files(
        files, tmp_path, progress_cb=events.append,
        opener=_Opener({"m.gguf": payload}, headers=False))
    assert events[0]["done_bytes"] == 0
    assert events[0]["total_bytes"] is None  # unknown, not invented
    assert events[0]["fraction_known"] is False
    assert events[0]["eta_seconds"] is None
    assert events[-1]["done_bytes"] == len(payload)
    assert (tmp_path / "m.gguf").read_bytes() == payload


def test_download_multi_file_events(tmp_path):
    a, b = b"a" * 4000, b"b" * 6000
    events = []
    files = [
        {"filename": "m-00001-of-00002.gguf", "size_bytes": len(a),
         "sha256": hashlib.sha256(a).hexdigest(),
         "download_url": "https://example.test/m-00001-of-00002.gguf"},
        {"filename": "m-00002-of-00002.gguf", "size_bytes": len(b),
         "sha256": hashlib.sha256(b).hexdigest(),
         "download_url": "https://example.test/m-00002-of-00002.gguf"},
    ]
    installer.download_descriptor_files(
        files, tmp_path, progress_cb=events.append,
        opener=_Opener({"m-00001-of-00002.gguf": a,
                        "m-00002-of-00002.gguf": b}))
    assert {e["file_count"] for e in events} == {2}
    assert {e["file_index"] for e in events} == {1, 2}
    second = [e for e in events if e["file_index"] == 2]
    assert second[0]["file_done_bytes"] == 0
    assert second[0]["done_bytes"] == len(a)  # overall includes shard 1
    assert events[-1]["done_bytes"] == len(a) + len(b)
    assert events[-1]["total_bytes"] == len(a) + len(b)
    assert events[-1]["file_fraction"] == 1.0
    assert all(e["stage"] == "download" for e in events)


class _FlakyResp:
    status = 200

    def __init__(self, first_chunk):
        self.headers = {"Content-Length": "10000"}
        self._chunk = first_chunk

    def read(self, _n=-1):
        if self._chunk is not None:
            chunk, self._chunk = self._chunk, None
            return chunk
        raise ConnectionResetError("connection dropped")


class _FlakyOpener:
    def open(self, req, timeout=None):
        return _FlakyResp(b"x" * 3000)


def test_interrupted_download_keeps_part_and_resumes(tmp_path):
    payload = b"x" * 10_000
    dest = tmp_path / "m.gguf"
    with pytest.raises(ConnectionResetError):
        installer.download_file(
            "https://example.test/m.gguf", dest,
            expected_size=len(payload),
            expected_sha256=hashlib.sha256(payload).hexdigest(),
            opener=_FlakyOpener())
    part = tmp_path / "m.gguf.part"
    assert part.exists() and part.stat().st_size == 3000  # resume point

    opener = _Opener({"m.gguf": payload})
    events = []
    installer.download_file(
        "https://example.test/m.gguf", dest,
        expected_size=len(payload),
        expected_sha256=hashlib.sha256(payload).hexdigest(),
        progress_cb=lambda f, d, t: events.append((f, d, t)),
        opener=opener)
    assert opener.requests[0].headers.get("Range") == "bytes=3000-"
    assert events[0] == (0.3, 3000, 10_000)  # first frame = resumed
    assert events[-1] == (1.0, 10_000, 10_000)
    assert dest.read_bytes() == payload
    assert not part.exists()


def test_cancel_keeps_part_for_resume(tmp_path):
    payload = b"y" * 10_000
    cancel = threading.Event()
    events = []

    def cb(frac, done, total):
        events.append(done)
        if done >= 3000:
            cancel.set()

    # Chunked body so cancel lands mid-stream.
    class Chunked(_Resp):
        def read(self, n=-1):
            return super().read(1000)

    class Opener:
        def open(self, req, timeout=None):
            return Chunked(payload)

    with pytest.raises(installer.Cancelled):
        installer.download_file("https://example.test/m.gguf",
                                tmp_path / "m.gguf",
                                progress_cb=cb, cancel_event=cancel,
                                opener=Opener())
    part = tmp_path / "m.gguf.part"
    assert part.exists() and 0 < part.stat().st_size < len(payload)


def test_install_runtime_progress_events(tmp_path):
    def tar_bytes(members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755
                tf.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    main = tar_bytes({"llama-server": b"#!/bin/sh\n" + b"z" * 5000})
    sidecar = tar_bytes({"libggml.so": b"w" * 3000})
    manifest = {"version": "b9999", "assets": [{
        "os": "linux", "arch": "x64", "backend": "cpu",
        "asset": "llama.tar.gz", "url": "https://example.test/llama.tar.gz",
        "sha256": None,
        "sidecars": [{"asset": "cudart.tar.gz",
                      "url": "https://example.test/cudart.tar.gz",
                      "sha256": None}]}]}
    events = []
    record = installer.install_runtime(
        tmp_path, hardware={"host": {"os": "linux", "arch": "x64"},
                            "gpus": []},
        manifest=manifest, progress_cb=events.append,
        opener=_Opener({"llama.tar.gz": main, "cudart.tar.gz": sidecar}),
        runner=lambda argv: SimpleNamespace(
            returncode=0, stdout="version: 1", stderr=""))
    assert record["backend"] == "cpu"
    downloads = [e for e in events if e["state"] == "downloading"]
    assert downloads and all(e["stage"] == "runtime" for e in downloads)
    assert {e["file_count"] for e in downloads} == {2}
    assert downloads[-1]["done_bytes"] == len(main) + len(sidecar)
    assert downloads[-1]["total_bytes"] == len(main) + len(sidecar)
    details = [e.get("detail") for e in events]
    assert "extracting" in details
    assert any("smoke-testing" in str(d) for d in details)
    assert events[-1]["state"] == "stage_done"
    assert events[-1]["stage"] == "runtime"


def test_overall_aggregates_all_stages_not_phase_bytes():
    import io, sys
    sys.path.insert(0, "atlas/bin")
    from localmodels.progress import InstallProgress
    p = InstallProgress(stream=io.StringIO(), tty=False)
    # Runtime download completes its bytes: overall must NOT be 100%
    p({"state": "downloading", "stage": "runtime", "file": "rt.zip",
       "file_index": 1, "file_count": 1, "done_bytes": 100,
       "total_bytes": 100, "file_done_bytes": 100,
       "file_total_bytes": 100})
    assert p.overall_fraction() < 0.30
    lines = p.render_lines(80)
    assert any("overall" in l and "100%" not in l for l in lines)
    # Model download resets byte counter: overall monotonic, <100
    before = p.overall_fraction()
    p({"state": "stage_done", "stage": "runtime"})
    p({"state": "downloading", "stage": "download", "file": "m.gguf",
       "file_index": 1, "file_count": 2, "done_bytes": 786_900_000,
       "total_bytes": 786_900_000, "file_done_bytes": 786_900_000,
       "file_total_bytes": 786_900_000})
    assert before <= p.overall_fraction() < 0.60
    p({"state": "verifying", "stage": "verify"})
    assert p.overall_fraction() < 1.0
    p.finish()
    assert p.overall_fraction() == 1.0
