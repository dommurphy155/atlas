"""Installer: manifest pin, backend select, download verify, safe extract."""
from __future__ import annotations

import hashlib
import io
import json
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))
sys.path.insert(0, str(REPO / "atlas" / "bin" / "localmodels"))

import installer  # noqa: E402


def test_manifest_pinned_and_complete():
    m = installer.load_manifest()
    assert int(m["version"][1:]) >= 12969
    assert all("latest" not in a["url"] for a in m["assets"])
    keys = {(a["os"], a["arch"], a["backend"]) for a in m["assets"]}
    for want in [("linux", "x64", "cpu"), ("linux", "x64", "vulkan"),
                 ("linux", "x64", "cuda12.8"), ("linux", "x64", "rocm10.0"),
                 ("linux", "arm64", "cpu"), ("macos", "arm64", "metal"),
                 ("macos", "x64", "metal"), ("windows", "x64", "cpu"),
                 ("windows", "x64", "vulkan")]:
        assert want in keys, want
    assert any(k[2].startswith("cuda13") for k in keys if k[0] == "linux")
    for a in m["assets"]:
        assert a["url"].endswith("/" + a["asset"])
        assert m["version"] in a["url"]


@pytest.mark.parametrize("hw,backend", [
    ({"host": {"os": "macos", "arch": "arm64"}, "gpus": []}, "metal"),
    ({"host": {"os": "linux", "arch": "x64"},
      "gpus": [{"vendor": "nvidia"}], "cuda_version": "13.1"}, "cuda13.5"),
    ({"host": {"os": "linux", "arch": "x64"},
      "gpus": [{"vendor": "nvidia"}], "cuda_version": "12.8"}, "cuda12.8"),
    ({"host": {"os": "linux", "arch": "x64"},
      "gpus": [{"vendor": "amd"}], "rocm_present": True}, "rocm10.0"),
    ({"host": {"os": "linux", "arch": "x64"},
      "gpus": [{"vendor": "intel"}]}, "vulkan"),
    ({"host": {"os": "linux", "arch": "arm64"}, "gpus": []}, "cpu"),
    ({"host": {"os": "windows", "arch": "x64"},
      "gpus": [{"vendor": "nvidia"}]}, "cuda13.5"),
    ({"host": {"os": "windows", "arch": "x64"}, "gpus": []}, "cpu"),
])
def test_select_backend(hw, backend):
    asset = installer.select_backend(hw)
    assert asset["backend"] == backend
    assert not asset["fallbacks"] or asset["fallbacks"][-1]["backend"] in ("cpu", "metal")


class _Resp(io.BytesIO):
    def __init__(self, data, status=200):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data))}


class _Opener:
    def __init__(self, data):
        self.data, self.requests = data, []

    def open(self, req, timeout=None):
        self.requests.append(req)
        rng = req.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].rstrip("-"))
            return _Resp(self.data[start:], status=206)
        return _Resp(self.data)


def test_download_resume_and_checksum_fail_deletes(tmp_path):
    data = b"x" * 1000
    sha = hashlib.sha256(data).hexdigest()
    dest = tmp_path / "m.gguf"
    (tmp_path / "m.gguf.part").write_bytes(data[:400])
    opener = _Opener(data)
    installer.download_file("https://example.test/m.gguf", dest,
                            expected_sha256=sha, expected_size=len(data),
                            opener=opener)
    assert dest.read_bytes() == data
    assert opener.requests[0].headers.get("Range") == "bytes=400-"

    bad = tmp_path / "bad.gguf"
    with pytest.raises(installer.InstallError, match="sha256"):
        installer.download_file("https://example.test/bad.gguf", bad,
                                expected_sha256="0" * 64, opener=_Opener(data))
    assert not bad.exists() and not (tmp_path / "bad.gguf.part").exists()

    with pytest.raises(installer.InstallError, match="non-HTTPS"):
        installer.download_file("http://example.test/x", tmp_path / "x")


def test_download_cancel(tmp_path):
    ev = threading.Event()
    ev.set()
    with pytest.raises(installer.Cancelled):
        installer.download_file("https://example.test/m", tmp_path / "m",
                                cancel_event=ev, opener=_Opener(b"y" * 10))


def _tar(path: Path, members: dict[str, bytes]):
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))


def test_extract_traversal_refused(tmp_path):
    evil = tmp_path / "evil.tar.gz"
    _tar(evil, {"../escape.txt": b"no"})
    with pytest.raises(installer.InstallError, match="escapes"):
        installer.extract_safely(evil, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()

    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../../escape2.txt", "no")
    with pytest.raises(installer.InstallError, match="escapes"):
        installer.extract_safely(evil_zip, tmp_path / "out2")


def test_install_runtime_fallback_and_smoke(tmp_path, monkeypatch):
    # Fake archive containing llama-server; first backend (cuda) smoke
    # shows no GPU -> falls back to vulkan -> cpu chain order ends cpu.
    archive = tmp_path / "fake.tar.gz"
    _tar(archive, {"llama-server": b"#!/bin/sh\n"})
    payload = archive.read_bytes()

    def fake_download(url, dest, **kw):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
        return dest
    monkeypatch.setattr(installer, "download_file", fake_download)

    calls = []

    def runner(argv):
        calls.append(argv)
        if "--version" in argv:
            return SimpleNamespace(returncode=0, stdout="version: 1", stderr="")
        return SimpleNamespace(returncode=0, stdout="CPU: none", stderr="")

    hw = {"host": {"os": "linux", "arch": "x64"}, "gpus": [{"vendor": "nvidia"}]}
    record = installer.install_runtime(tmp_path, hardware=hw, runner=runner)
    assert record["backend"] == "cpu"  # gpu backends failed smoke, cpu ok
    assert Path(record["binary"]).name == "llama-server"
    reg = installer.load_registry(tmp_path)
    assert reg["runtime"]["backend"] == "cpu"
    assert reg["jobs"][-1]["state"] == "ready"
    assert record["observed_sha256"]  # verify-on-first-download recorded


def test_download_model_shards_all_or_nothing(tmp_path):
    entry = {"id": "qwen-test", "repo": "org/repo", "revision": "abc123",
             "quants": {"Q4_K_M": {"files": [
                 {"filename": "model-00001-of-00002.gguf", "size": 4,
                  "sha256": hashlib.sha256(b"aaaa").hexdigest()},
                 {"filename": "model-00002-of-00002.gguf", "size": 4,
                  "sha256": "0" * 64}]}}}
    # opener returns aaaa for both -> second shard checksum fails
    with pytest.raises(installer.InstallError):
        installer.download_model(entry, "Q4_K_M", tmp_path,
                                 opener=_Opener(b"aaaa"))
    models = tmp_path / "local_data/models/qwen-test"
    assert not list(models.glob("*.gguf"))  # first shard rolled back


def test_safe_id_traversal():
    for bad in ("../etc", "a/b", "..", "", "a\\b"):
        with pytest.raises(installer.InstallError):
            installer.safe_id(bad)
    assert installer.safe_id("qwen3.8-27b-q4_k_m") == "qwen3.8-27b-q4_k_m"


def test_job_state_machine(tmp_path):
    job = installer.Job(tmp_path, "install_model")
    job.update("downloading", 0.5)
    job.update("ready", 1.0)
    with pytest.raises(installer.InstallError):
        job.update("error")
    reg = installer.load_registry(tmp_path)
    assert reg["jobs"][0]["state"] == "ready"
