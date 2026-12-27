"""Builder C: model configuration, deployment, multi-model management.

Covers: descriptor normalisation (B v1 / list / catalogue / loose),
quant+context validation, memory estimates, summary rendering,
interactive configure (no download), mock-server download
progress/cancel/resume, deploy end-to-end, multi-model registry ops,
preset generation with advanced options, `atlas models` CLI.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import sys
import threading
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "atlas" / "bin"))

import local_cli  # noqa: E402
from localmodels import deployment as dep  # noqa: E402
from localmodels import installer  # noqa: E402
from localmodels.runtime_manager import RuntimeManager  # noqa: E402

GIB = 1024 ** 3
HW = {"gpus": [{"vendor": "nvidia", "name": "RTX 3060",
                "memory": {"kind": "dedicated", "total_bytes": 12 * GIB,
                           "usable_bytes": 11 * GIB}}],
      "ram": {"total_bytes": 32 * GIB}}
ARCH = {"layers": 32, "kv_heads": 8, "head_dim": 128, "attn_type": "full"}


def _entry():
    return {"id": "qwen-test-8b", "display_name": "Qwen Test 8B",
            "params_total": 8_000_000_000, "architecture": ARCH,
            "context": {"native": 131072, "recommended": 32768},
            "quants": [
                {"name": "Q4_K_M", "files": [{
                    "repo": "org/qwen-gguf", "revision": "a" * 40,
                    "filename": "qwen-Q4_K_M.gguf",
                    "size_bytes": 5 * GIB, "sha256": "b" * 64}]},
                {"name": "Q8_0", "files": [{
                    "repo": "org/qwen-gguf", "revision": "a" * 40,
                    "filename": "qwen-Q8_0.gguf",
                    "size_bytes": 9 * GIB, "sha256": "c" * 64}]},
            ]}


def _descriptor(quant="Q4_K_M", size=5 * GIB):
    return {"descriptor_version": 1, "source": "hf",
            "display_name": "Qwen-GGUF", "suggested_preset": "qwen-q4_k_m",
            "catalogue_id": None, "repo_id": "org/qwen-gguf",
            "revision": "a" * 40, "quant": quant,
            "filename": f"qwen-{quant}.gguf",
            "filenames": [f"qwen-{quant}.gguf"],
            "files": [{"repo_id": "org/qwen-gguf", "revision": "a" * 40,
                       "filename": f"qwen-{quant}.gguf",
                       "size_bytes": size, "sha256": "d" * 64,
                       "download_url": "https://huggingface.co/org/"
                       f"qwen-gguf/resolve/{'a' * 40}/qwen-{quant}.gguf"}],
            "download_url": None, "size_bytes": size,
            "params_total": 8_000_000_000, "architecture": "qwen3",
            "context_max": 131072, "context_recommended": 32768,
            "licence": None, "gated": False, "local_path": None,
            "base_url": None, "model_id": None, "runtime_kind": None,
            "estimate": None, "warnings": [],
            "metadata": {"architecture": ARCH}}


# ---------------------------------------------------------------------------
# Normalisation + quant options
# ---------------------------------------------------------------------------

def test_normalize_catalogue_descriptor_and_list_merge():
    model = dep.normalize_descriptor(_entry())
    assert [q["name"] for q in model["quants"]] == ["Q4_K_M", "Q8_0"]
    assert model["context_max"] == 131072
    assert dep.default_quant(model)["name"] == "Q4_K_M"

    single = dep.normalize_descriptor(_descriptor())
    assert [q["name"] for q in single["quants"]] == ["Q4_K_M"]
    assert single["architecture"] == ARCH  # from metadata

    merged = dep.normalize_descriptor(
        [_descriptor("Q2_K", 3 * GIB), _descriptor("Q4_K_M"),
         _descriptor("F16", 16 * GIB)])
    assert [q["name"] for q in merged["quants"]] == ["Q2_K", "Q4_K_M", "F16"]
    # chosen option keeps its own descriptor for deploy
    assert dep.quant_option(merged, "F16")["descriptor"]["quant"] == "F16"


def test_normalize_loose_shape_groups_quants_and_shards():
    model = dep.normalize_descriptor({
        "source": "huggingface", "repo_id": "org/Model-GGUF",
        "filenames": ["Model-Q4_K_M-00001-of-00002.gguf",
                      "Model-Q4_K_M-00002-of-00002.gguf",
                      "Model-Q8_0.gguf", "mmproj-Model-f16.gguf"],
        "context_max": 65536, "metadata": {}})
    by_name = {q["name"]: q for q in model["quants"]}
    assert set(by_name) == {"Q4_K_M", "Q8_0"}  # only what exists
    assert len([f for f in by_name["Q4_K_M"]["files"]
                if not f["mmproj"]]) == 2  # shards stay together
    assert any(f["mmproj"] for f in by_name["Q8_0"]["files"])


def test_quant_options_sizes_memory_and_invalid_quant():
    model = dep.normalize_descriptor(_entry())
    options = dep.quant_options(model, HW, context=32768)
    q4 = options[0]
    assert q4["download_size_bytes"] == 5 * GIB
    assert q4["memory"]["weights_bytes"] == 5 * GIB
    assert q4["memory"]["kv_bytes"] > 0
    assert q4["fits"] == "vram"
    with pytest.raises(dep.ConfigError, match="not available.*Q4_K_M, Q8_0"):
        dep.build_config(model, quant="Q2_K")  # not offered, never invented


# ---------------------------------------------------------------------------
# Context + advanced validation, memory warnings
# ---------------------------------------------------------------------------

def test_context_8192_allowed_with_agent_warning():
    model = dep.normalize_descriptor(_entry())
    config = dep.build_config(model, context=8192, hardware=HW)
    assert config["context"] == 8192  # Dominic's example: honoured
    result = dep.validate_config(model, config, HW)
    assert result["ok"]
    assert any("agent-ready" in w and "8192" in w
               for w in result["warnings"])
    # presets only up to native; custom allowed within native
    assert [o["value"] for o in dep.context_options(model)] == \
        [4096, 8192, 16384, 32768, 65536]
    assert dep.build_config(model, context="48k")["context"] == 49152
    with pytest.raises(dep.ConfigError, match="exceeds this model's native"):
        dep.build_config(model, context=262144)
    with pytest.raises(dep.ConfigError, match="below the 512"):
        dep.build_config(model, context=128)


def test_memory_estimate_vram_and_ram_warnings():
    model = dep.normalize_descriptor(_entry())
    mem = dep.memory_estimate(model, "Q8_0", 65536, HW)
    assert mem["total_bytes"] == mem["weights_bytes"] + mem["kv_bytes"] \
        + mem["overhead_bytes"]
    assert mem["fits"] in ("ram_offload", "too_big", "vram")
    small_hw = {"gpus": [{"vendor": "nvidia", "name": "GTX 1650",
                          "memory": {"kind": "dedicated",
                                     "total_bytes": 4 * GIB,
                                     "usable_bytes": 3 * GIB}}],
                "ram": {"total_bytes": 8 * GIB}}
    mem = dep.memory_estimate(model, "Q8_0", 32768, small_hw)
    assert mem["fits"] == "too_big"
    assert any("OOM" in w for w in mem["warnings"])
    # unknown architecture: KV labelled unknown, total is a floor
    bare = dep.normalize_descriptor(
        {"source": "hf", "repo_id": "org/x", "filename": "x-Q4_K_M.gguf",
         "size": 4 * GIB, "metadata": {}})
    mem = dep.memory_estimate(bare, "Q4_K_M", 32768, HW)
    assert mem["kv_bytes"] is None
    assert any("KV cache size unknown" in w for w in mem["warnings"])


def test_advanced_defaults_and_validation():
    model = dep.normalize_descriptor(_entry())
    config = dep.build_config(model, advanced={
        "gpu_layers": "20", "cpu_threads": "8", "batch_size": "1024",
        "flash_attention": True, "kv_quant": "Q4_0", "backend": "cuda12.8"})
    assert config["advanced"] == {
        "gpu_layers": 20, "cpu_threads": 8, "batch_size": 1024,
        "flash_attention": "on", "kv_quant": "q4_0", "backend": "cuda"}
    assert dep.default_config(model)["advanced"] == dep.ADVANCED_DEFAULTS
    for bad in ({"kv_quant": "q3_0"}, {"backend": "tpu"},
                {"gpu_layers": 1000}, {"cpu_threads": 0},
                {"flash_attention": "maybe"}, {"nope": 1}):
        with pytest.raises(dep.ConfigError):
            dep.build_config(model, advanced=bad)


# ---------------------------------------------------------------------------
# Summary + interactive configure (downloads nothing)
# ---------------------------------------------------------------------------

def test_summary_rendering():
    model = dep.normalize_descriptor(_entry())
    config = dep.build_config(model, quant="Q8_0", context=8192,
                              advanced={"gpu_layers": 20}, hardware=HW)
    text = dep.render_summary(model, config, HW,
                              runtime={"version": "b13120",
                                       "backend": "cuda12.8"})
    for needle in ("Qwen Test 8B", "Q8_0", "8192", "b13120", "RTX 3060",
                   "20 layers", "Download: 9.0 GB", "Memory:",
                   "[I]nstall", "[B]ack", "agent-ready"):
        assert needle in text, needle


def test_configure_interactively_back_and_advanced():
    model = dep.normalize_descriptor(_entry())
    answers = iter([
        "2",        # quant Q8_0
        "8192",     # custom context (allowed, warned)
        "",         # skip advanced
        "b",        # Back at summary
        "1",        # quant Q4_K_M
        "4",        # context 32K preset
        "a",        # edit advanced
        "20", "8", "", "on", "", "",  # gpu/threads/batch/flash/kv/backend
        "i",        # Install
    ])
    out = []
    config = dep.configure_interactively(
        model, hardware=HW, input_fn=lambda prompt="": next(answers),
        output_fn=out.append)
    assert config["quant"] == "Q4_K_M"
    assert config["context"] == 32768
    assert config["advanced"]["gpu_layers"] == 20
    assert config["advanced"]["cpu_threads"] == 8
    assert config["advanced"]["flash_attention"] == "on"
    joined = "\n".join(out)
    assert "Deployment summary" in joined and "Q8_0" in joined
    # quit at quant step
    assert dep.configure_interactively(
        model, hardware=HW, input_fn=lambda prompt="": "q",
        output_fn=lambda *a: None) is None


# ---------------------------------------------------------------------------
# Mock-server download: progress, cancel, resume, checksum
# ---------------------------------------------------------------------------

class _Server:
    def __init__(self, payload: bytes, drip=0.0):
        self.payload, self.drip, self.ranges = payload, drip, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                start = 0
                rng = self.headers.get("Range")
                if rng:
                    start = int(rng.split("=")[1].rstrip("-"))
                    outer.ranges.append(start)
                body = outer.payload[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                import time
                try:
                    for i in range(0, len(body), 65536):
                        self.wfile.write(body[i:i + 65536])
                        self.wfile.flush()
                        if outer.drip:
                            time.sleep(outer.drip)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # client cancelled; that's the point

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                     Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *a):
        self.httpd.shutdown()

    def url(self, name="model-Q4_K_M.gguf"):
        return f"http://127.0.0.1:{self.port}/{name}"


def test_download_progress_cancel_resume_mock_server(tmp_path):
    payload = b"GGUF" + b"x" * (2 * 1024 * 1024)
    sha = hashlib.sha256(payload).hexdigest()
    files = [{"filename": "model-Q4_K_M.gguf", "size_bytes": len(payload),
              "sha256": sha}]
    with _Server(payload, drip=0.01) as server:
        files[0]["download_url"] = server.url()
        events, cancel = [], threading.Event()

        def cb(event):
            events.append(event)
            if event["done_bytes"] > 600_000:
                cancel.set()

        with pytest.raises(installer.Cancelled):
            installer.download_descriptor_files(
                files, tmp_path, progress_cb=cb, cancel_event=cancel)
        part = tmp_path / "model-Q4_K_M.gguf.part"
        assert part.exists() and 0 < part.stat().st_size < len(payload)
        assert events and events[-1]["speed_bps"]
        assert events[-1]["eta_seconds"] is not None
        assert "ETA" in installer.format_progress(events[-1], "m.gguf")

        # Resume: Range request from the partial size, checksum verifies.
        done = installer.download_descriptor_files(files, tmp_path)
        assert done[0].read_bytes() == payload
        assert server.ranges and server.ranges[-1] > 0


def test_download_checksum_mismatch_rolls_back_shards(tmp_path):
    payload = b"a" * 1000
    with _Server(payload) as server:
        files = [
            {"filename": "m-00001-of-00002.gguf",
             "download_url": server.url("m-00001-of-00002.gguf"),
             "size_bytes": len(payload),
             "sha256": hashlib.sha256(payload).hexdigest()},
            {"filename": "m-00002-of-00002.gguf",
             "download_url": server.url("m-00002-of-00002.gguf"),
             "size_bytes": len(payload), "sha256": "0" * 64},
        ]
        with pytest.raises(installer.InstallError, match="sha256"):
            installer.download_descriptor_files(files, tmp_path)
        assert not list(tmp_path.glob("*.gguf"))  # all-or-nothing


def test_disk_precheck_message(tmp_path, monkeypatch):
    monkeypatch.setattr(installer.shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 1024})())
    with pytest.raises(installer.InstallError, match="not enough disk"):
        installer.disk_precheck(tmp_path, 5 * GIB)


# ---------------------------------------------------------------------------
# Deploy + multi-model registry
# ---------------------------------------------------------------------------

def _manager_with_runtime(tmp_path):
    mgr = RuntimeManager(tmp_path / "data", repo_root=REPO)
    runtime_dir = mgr.local_dir / "runtime" / "llama.cpp-b13120-cpu"
    runtime_dir.mkdir(parents=True)
    binary = runtime_dir / "llama-server"
    binary.write_text("#!/bin/sh\n")
    reg = installer.load_registry(mgr.data_dir)
    reg["runtime"] = {"kind": "llama.cpp", "version": "b13120",
                      "backend": "cpu", "path": str(runtime_dir),
                      "binary": str(binary), "port": 18199}
    installer.save_registry(mgr.data_dir, reg)
    return mgr


def _url_descriptor(server, name, payload):
    return {"descriptor_version": 1, "source": "url",
            "display_name": Path(name).stem, "suggested_preset":
            Path(name).stem.lower(), "quant": dep.parse_quant(name),
            "filename": name, "filenames": [name],
            "files": [{"filename": name, "size_bytes": len(payload),
                       "sha256": hashlib.sha256(payload).hexdigest(),
                       "download_url": server.url(name)}],
            "download_url": server.url(name), "size_bytes": len(payload),
            "context_max": 131072, "metadata": {"architecture": ARCH},
            "warnings": []}


def test_deploy_end_to_end_and_multi_model_ops(tmp_path):
    mgr = _manager_with_runtime(tmp_path)
    payload = b"GGUF" + b"y" * 10000
    with _Server(payload) as server:
        model = dep.normalize_descriptor(
            _url_descriptor(server, "alpha-Q4_K_M.gguf", payload))
        config = dep.build_config(model, context=8192, hardware=HW,
                                  advanced={"gpu_layers": 20,
                                            "cpu_threads": 8,
                                            "batch_size": 1024,
                                            "flash_attention": "on"})
        result = dep.deploy(model, config, mgr.data_dir, manager=mgr,
                            hardware=HW)
        assert result["preset_name"] == "alpha-q4_k_m"
        assert result["context"] == 8192
        assert result["registered"] is True
        assert any("agent-ready" in w for w in result["warnings"])
        preset = mgr.preset_file.read_text()
        for needle in ("[alpha-q4_k_m]", "ctx-size = 8192",
                       "n-gpu-layers = 20", "threads = 8",
                       "batch-size = 1024", "flash-attn = on",
                       "cache-type-k = q8_0"):
            assert needle in preset, needle
        from proxy.providers import load_local_config
        cfg = load_local_config(str(mgr.data_dir))
        assert cfg["managed"]["model"] == "alpha-q4_k_m"
        assert cfg["active_source"] == "custom"  # install != select

        # second model, then switch / reconfigure / remove
        model2 = dep.normalize_descriptor(
            _url_descriptor(server, "beta-Q8_0.gguf", payload))
        dep.deploy(model2, dep.build_config(model2, hardware=HW),
                   mgr.data_dir, manager=mgr, hardware=HW)
        listed = mgr.list_models()
        assert {m["preset_name"] for m in listed} == \
            {"alpha-q4_k_m", "beta-q8_0"}
        assert all(m["size_on_disk_bytes"] == len(payload)
                   for m in listed)

        mgr.switch_model("beta-q8_0", load=False)
        cfg = load_local_config(str(mgr.data_dir))
        assert cfg["active_source"] == "managed"
        assert cfg["managed"]["model"] == "beta-q8_0"
        assert [m["preset_name"] for m in mgr.list_models()
                if m["active"]] == ["beta-q8_0"]

        out = mgr.reconfigure("beta-q8_0", context=16384,
                              advanced={"kv_quant": "q4_0",
                                        "gpu_layers": "auto"})
        assert out["context"] == 16384
        preset = mgr.preset_file.read_text()
        beta = preset.split("[beta-q8_0]")[1]
        assert "ctx-size = 16384" in beta
        assert "cache-type-k = q4_0" in beta
        assert "n-gpu-layers" not in beta  # auto = runtime decides
        with pytest.raises(installer.InstallError, match="quant change"):
            mgr.reconfigure("beta-q8_0", quant="Q4_K_M")

        removed = mgr.remove("beta-q8_0")
        assert removed["reclaimed_bytes"] == len(payload)
        assert removed["was_active"] is True
        cfg = load_local_config(str(mgr.data_dir))
        assert cfg["managed"]["model"] == ""  # not pointed at a ghost
        assert cfg["active_source"] == "custom"
        assert [m["preset_name"] for m in mgr.list_models()] == \
            ["alpha-q4_k_m"]


def test_deploy_existing_and_path_sources(tmp_path):
    mgr = _manager_with_runtime(tmp_path)
    existing = dep.normalize_descriptor({
        "descriptor_version": 1, "source": "existing",
        "display_name": "ollama-model", "base_url": "http://127.0.0.1:11434/v1",
        "model_id": "ollama-model", "runtime_kind": "ollama",
        "files": [], "warnings": [], "metadata": {}})
    result = dep.deploy(existing, dep.build_config(existing), mgr.data_dir,
                        manager=mgr, activate=True)
    assert result["source"] == "existing"
    from proxy.providers import load_local_config
    cfg = load_local_config(str(mgr.data_dir))
    assert cfg["active_source"] == "custom"
    assert cfg["custom"]["model"] == "ollama-model"

    gguf = tmp_path / "mine-Q5_K_M.gguf"
    gguf.write_bytes(b"GGUF" + b"z" * 500)
    path_model = dep.normalize_descriptor({
        "source": "path", "local_path": str(gguf),
        "filename": gguf.name, "quant": "Q5_K_M", "metadata": {}})
    result = dep.deploy(path_model,
                        dep.build_config(path_model, context=8192),
                        mgr.data_dir, manager=mgr)
    assert result["external_path"] == str(gguf.resolve())
    assert str(gguf.resolve()) in mgr.preset_file.read_text()
    removed = mgr.remove(result["preset_name"])
    assert removed["external_file_kept"] is True
    assert gguf.exists()  # user's file never deleted


def test_preset_tamper_refused(tmp_path):
    mgr = _manager_with_runtime(tmp_path)
    reg = installer.load_registry(mgr.data_dir)
    reg["models"] = [{"preset_name": "evil", "files": ["models/x.gguf"],
                      "context": 8192,
                      "advanced": {"flash_attention": "on\nmodel = /etc/passwd"}}]
    installer.save_registry(mgr.data_dir, reg)
    with pytest.raises(installer.InstallError, match="flash_attention"):
        mgr._write_preset()


def test_backend_preference_and_passthrough(tmp_path, monkeypatch):
    hw = {"host": {"os": "linux", "arch": "x64"},
          "gpus": [{"vendor": "nvidia"}], "cuda_version": "12.8"}
    assert installer.select_backend(hw)["backend"] == "cuda12.8"
    assert installer.select_backend(hw, backend="cpu")["backend"] == "cpu"
    assert installer.select_backend(hw, backend="cuda")["backend"] == "cuda12.8"
    with pytest.raises(installer.InstallError, match="no llama.cpp metal"):
        installer.select_backend(hw, backend="metal")
    seen = {}
    monkeypatch.setattr(installer, "install_runtime",
                        lambda data_dir, **kw: seen.update(kw) or
                        {"backend": kw.get("backend")})
    mgr = RuntimeManager(tmp_path / "data", repo_root=REPO)
    mgr.install_runtime(backend="vulkan")
    assert seen["backend"] == "vulkan"


# ---------------------------------------------------------------------------
# CLI: atlas models + dry-run downloads nothing
# ---------------------------------------------------------------------------

@pytest.fixture()
def _cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(local_cli, "_hardware", lambda: HW)
    return tmp_path


def test_cli_models_help_dry_run_and_connect(_cli_env, capsys):
    assert local_cli.dispatch_models(["--help"]) == 0
    assert "atlas models" in capsys.readouterr().out
    assert local_cli.dispatch_models(["bogus"]) == 2

    # Dry-run: summary shown, nothing downloaded, no registry models.
    rc = local_cli.dispatch_models(
        ["install", "--hf", "org/Model-GGUF", "--file", "Model-Q4_K_M.gguf",
         "--context", "8192", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "Deployment summary" in out and "8192" in out
    assert "dry run — nothing downloaded" in out
    assert not list((_cli_env / "data").rglob("*.gguf"))

    # Invalid quant for a catalogue model: error, no download.
    catalogue = json.loads(
        (REPO / "atlas/bin/localmodels/catalogue.json").read_text())
    first = (catalogue.get("models") or catalogue["entries"])[0]
    rc = local_cli.dispatch(
        ["install", first["id"], "--quant", "Q2_K", "--dry-run"])
    assert rc == 2
    assert "not available" in capsys.readouterr().err

    assert local_cli.dispatch_models(["list"]) == 0
    assert "no managed models" in capsys.readouterr().out
    assert local_cli.dispatch_models(
        ["connect", "http://127.0.0.1:11434", "llama3"]) == 0
    assert "connected llama3" in capsys.readouterr().out
    from proxy.providers import load_local_config
    cfg = load_local_config(str(_cli_env / "data"))
    assert cfg["custom"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert cfg["active_source"] == "custom"


def test_cli_models_install_config_switch_remove(_cli_env, capsys,
                                                  monkeypatch):
    # Pre-register a dummy runtime so deploy skips runtime download;
    # model bytes come from the loopback mock server via --descriptor.
    mgr = _manager_with_runtime(_cli_env)
    payload = b"GGUF" + b"w" * 5000
    with _Server(payload) as server:
        desc_file = _cli_env / "desc.json"
        desc_file.write_text(json.dumps(
            _url_descriptor(server, "gamma-Q4_K_M.gguf", payload)))
        rc = local_cli.dispatch_models(
            ["install", "--descriptor", str(desc_file),
             "--context", "8192", "--yes"])
        assert rc == 0, capsys.readouterr().err
        assert "installed gamma-q4_k_m" in capsys.readouterr().out

        assert local_cli.dispatch_models(["list"]) == 0
        out = capsys.readouterr().out
        assert "gamma-q4_k_m" in out and "total:" in out

        assert local_cli.dispatch_models(
            ["config", "gamma-q4_k_m", "--context", "32768",
             "--threads", "4"]) == 0
        assert "ctx 32768" in capsys.readouterr().out
        assert "threads = 4" in mgr.preset_file.read_text()

        assert local_cli.dispatch_models(["config", "gamma-q4_k_m"]) == 0
        assert "context: 32768" in capsys.readouterr().out

        # switch would start/load the dummy runtime; stub those seams.
        monkeypatch.setattr(RuntimeManager, "start",
                            lambda self: {"ok": True})
        monkeypatch.setattr(RuntimeManager, "load",
                            lambda self, preset: {"ok": True})
        monkeypatch.setattr(RuntimeManager, "health",
                            lambda self, timeout_s=2.0: {"healthy": True})
        assert local_cli.dispatch_models(["switch", "gamma-q4_k_m"]) == 0
        assert local_cli.dispatch_models(["list"]) == 0
        assert "(active)" in capsys.readouterr().out

        assert local_cli.dispatch_models(["remove", "gamma-q4_k_m"]) == 0
        assert "reclaimed" in capsys.readouterr().out
        assert mgr.list_models() == []


def test_cli_noninteractive_install_requires_yes(_cli_env, capsys):
    rc = local_cli.dispatch_models(
        ["install", "--hf", "org/Model-GGUF", "--file", "Model-Q4_K_M.gguf",
         "--context", "8192"])
    assert rc == 2
    assert "--yes" in capsys.readouterr().err
    assert not list((_cli_env / "data").rglob("*.gguf"))
