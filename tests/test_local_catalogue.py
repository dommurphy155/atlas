"""Local model catalogue: schema, licence/min-runtime rules, load/get, staleness."""
from __future__ import annotations

import copy
import json
import sys
from datetime import date, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas"))
from bin.localmodels import catalogue as cat  # noqa: E402

EXPECTED_IDS = {
    "lfm3-1.7b", "gemma-4-e2b", "gemma-4-e4b", "gemma-4-12b",
    "gemma-4-26b-a4b", "gemma-4-31b", "qwen3.8-27b", "qwen4-35b-a3b",
    "qwen2.5-coder-1.5b", "qwen2.5-coder-7b", "qwen2.5-coder-14b",
    "qwen3-8b", "qwen3-14b", "qwen3-coder-30b-a3b", "phi-4-mini",
    "devstral-small-24b", "mistral-small-24b", "llama-3.2-1b",
    "llama-3.2-3b", "llama-3.1-8b", "deepseek-r1-distill-qwen-7b",
    "deepseek-r1-distill-llama-8b", "lfm2.5-1.2b", "lfm2.5-2.6b",
}


def _catalogue():
    return cat.load_catalogue()


def test_shipped_catalogue_validates():
    catalogue = _catalogue()
    assert catalogue["schema_version"] == 1
    assert catalogue["catalogue_version"]
    assert catalogue["generated_at"]
    assert cat.validate_catalogue(catalogue) == []
    assert {e["id"] for e in catalogue["entries"]} == EXPECTED_IDS
    # models alias stays in sync for catalogue_update consumers.
    assert [e["id"] for e in catalogue["models"]] == \
        [e["id"] for e in catalogue["entries"]]


def test_load_and_get_entry(tmp_path):
    catalogue = _catalogue()
    entry = cat.get_entry("lfm3-1.7b", catalogue)
    assert entry["display_name"] == "LFM3 1.7B"
    assert cat.get_entry("no-such-model", catalogue) is None
    assert cat.get_entry("gemma-4-e2b")["family"] == "Gemma 4"  # default path
    path = tmp_path / "cat.json"
    path.write_text(json.dumps(catalogue))
    assert cat.load_catalogue(path)["entries"][0]["id"] == \
        catalogue["entries"][0]["id"]
    assert cat.load_catalogue(str(path))["catalogue_version"] == \
        catalogue["catalogue_version"]


def test_entry_schema_fields():
    for entry in _catalogue()["entries"]:
        for field in ("id", "display_name", "family", "params_total",
                      "params_active", "architecture", "context", "licence",
                      "min_runtime", "tool_calling", "coding_tier", "quants",
                      "sources", "verified_at", "verification", "warnings",
                      "deprecated", "successor"):
            assert field in entry, (entry["id"], field)
        arch = entry["architecture"]
        for field in ("layers", "kv_heads", "head_dim", "attn_type",
                      "swa_window", "kv_layers"):
            assert field in arch, (entry["id"], field)
        assert entry["params_active"] <= entry["params_total"]
        assert entry["context"]["recommended"] <= entry["context"]["native"]
        for quant in entry["quants"]:
            assert quant["name"] and quant["files"]
            for f in quant["files"]:
                assert set(f) == {"repo", "revision", "filename",
                                  "size_bytes", "sha256"}


def test_verified_files_have_exact_size_and_sha256():
    for entry in _catalogue()["entries"]:
        if entry["verification"]["files"] != "verified":
            continue
        assert entry["verified_at"]
        for quant in entry["quants"]:
            for f in quant["files"]:
                assert isinstance(f["size_bytes"], int) and f["size_bytes"] > 0
                assert len(f["sha256"]) == 64
                assert len(f["revision"]) == 40
    # The minimum bar from the plan: LFM3 + a Gemma 4 + Qwen fully verified.
    for eid in ("lfm3-1.7b", "gemma-4-e2b", "qwen3.8-27b", "qwen4-35b-a3b"):
        entry = cat.get_entry(eid, _catalogue())
        assert entry["verification"]["files"] == "verified"
        assert entry["verification"]["architecture"] == "verified"


