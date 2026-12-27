"""RuntimeManager: spec/argv key hygiene, preset, registry, phantom filter."""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "atlas" / "bin"))
sys.path.insert(0, str(REPO / "atlas" / "bin" / "localmodels"))

import installer  # noqa: E402
import runtime_manager as rm  # noqa: E402


def _manager(tmp_path):
    mgr = rm.RuntimeManager(tmp_path / "data", repo_root=tmp_path)
    reg = installer.load_registry(mgr.data_dir)
    runtime_dir = mgr.local_dir / "runtime" / "llama.cpp-b13120-cpu"
    runtime_dir.mkdir(parents=True)
    binary = runtime_dir / "llama-server"
    binary.write_text("#!/bin/sh\n")
    reg["runtime"] = {"kind": "llama.cpp", "version": "b13120",
                      "backend": "cpu", "path": str(runtime_dir),
                      "binary": str(binary), "port": 18123}
    installer.save_registry(mgr.data_dir, reg)
    return mgr


class _Resp(io.BytesIO):
    status = 200
    headers = {}

    def __init__(self, data):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))}


class _Opener:
    def open(self, req, timeout=None):
        return _Resp(b"gguf-bytes")


def _entry():
    return {"id": "qwen-test", "repo": "org/repo", "revision": "abc123",
            "quants": {"Q4_K_M": {"files": [{
                "filename": "qwen-Q4_K_M.gguf", "size": 10,
                "sha256": hashlib.sha256(b"gguf-bytes").hexdigest()}]}}}


def test_spec_key_never_in_argv_and_key_file_0600(tmp_path):
    mgr = _manager(tmp_path)
    spec = mgr.service_spec()
    assert spec.name == "atlas-local-llama"
    assert "--api-key" not in spec.argv
    assert "--api-key-file" in spec.argv
    key = mgr.api_key()
    assert key and all(key not in a for a in spec.argv)
    assert stat.S_IMODE(mgr.api_key_file.stat().st_mode) == 0o600
    assert spec.argv[spec.argv.index("--host") + 1] == "127.0.0.1"
    assert spec.health_url == "http://127.0.0.1:18123/health"
    assert spec.pid_file == mgr.local_dir / "run.pid"


def test_install_model_preset_context_honoured_and_remove(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    monkeypatch.setattr(installer, "download_model",
                        lambda entry, quant, data_dir, **kw:
                        _fake_download(mgr))
    record = mgr.install_model(_entry(), "Q4_K_M", context=8192)
    # Context is the user's call: 8192 installs as chosen (agent-ready
    # >=32768 is guidance at configure time, never a silent floor).
    assert record["context"] == 8192
    assert record["preset_name"] == "qwen-test-q4_k_m"
    preset = mgr.preset_file.read_text()
    assert "[qwen-test-q4_k_m]" in preset
    assert "ctx-size = 8192" in preset
    assert "cache-type-k = q8_0" in preset and "parallel = 1" in preset
    assert mgr.jobs()[-1]["state"] == "ready"

    out = mgr.remove("qwen-test-q4_k_m")
    assert out["reclaimed_bytes"] == 10
    assert mgr.installed()["models"] == []
    with pytest.raises(installer.InstallError):
        mgr.remove("../escape")


def _fake_download(mgr):
    dest = mgr.local_dir / "models" / "qwen-test" / "qwen-Q4_K_M.gguf"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"gguf-bytes")
    return [dest]


def test_phantom_default_filter():
    models = [{"id": "default"},
              {"id": "qwen-test-q4_k_m", "path": "/x.gguf"},
              {"id": "ghost", "path": ""},
              {"id": "other"}]
    assert [m["id"] for m in rm.filter_router_models(models)] == [
        "qwen-test-q4_k_m", "other"]
    assert rm.filter_router_models({"data": models})[0]["id"] == "qwen-test-q4_k_m"
    assert rm.filter_router_models(None) == []


def test_load_unload_router_and_select_fallback(tmp_path, monkeypatch):
    mgr = _manager(tmp_path)
    monkeypatch.setattr(installer, "download_model",
                        lambda entry, quant, data_dir, **kw: _fake_download(mgr))
    mgr.install_model(_entry(), "Q4_K_M")
    calls = []
    monkeypatch.setattr(mgr, "_router",
                        lambda method, path, body=None:
                        calls.append((method, path, body)) or {"ok": True})
    assert mgr.load("qwen-test-q4_k_m") == {"ok": True}
    assert mgr.unload("qwen-test-q4_k_m") == {"ok": True}
    assert calls == [("POST", "/models/load", {"model": "qwen-test-q4_k_m"}),
                     ("POST", "/models/unload", {"model": "qwen-test-q4_k_m"})]
    result = mgr.select("qwen-test-q4_k_m")
    assert result["base_url"] == "http://127.0.0.1:18123/v1"
    # Builder D API may or may not exist in this tree; either way payload
    # is returned and key material is referenced, never embedded.
    assert result["payload"]["api_key_ref"] == "api_keys.txt"
    assert "api_key" not in result["payload"]
    with pytest.raises(installer.InstallError):
        mgr.load("../../etc/passwd")


def test_status_without_runtime(tmp_path):
    mgr = rm.RuntimeManager(tmp_path / "data", repo_root=tmp_path)
    st = mgr.status()
    assert st["running"] is False and st["runtime"] is None
    assert mgr.benchmark.__doc__  # stub exists
