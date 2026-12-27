"""Local model discovery dashboard: service layer (mocked localmodels)
+ endpoint auth/CSRF/reauth shapes (plan §6).

The shared ``localmodels`` package is built in parallel, so these tests
inject fake modules with the plan interfaces
(``hardware.detect_hardware/summarize``, ``catalogue.load_catalogue``,
``estimator.rate_catalogue``, ``runtime_manager.RuntimeManager``) and pin
the dashboard's normalisation, filtering, job and auth behaviour.
"""
from __future__ import annotations

import sys
import time
import warnings
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from dashboard.api.services import local_discovery_service as lds  # noqa: E402

PW = "pw-Long-Enough-1"
PROFILE = {
    "host": {"os": "linux", "arch": "x86_64", "hostname": "gpu-box"},
    "cpu": {"model": {"value": "Test CPU"}, "physical_cores": 8},
    "ram": {"total_bytes": 32_000_000_000},
    "gpus": [{"vendor": "nvidia", "name": "RTX Test 12GB",
              "memory": {"kind": "dedicated",
                         "total_bytes": 12_000_000_000},
              "bandwidth_gbs": {"value": 360, "source": "lookup_table"}}],
    "disk": {"data_dir_free_bytes": 100_000_000_000},
    "existing_runtimes": [],
}
ENTRIES = [
    {"id": "small-7b", "display_name": "Small 7B", "params_total": 7_000_000_000,
     "licence": {"name": "Apache-2.0"},
     "tool_calling": {"level": "native"}, "coding_tier": "good",
     "quants": [{"name": "Q4_K_M", "files": [{"size_bytes": 4_400_000_000}]},
                {"name": "Q8_0", "size_bytes": 7_500_000_000}]},
    {"id": "huge-70b", "display_name": "Huge 70B",
     "params_total": 70_000_000_000, "licence": {"name": "Llama", "gated": True},
     "quants": [{"name": "Q4_K_M", "size_bytes": 40_000_000_000}]},
    {"id": "lfm-test", "display_name": "LFM Test", "params_total": 1_700_000_000,
     "licence": {"name": "LFM Open License v1.0",
                 "commercial_threshold": {
                     "metric": "annual_revenue_usd", "limit": 10_000_000,
                     "warning_text": "Commercial use below US$10M revenue only"}},
     "quants": [{"name": "Q4_K_M", "size_bytes": 1_100_000_000}]},
]
VERDICTS = [
    {"catalogue_id": "small-7b", "quant": "Q4_K_M", "rating": "runs_well",
     "agent_ready": True, "recommended_context": 32768,
     "est_decode_tok_s": {"value": 55, "kind": "estimated"},
     "est_prefill_tok_s": {"value": 900, "kind": "estimated"},
     "ttft_seconds": {"32768": 36.0}},
    {"catalogue_id": "small-7b", "quant": "Q8_0", "rating": "limitations",
     "agent_ready": True, "est_decode_tok_s": {"value": 30}},
    {"catalogue_id": "huge-70b", "quant": "Q4_K_M", "rating": "too_big"},
    {"catalogue_id": "lfm-test", "quant": "Q4_K_M",
     "rating": "not_recommended", "agent_ready": False,
     "est_decode_tok_s": {"value": 3}},
]