def test_licence_threshold_and_gated_rules():
    catalogue = _catalogue()
    lfm = cat.get_entry("lfm3-1.7b", catalogue)
    threshold = lfm["licence"]["commercial_threshold"]
    assert threshold["metric"] == "annual_revenue_usd"
    assert threshold["limit"] == 10_000_000
    assert "US$10M" in threshold["warning_text"]
    assert threshold["warning_text"] in lfm["warnings"]
    for eid in ("lfm2.5-1.2b", "lfm2.5-2.6b"):
        assert cat.get_entry(eid, catalogue)["licence"][
            "commercial_threshold"]["warning_text"]
    for eid in ("llama-3.2-1b", "llama-3.2-3b", "llama-3.1-8b"):
        assert cat.get_entry(eid, catalogue)["licence"]["gated"] is True
    # Removing the LFM threshold must fail validation.
    broken = copy.deepcopy(catalogue)
    cat.get_entry("lfm3-1.7b", broken)["licence"]["commercial_threshold"] = None
    errors = cat.validate_catalogue(broken)
    assert any("LFM" in e and "commercial_threshold" in e for e in errors)


def test_min_runtime_rules():
    catalogue = _catalogue()
    assert cat.get_entry("lfm3-1.7b", catalogue)["min_runtime"] == \
        {"llama_cpp_build": 11960}
    qwen4 = cat.get_entry("qwen4-35b-a3b", catalogue)
    assert qwen4["min_runtime"] == {"llama_cpp_build": 12969}
    assert any("24GB" in w for w in qwen4["warnings"])
    assert cat.required_min_runtime(catalogue) == 12969
    # Pin below an entry minimum fails; pin at/above passes (dict, str, int).
    errors = cat.validate_catalogue(catalogue, {"version": "b12000"})
    assert any("qwen4-35b-a3b" in e and "b12000" in e for e in errors)
    assert cat.validate_catalogue(catalogue, {"version": "b12969"}) == []
    assert cat.validate_catalogue(catalogue, "b13120") == []
    assert cat.validate_catalogue(catalogue, 13120) == []
    # Shipped runtime_manifest.json beside the catalogue is honoured.
    manifest = REPO / "atlas/bin/localmodels/runtime_manifest.json"
    if manifest.exists():
        assert cat.validate_catalogue(catalogue, manifest) == []


def test_validation_catches_bad_sha_size_and_duplicates():
    catalogue = _catalogue()
    broken = copy.deepcopy(catalogue)
    entry = cat.get_entry("qwen3-8b", broken)
    entry["quants"][0]["files"][0]["sha256"] = "not-a-hash"
    entry["quants"][0]["files"][0]["size_bytes"] = None  # verified but missing
    errors = cat.validate_catalogue(broken)
    assert any("sha256" in e for e in errors)
    assert any("verified" in e for e in errors)

    dup = copy.deepcopy(catalogue)
    dup["entries"].append(copy.deepcopy(dup["entries"][0]))
    dup["models"] = dup["entries"]
    assert any("duplicate id" in e for e in cat.validate_catalogue(dup))

    bad = copy.deepcopy(catalogue)
    cat.get_entry("qwen3-8b", bad)["architecture"]["attn_type"] = "banana"
    cat.get_entry("qwen3-8b", bad)["successor"] = "ghost-model"
    errors = cat.validate_catalogue(bad)
    assert any("attn_type" in e for e in errors)
    assert any("successor" in e for e in errors)
    assert cat.validate_catalogue("nope")
    assert cat.validate_catalogue({})


def test_is_stale():
    today = date(2026, 12, 26)
    fresh = {"verified_at": today.isoformat()}
    assert cat.is_stale(fresh, today=today) is False
    assert cat.is_stale(
        {"verified_at": (today - timedelta(days=90)).isoformat()},
        today=today) is False
    assert cat.is_stale(
        {"verified_at": (today - timedelta(days=91)).isoformat()},
        today=today) is True
    assert cat.is_stale({"verified_at": None}, today=today) is True
    assert cat.is_stale({}, today=today) is True
    assert cat.is_stale(fresh, days=0, today=today + timedelta(days=1)) is True
    # Shipped entries are dated, so staleness is computable for all of them.
    for entry in _catalogue()["entries"]:
        assert isinstance(cat.is_stale(entry, today=today), bool)
