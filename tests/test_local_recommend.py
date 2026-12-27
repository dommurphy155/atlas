"""Recommendation ranking (Builder D): fixture hardware profiles --
RTX 3060 12GB (Dominic's tested box), CPU-only 12GB VPS, Apple M1 8GB,
24GB card, AMD/Intel -- against the shipped catalogue.  Ranking must be
dynamic (catalogue + hardware), diverse, and honest about agent-ready.
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from localmodels.catalogue import load_catalogue
from localmodels.recommend import normalize_hardware, recommend

GIB = 1024 ** 3
ENTRIES = load_catalogue()["entries"]


def _gpu(name, vendor, total_gib, bw, flops, kind="dedicated", usable_gib=None):
    return {"vendor": vendor, "name": name,
            "memory": {"kind": kind, "total_bytes": int(total_gib * GIB),
                       "usable_bytes": int((usable_gib or total_gib) * GIB)},
            "bandwidth_gbs": {"value": bw}, "flops_tflops": {"value": flops},
            "usable_for_compute": True}


def _hw(gpus, ram_gib=30, disk_gib=201, cores=6):
    return {"cpu": {"physical_cores": cores, "logical_cores": cores * 2},
            "ram": {"total_bytes": int(ram_gib * GIB)}, "gpus": gpus,
            "disk": {"data_dir_free_bytes": int(disk_gib * GIB)}}


# Dominic's tested machine: RTX 3060 12GB, Ryzen 5 5600, 30GB RAM,
# 201GB disk; qwen3-8b Q5_K_M worked with Claude Code.
HW_3060 = _hw([_gpu("NVIDIA GeForce RTX 3060", "nvidia", 12, 360, 50)])
HW_CPU_VPS = _hw([], ram_gib=12)
HW_M1_8GB = _hw([_gpu("Apple M1", "apple", 8, 68.25, 5.2,
                      kind="unified", usable_gib=6)], ram_gib=8, cores=8)
HW_24GB = _hw([_gpu("NVIDIA GeForce RTX 4090", "nvidia", 24, 1008, 330)],
              ram_gib=64)
HW_AMD_16GB = _hw([_gpu("AMD Radeon RX 7800 XT", "amd", 16, 624, 74)],
                  ram_gib=32)
HW_INTEL_16GB = _hw([_gpu("Intel Arc A770", "intel", 16, 512, 35)],
                    ram_gib=32)


def _ids(rows):
    return [r["id"] for r in rows]


def test_3060_top_pick_is_tested_qwen3_8b_q5_full_gpu_agent_ready():
    rows = recommend(HW_3060, ENTRIES)
    assert len(rows) == 5
    top = rows[0]
    assert top["id"] == "qwen3-8b"
    assert top["quant"] == "Q5_K_M"          # the quant proven on this box
    assert top["context"] >= 32768
    assert top["rating"] == "runs_well"
    assert top["agent_ready"] is True
    assert top["memory"]["pool"] == "vram"
    assert top["memory"]["full_gpu"] is True
    assert top["memory"]["offloaded"] is False
    assert top["memory"]["fit_gib"] < 12
    decode = top["est_decode_tok_s"]
    assert decode["kind"] == "estimated" and 20 < decode["value"] < 60
    assert "±30%" in decode["note"]


def test_3060_shortlist_sensible_and_diverse():
    rows = recommend(HW_3060, ENTRIES)
    # Bigger high-tier models before tiny fast ones; not 3x one family.
    assert _ids(rows)[:2] == ["qwen3-8b", "gemma-4-12b"]
    families = Counter(r["family"].split()[0].lower().rstrip("0123456789.-")
                       for r in rows)
    assert max(families.values()) <= 2
    assert all(r["rating"] in ("runs_well", "limitations") for r in rows)
    assert all(r["context"] >= 32768 for r in rows)
    assert all(r["score_breakdown"] and r["reasons"] for r in rows)
    assert [r["rank"] for r in rows] == [1, 2, 3, 4, 5]


def test_cpu_only_vps_never_agent_ready_prefill_honesty():
    rows = recommend(HW_CPU_VPS, ENTRIES)
    assert len(rows) == 5
    assert all(r["memory"]["pool"] == "cpu" for r in rows)
    # Fitting + decoding is not agent-ready when 32K prefill takes
    # tens of minutes; every row must say so.
    assert all(r["agent_ready"] is False for r in rows)
    assert all(r["ttft_seconds"]["32768"] > 180 for r in rows)
    assert all(any("agent" in w.lower() or "prefill" in w.lower()
                   for w in r["warnings"]) for r in rows)
    # Small models only on a 12GB CPU box.
    assert all(r["params_total_b"] <= 9 for r in rows)


def test_apple_m1_8gb_unified_small_models():
    rows = recommend(HW_M1_8GB, ENTRIES)
    assert len(rows) == 5
    assert all(r["memory"]["pool"] == "unified" for r in rows)
    assert all(r["memory"]["fit_gib"] <= 8 for r in rows)
    assert rows[0]["params_total_b"] <= 6
    assert "Metal" in rows[0]["backend_note"]
    # At least the top picks are genuinely agent-usable, with the
    # slow-prefill warning attached where TTFT is long.
    assert rows[0]["agent_ready"] is True
    for r in rows:
        if (r["ttft_seconds"]["32768"] or 0) > 60:
            assert any("prefill" in w.lower() for w in r["warnings"])


def test_24gb_card_scales_up_not_hardcoded_top3():
    rows = recommend(HW_24GB, ENTRIES)
    assert len(rows) == 5
    # A 24GB card must surface 24B+ excellent/high models, not the
    # 3060 shortlist.
    assert all(r["params_total_b"] >= 20 for r in rows)
    assert all(r["agent_ready"] for r in rows)
    assert _ids(rows) != _ids(recommend(HW_3060, ENTRIES))
    families = Counter(r["family"].split()[0].lower().rstrip("0123456789.-")
                       for r in rows)
    assert max(families.values()) <= 2


def test_amd_and_intel_discrete():
    for hw, backend in ((HW_AMD_16GB, "ROCm"), (HW_INTEL_16GB, "SYCL")):
        rows = recommend(hw, ENTRIES)
        assert len(rows) == 5
        assert backend in rows[0]["backend_note"]
        assert rows[0]["agent_ready"] is True
        assert rows[0]["memory"]["pool"] == "vram"
        # 16GB fits a 14B-class model the 3060 list cannot top with.
        assert max(r["params_total_b"] for r in rows) >= 12


def test_ranking_is_dynamic_not_hardcoded():
    # Removing the usual winners re-ranks from what remains; adding a
    # stronger catalogue entry promotes it.  No model id is baked in.
    without_top = [e for e in ENTRIES
                   if e["id"] not in ("qwen3-8b", "gemma-4-12b")]
    rows = recommend(HW_3060, without_top)
    assert rows and rows[0]["id"] not in ("qwen3-8b", "gemma-4-12b")
    clone = dict(next(e for e in ENTRIES if e["id"] == "qwen3-8b"))
    clone.update(id="zz-stronger-8b", display_name="ZZ Stronger 8B",
                 family="ZZ", coding_tier="excellent")
    rows = recommend(HW_3060, ENTRIES + [clone])
    assert rows[0]["id"] == "zz-stronger-8b"


def test_deprecated_and_too_big_never_recommended():
    dead = dict(next(e for e in ENTRIES if e["id"] == "qwen3-8b"))
    dead.update(id="dead-8b", deprecated=True, coding_tier="excellent")
    rows = recommend(HW_3060, ENTRIES + [dead])
    assert "dead-8b" not in _ids(rows)
    # Tiny disk: nothing fits on disk, shortlist is empty, not padded.
    assert recommend(_hw([_gpu("NVIDIA GeForce RTX 3060", "nvidia",
                                12, 360, 50)], disk_gib=0.5),
                     ENTRIES) == []


def test_simplified_profile_normalised():
    simple = {"ram_gb": 30, "disk_free_gb": 201, "cpu_cores": 6,
              "gpu": {"name": "RTX 3060", "vendor": "nvidia", "vram_gb": 12,
                      "bandwidth_gbs": 360, "flops_tflops": 50}}
    assert _ids(recommend(simple, ENTRIES)) == _ids(recommend(HW_3060, ENTRIES))
    cpu = normalize_hardware({"ram_gb": 12})
    assert cpu["gpus"] == [] and cpu["ram"]["total_bytes"] == 12 * GIB
    # Canonical profiles pass through untouched.
    assert normalize_hardware(HW_3060)["gpus"] == HW_3060["gpus"]


def test_context_guidance_capped_and_agent_floor():
    for hw in (HW_3060, HW_CPU_VPS, HW_M1_8GB, HW_24GB):
        for r in recommend(hw, ENTRIES):
            # Never the estimator's fit-only 128K claim, never 8K chat.
            assert 32768 <= r["context"] <= 65536