class FakeRuntimeManager:
    state: dict = {}

    def __init__(self, data_dir=None):
        self.data_dir = data_dir
        FakeRuntimeManager.state.setdefault("models", [
            {"preset_name": "small-7b-q4_k_m", "catalogue_id": "small-7b",
             "quant": "Q4_K_M", "size_bytes": 4_400_000_000,
             "context": 32768, "loaded": False},
            {"preset_name": "default", "size_bytes": 0},  # phantom router entry
        ])
        FakeRuntimeManager.state.setdefault("running", True)
        FakeRuntimeManager.state.setdefault("block_install", False)

    def status(self):
        # Real RuntimeManager.status shape: nested runtime + flat state.
        return {"runtime": {"kind": "llama.cpp", "version": "b12969",
                            "backend": "cuda", "port": 9931},
                "models": list(self.state["models"]), "jobs": [],
                "running": self.state["running"], "healthy": True,
                "base_url": "http://127.0.0.1:9931/v1", "port": 9931}

    def installed(self):
        return {"models": list(self.state["models"]),
                "runtime": self.status()["runtime"]}

    def install_runtime(self, hardware=None, progress_cb=None):
        if progress_cb:
            progress_cb({"fraction": 1.0, "message": "runtime ready"})
        return {"ok": True, "version": "b12969"}

    def install_model(self, entry, quant, context=32768,
                      kv_quant="q8_0", progress_cb=None):
        catalogue_id = entry["id"] if isinstance(entry, dict) else entry
        if self.state["block_install"]:
            # Cooperative cancel arrives via the progress hook raising.
            for _ in range(250):
                if progress_cb:
                    progress_cb({"fraction": 0.1, "message": "downloading"})
                time.sleep(0.02)
            return {"ok": False, "error": "never cancelled"}
        if progress_cb:
            progress_cb({"fraction": 0.5, "message": "downloading"})
            progress_cb({"fraction": 1.0, "message": "ready"})
        return {"ok": True, "preset_name": f"{catalogue_id}-{quant.lower()}"}

    def select(self, preset):
        return {"preset_name": preset, "registered": True}

    def benchmark(self, preset_name):
        return {"ok": True, "preset_name": preset_name,
                "measured": {"decode_tok_s": 51.2}}

    def load_model(self, preset_name):
        return {"ok": True, "loaded": preset_name}

    def unload_model(self, preset_name):
        return {"ok": True, "unloaded": preset_name}

    def uninstall_model(self, preset_name):
        self.state["models"] = [m for m in self.state["models"]
                                if m["preset_name"] != preset_name]
        return {"ok": True}

    def start_runtime(self):
        self.state["running"] = True
        return {"ok": True}

    def stop_runtime(self):
        self.state["running"] = False
        return {"ok": True}

    def restart_runtime(self):
        return {"ok": False, "error": "GPU backend failed"}

    def logs(self):
        return "llama-server: failed to initialise CUDA"

    def cancel_job(self, job_id):
        return {"ok": True}


def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


