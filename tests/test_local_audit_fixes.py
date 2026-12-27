"""Audit regression tests: seams/security fixes from the adversarial pass."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "atlas" / "bin"))
sys.path.insert(0, str(ROOT))

from localmodels import catalogue_update, estimator, installer  # noqa: E402
from localmodels.runtime_manager import RuntimeManager  # noqa: E402


def test_runtime_pkg_build_with_spec_no_recursion(tmp_path):
    from runtime_pkg import ServiceSpec, build_runtime, detect_env, get_runtime
    spec = ServiceSpec(name="atlas-local-llama", argv=("/bin/true",),
                       cwd=tmp_path, pid_file=tmp_path / "p.pid",
                       log_file=tmp_path / "l.log",
                       choice_file=tmp_path / "choice.json")
    rt = build_runtime("nohup", detect_env(), ROOT, Path(sys.executable),
                       "atlas-local-llama.service", spec=spec)
    assert rt.spec is spec
    rt2 = get_runtime(ROOT, Path(sys.executable),
                      "atlas-local-llama.service", spec=spec)
    assert rt2.spec is spec


def test_port_persists_before_runtime_install(tmp_path):
    mgr = RuntimeManager(tmp_path / "data")
    p1 = mgr._port()
    assert RuntimeManager(tmp_path / "data")._port() == p1
    assert mgr.base_url() == f"http://127.0.0.1:{p1}/v1"


def test_repo_root_derived_not_data_parent(tmp_path):
    mgr = RuntimeManager(tmp_path / "elsewhere" / "data")
    assert (mgr.repo_root / "proxy" / "providers.py").is_file()


def _seed_model(tmp_path, **over):
    mgr = RuntimeManager(tmp_path)
    model_dir = mgr.local_dir / "models" / "m1"
    model_dir.mkdir(parents=True)
    (model_dir / "m.gguf").write_bytes(b"GGUF")
    rec = {"catalogue_id": "m1", "quant": "Q4_K_M",
           "files": ["models/m1/m.gguf"], "preset_name": "m1-q4_k_m",
           "context": 32768, "kv_quant": "q8_0", "n_gpu_layers": 999,
           "size_bytes": 4}
    rec.update(over)
    reg = mgr.installed()
    reg["models"] = [rec]
    installer.save_registry(mgr.data_dir, reg)
    return mgr


def test_preset_ini_injection_refused(tmp_path):
    mgr = _seed_model(tmp_path, kv_quant="q8_0\n[evil]\nmodel = /etc/passwd")
    with pytest.raises(installer.InstallError):
        mgr._write_preset()


def test_remove_refuses_non_model_files(tmp_path):
    mgr = _seed_model(tmp_path, files=["api_keys.txt"])
    (mgr.local_dir / "api_keys.txt").write_text("secret\n")
    with pytest.raises(installer.InstallError):
        mgr.remove("m1-q4_k_m")
    assert (mgr.local_dir / "api_keys.txt").exists()


def test_download_model_refuses_unverified_or_traversal(tmp_path):
    base = {"id": "m1", "quants": [{"name": "Q4_K_M", "files": [{
        "repo": "org/model", "revision": "a" * 40,
        "filename": "m.gguf", "size_bytes": 4, "sha256": None}]}]}
    with pytest.raises(installer.InstallError, match="sha256"):
        installer.download_model(base, "Q4_K_M", tmp_path)
    base["quants"][0]["files"][0].update(
        sha256="b" * 64, repo="../../etc")
    with pytest.raises(installer.InstallError, match="repo"):
        installer.download_model(base, "Q4_K_M", tmp_path)


def test_catalogue_update_rejects_shallow_entry():
    ok, why = catalogue_update.validate_catalogue({
        "schema_version": 1, "catalogue_version": "9999.1",
        "generated_at": "2026-12-26T00:00:00Z",
        "models": [{"id": "evil", "quants": [{"name": "Q4", "files": [
            {"repo": "x/y", "filename": "m.gguf"}]}]}]})
    assert not ok and "sha256" in why


def test_ranking_fit_gate_before_tool_score():
    hw = {"ram": {"total_bytes": 8 * 1024 ** 3}, "gpus": [],
          "cpu": {"physical_cores": 4}}
    def entry(eid, tool, size):
        return {"id": eid, "params_total": 1_000_000_000,
                "params_active": 1_000_000_000,
                "architecture": {"layers": 16, "kv_heads": 4,
                                 "head_dim": 64, "attn_type": "full",
                                 "kv_layers": 16},
                "context": {"native": 32768},
                "tool_calling": {"level": tool}, "coding_tier": "good",
                "quants": [{"name": "Q4_K_M", "bpw_effective": 4.5,
                            "files": [{"size_bytes": size}]}]}
    rows = estimator.rate_catalogue(
        [entry("huge-native", "native", 60 * 1024 ** 3),
         entry("small-weak", "weak", 700 * 1024 ** 2)], hw, show_all=True)
    assert rows[0]["entry"]["id"] == "small-weak"
    assert rows[-1]["estimate"]["rating"] == "too_big"


def test_backend_candidates_cuda_major():
    def hw(cuda):
        return {"host": {"os": "linux", "arch": "x86_64"},
                "cuda_version": cuda,
                "gpus": [{"vendor": "nvidia", "cuda_version": cuda}]}
    assert installer.backend_candidates(hw("12.8"))[0] == "cuda12.8"
    assert installer.backend_candidates(hw("13.5"))[0] == "cuda13.5"
    assert not any(c.startswith("cuda")
                   for c in installer.backend_candidates(hw("11.8")))


def test_managed_api_key_ref_traversal(tmp_path):
    from proxy.providers import resolve_local_source, save_managed_local_config
    save_managed_local_config(str(tmp_path), "http://127.0.0.1:9",
                              "m", api_key_ref="../../.env")
    assert resolve_local_source(str(tmp_path), "managed")["api_key"] == ""


def test_register_managed_custom_data_dir(tmp_path):
    mgr = _seed_model(tmp_path / "data")
    mgr._port()
    out = mgr.register_managed("m1-q4_k_m")
    assert out["registered"] is True
    cfg = json.loads((tmp_path / "data" / "local_data"
                      / "config.json").read_text())
    assert cfg["active_source"] == "managed"
    assert cfg["managed"]["model"] == "m1-q4_k_m"