@pytest.fixture()
def fake_localmodels(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_DATA_DIR", str(tmp_path))
    for var in ("ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL",
                "ATLAS_LOCAL_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    FakeRuntimeManager.state = {}
    pkg = _mod("localmodels")
    pkg.__path__ = []
    mods = {
        "localmodels": pkg,
        "localmodels.hardware": _mod(
            "localmodels.hardware",
            detect_hardware=lambda data_dir=None, refresh=False: dict(PROFILE),
            summarize=lambda profile: ["RTX Test 12GB · 12 GB VRAM"]),
        "localmodels.catalogue": _mod(
            "localmodels.catalogue",
            load_catalogue=lambda: {"catalogue_version": "test-1",
                                    "models": [dict(e) for e in ENTRIES]},
            get_entry=lambda cid: next(
                (dict(e) for e in ENTRIES if e["id"] == cid), None)),
        "localmodels.estimator": _mod(
            "localmodels.estimator",
            # Real shapes: rate_catalogue -> [{entry, quant, estimate}],
            # estimate(entry, quant, hardware) -> flat verdict.
            rate_catalogue=lambda entries, profile, context=32768,
            kv_quant="q8_0", show_all=False: [
                {"entry": e, "quant": e["quants"][0],
                 "estimate": next(v for v in VERDICTS
                                  if v["catalogue_id"] == e["id"]
                                  and v["quant"] == e["quants"][0]["name"])}
                for e in entries],
            estimate=lambda entry, quant, profile, context=32768,
            kv_quant="q8_0": dict(next(
                v for v in VERDICTS
                if v["catalogue_id"] == entry["id"]
                and v["quant"] == quant["name"]))),
        "localmodels.runtime_manager": _mod(
            "localmodels.runtime_manager",
            RuntimeManager=FakeRuntimeManager),
    }
    for name, m in mods.items():
        monkeypatch.setitem(sys.modules, name, m)
    lds._hw_cache.update(at=0.0, payload=None)
    yield tmp_path
    lds._hw_cache.update(at=0.0, payload=None)


def _wait_job(job_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = lds.get_job(job_id)
        if job["state"] in ("ready", "error", "cancelled"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} never finished: {job}")


# ---------------------------------------------------------------------------
# Service layer
# ---------------------------------------------------------------------------
def test_hardware_payload_and_summary(fake_localmodels):
    out = lds.hardware(refresh=True)
    assert out["ok"] is True
    assert out["hardware"]["host"]["hostname"] == "gpu-box"
    assert out["hardware"]["gpus"][0]["bandwidth_gbs"]["value"] == 360
    assert out["summary"] == ["RTX Test 12GB · 12 GB VRAM"]
    assert out["env_overrides"]["active"] is False


def test_catalogue_merges_estimates_and_filters(fake_localmodels):
    out = lds.catalogue(show_all=False, context=32768, kv_quant="q8_0")
    assert out["ok"] is True and out["catalogue_version"] == "test-1"
    ids = [m["id"] for m in out["models"]]
    assert ids == ["small-7b"]  # too_big + not_recommended hidden
    q = out["models"][0]["quants"][0]
    assert q["size_bytes"] == 4_400_000_000  # summed from files[]
    assert q["rating"] == "runs_well" and q["agent_ready"] is True
    assert q["est_decode_tok_s"]["value"] == 55
    assert q["est_prefill_tok_s"]["value"] == 900
    assert q["ttft_seconds"]["32768"] == 36.0
    assert out["models"][0]["tool_calling"]["level"] == "native"

    all_out = lds.catalogue(show_all=True)
    assert [m["id"] for m in all_out["models"]] == \
        ["small-7b", "huge-70b", "lfm-test"]
    huge, lfm = all_out["models"][1], all_out["models"][2]
    assert huge["gated"] is True
    assert huge["quants"][0]["rating"] == "too_big"
    assert lfm["licence"]["commercial_threshold"]["limit"] == 10_000_000


def test_installed_filters_phantom_and_totals_disk(fake_localmodels):
    out = lds.installed()
    assert out["available"] is True
    assert [m["preset_name"] for m in out["models"]] == ["small-7b-q4_k_m"]
    assert out["disk_total_bytes"] == 4_400_000_000
    assert out["runtime"]["version"] == "b12969"
    assert out["runtime"]["port"] == 9931


def test_install_job_progress_and_ready(fake_localmodels):
    job = lds.install_model_job("small-7b", "Q4_K_M", 32768, "q8_0")
    assert job["kind"] == "install_model" and job["state"] in (
        "queued", "running", "ready")
    done = _wait_job(job["id"])
    assert done["state"] == "ready" and done["progress"] == 1.0
    assert done["result"]["preset_name"] == "small-7b-q4_k_m"


def test_job_cancel(fake_localmodels):
    FakeRuntimeManager.state["block_install"] = True
    job = lds.install_model_job("small-7b", "Q4_K_M", 32768, "q8_0")
    view = lds.cancel_job(job["id"])
    assert view["state"] in ("cancelling", "cancelled")
    assert _wait_job(job["id"])["state"] == "cancelled"
    with pytest.raises(lds.LocalDiscoveryError):
        lds.get_job("no-such-job")


def test_runtime_action_and_error_log_excerpt(fake_localmodels):
    assert lds.runtime_action("stop")["ok"] is True
    assert lds.installed()["runtime"]["running"] is False
    bad = lds.runtime_action("restart")
    assert bad["ok"] is False
    assert "failed to initialise CUDA" in bad["log_excerpt"]
    with pytest.raises(lds.LocalDiscoveryError):
        lds.runtime_action("explode")


def test_load_unload_delete_benchmark(fake_localmodels):
    assert lds.load_model("small-7b-q4_k_m", True)["ok"] is True
    assert lds.load_model("small-7b-q4_k_m", False)["ok"] is True
    job = _wait_job(lds.benchmark_job("small-7b-q4_k_m")["id"])
    assert job["result"]["measured"]["decode_tok_s"] == 51.2
    out = lds.delete_model("small-7b-q4_k_m")
    assert out["ok"] is True and out["installed"]["models"] == []


def test_select_writes_managed_slot_and_switches(fake_localmodels,
                                                 monkeypatch):
    calls = {}
    monkeypatch.setattr(lds, "save_managed",
                        lambda url, model, runtime_version=None:
                        calls.update(save=(url, model, runtime_version)))
    monkeypatch.setattr(lds, "set_active",
                        lambda source: calls.update(active=source))
    from dashboard.api.services import model_service
    monkeypatch.setattr(model_service, "switch",
                        lambda provider, model: {"ok": True,
                                                 "provider": provider,
                                                 "model": model})
    out = lds.select_model("small-7b-q4_k_m")
    assert out["ok"] is True and out["active_source"] == "managed"
    assert calls["save"] == ("http://127.0.0.1:9931/v1",
                             "small-7b-q4_k_m", "b12969")
    assert calls["active"] == "managed"
    with pytest.raises(lds.LocalDiscoveryError):
        lds.select_model("not-installed")


def test_env_overrides_surfaced_without_key_value(fake_localmodels,
                                                  monkeypatch):
    monkeypatch.setenv("ATLAS_LOCAL_BASE_URL", "http://127.0.0.1:1234/v1")
    monkeypatch.setenv("ATLAS_LOCAL_API_KEY", "sekret-value")
    env = lds.env_overrides()
    assert env["active"] is True
    assert env["vars"]["ATLAS_LOCAL_BASE_URL"] == "http://127.0.0.1:1234/v1"
    assert env["vars"]["ATLAS_LOCAL_API_KEY"] is True
    assert "sekret-value" not in str(env)
    assert "ATLAS_LOCAL_BASE_URL" in env["warning"]


def test_local_config_two_source_and_legacy_shapes(fake_localmodels,
                                                   monkeypatch):
    two = {"active_source": "managed",
           "custom": {"base_url": "http://127.0.0.1:8000/v1",
                      "model": "mine", "api_key": "k1"},
           "managed": {"base_url": "http://127.0.0.1:9931/v1",
                       "model": "small-7b-q4_k_m",
                       "api_key_ref": "api_keys.txt",
                       "runtime_version": "b12969"}}
    fake = _mod("proxy.providers", load_local_config=lambda dd: two)
    monkeypatch.setattr(lds, "_providers", lambda: fake)
    out = lds.local_config()
    assert out["active_source"] == "managed"
    assert out["base_url"] == "http://127.0.0.1:9931/v1"
    assert out["custom"]["model"] == "mine"
    assert out["custom"]["has_api_key"] is True
    assert "k1" not in str(out)

    legacy = _mod("proxy.providers",
                  load_local_config=lambda dd: {
                      "base_url": "http://127.0.0.1:8000/v1",
                      "model": "old", "api_key": ""})
    monkeypatch.setattr(lds, "_providers", lambda: legacy)
    out = lds.local_config()
    assert out["active_source"] == "custom" and out["model"] == "old"
    assert out["managed"]["base_url"] == ""


def test_missing_backend_is_clear_error_not_crash(fake_localmodels,
                                                  monkeypatch):
    for name in ("localmodels.catalogue", "bin.localmodels.catalogue",
                 "atlas.bin.localmodels.catalogue",
                 "localmodels.runtime_manager",
                 "bin.localmodels.runtime_manager",
                 "atlas.bin.localmodels.runtime_manager"):
        monkeypatch.setitem(sys.modules, name, None)
    out = lds.catalogue()
    assert out["ok"] is False and out["models"] == []
    assert "not available yet" in out["error"]
    with pytest.raises(lds.LocalDiscoveryError):
        lds.install_model_job("small-7b", "Q4_K_M", 32768, "q8_0")
    # Installed view still renders (registry-on-disk fallback).
    assert lds.installed()["ok"] is True


# ---------------------------------------------------------------------------
# Endpoints: session / CSRF / reauth shapes
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(_db_env, fake_localmodels):
    from _chat_helpers import signed_in_client
    # opentelemetry in this venv emits a DeprecationWarning on app import
    # and pyproject turns those into errors (pre-existing; the existing
    # router tests error the same way). Import under a local ignore.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        return signed_in_client(PW, step_up=True)


@pytest.fixture()
def anon(_db_env, fake_localmodels):
    from fastapi.testclient import TestClient

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from dashboard.api.main import app
    return TestClient(app)


def test_endpoints_require_session(client, anon):
    for path in ("/api/models/local/hardware",
                 "/api/models/local/catalogue",
                 "/api/models/local/installed",
                 "/api/models/local/jobs/abc"):
        assert anon.get(path).status_code == 401, path
        assert client.get(path).status_code in (200, 404), path
    assert anon.post("/api/models/local/load",
                     json={"preset_name": "x"}).status_code in (401, 403)


def test_catalogue_and_hardware_endpoint_payloads(client):
    hw = client.get("/api/models/local/hardware?refresh=true")
    assert hw.status_code == 200
    assert hw.json()["hardware"]["host"]["hostname"] == "gpu-box"
    cat = client.get("/api/models/local/catalogue?show_all=true"
                     "&context=32768&kv_quant=q8_0")
    assert cat.status_code == 200
    assert cat.json()["count"] == 3
    bad = client.get("/api/models/local/catalogue?kv_quant=bogus")
    assert bad.status_code == 400


def test_install_select_delete_reauth_strict(client):
    # Wrong / missing password -> 403, nothing started.
    r = client.post("/api/models/local/install", json={
        "catalogue_id": "small-7b", "quant": "Q4_K_M", "password": "wrong"})
    assert r.status_code == 403
    r = client.post("/api/models/local/select", json={
        "preset_name": "small-7b-q4_k_m"})
    assert r.status_code == 403
    r = client.request("DELETE",
                       "/api/models/local/installed/small-7b-q4_k_m",
                       json={"password": "wrong"})
    assert r.status_code == 403
    r = client.post("/api/models/local/runtime/install",
                    json={"password": "wrong"})
    assert r.status_code == 403

    # Correct password -> job / action proceeds.
    r = client.post("/api/models/local/install", json={
        "catalogue_id": "small-7b", "quant": "Q4_K_M", "context": 32768,
        "kv_quant": "q8_0", "password": PW})
    assert r.status_code == 200, r.text
    job_id = r.json()["id"]
    r = client.get(f"/api/models/local/jobs/{job_id}")
    assert r.status_code == 200 and r.json()["job"]["id"] == job_id
    r = client.request("DELETE",
                       "/api/models/local/installed/small-7b-q4_k_m",
                       json={"password": PW})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


def test_mutations_require_csrf(client):
    from fastapi.testclient import TestClient

    from dashboard.api.main import app
    no_csrf = TestClient(app)
    no_csrf.cookies.set("atlas_session", client.cookies.get("atlas_session"))
    no_csrf.cookies.set("atlas_csrf", client.cookies.get("atlas_csrf"))
    # No x-csrf-token header -> rejected even with a valid session.
    r = no_csrf.post("/api/models/local/load",
                     json={"preset_name": "small-7b-q4_k_m"})
    assert r.status_code == 403
    r = client.post("/api/models/local/load",
                    json={"preset_name": "small-7b-q4_k_m"})
    assert r.status_code == 200 and r.json()["ok"] is True
    r = client.post("/api/models/local/runtime/restart")
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "CUDA" in r.json()["log_excerpt"]
    r = client.post("/api/models/local/runtime/bogus")
    assert r.status_code == 404
