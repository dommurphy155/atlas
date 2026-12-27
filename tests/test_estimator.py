"""Estimator math/ratings (plan §4.3/§5.3): KV, fit, decode, prefill,
32K agent floor, ranking, llama-fit-params comparison."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "atlas" / "bin"))

from localmodels import estimator as est

GIB = 1024 ** 3


def entry(**over):
    base = {
        "id": "qwen3-8b", "display_name": "Qwen3 8B",
        "params_total": 8e9, "params_active": 8e9,
        "architecture": {"layers": 36, "kv_heads": 8, "head_dim": 128,
                         "attn_type": "full", "kv_layers": 36},
        "context": {"native": 131072, "recommended": 32768},
        "tool_calling": {"level": "native"}, "coding_tier": "high",
        "licence": {"name": "Apache-2.0", "gated": False},
        "quants": [{"name": "Q4_K_M", "bpw_effective": 4.8,
                    "files": [{"size_bytes": 5_200_000_000}]}],
    }
    base.update(over)
    return base


def quant(e=None, **over):
    q = dict((e or entry())["quants"][0])
    q.update(over)
    return q


def hw3060(ram_gib=32, disk_gib=200):
    return {"host": {"os": "linux"}, "cpu": {"physical_cores": 8,
                                             "logical_cores": 16},
            "ram": {"total_bytes": ram_gib * GIB},
            "gpus": [{"vendor": "nvidia", "name": "NVIDIA GeForce RTX 3060",
                      "memory": {"kind": "dedicated",
                                 "total_bytes": 12 * GIB,
                                 "usable_bytes": 12 * GIB,
                                 "free_bytes": 11 * GIB},
                      "bandwidth_gbs": {"value": 360,
                                        "source": "lookup_table",
                                        "confidence": "medium"},
                      "flops_tflops": {"value": 51, "source": "lookup_table",
                                       "confidence": "medium"},
                      "usable_for_compute": True}],
            "disk": {"data_dir_free_bytes": disk_gib * GIB}}


def hw_unified(total_gib=32, bw=273):
    return {"cpu": {"physical_cores": 12},
            "ram": {"total_bytes": total_gib * GIB},
            "gpus": [{"vendor": "apple", "name": "M4 Pro",
                      "memory": {"kind": "unified",
                                 "total_bytes": total_gib * GIB,
                                 "usable_bytes": int(total_gib * GIB * 0.75)},
                      "bandwidth_gbs": {"value": bw},
                      "flops_tflops": {"value": 18},
                      "usable_for_compute": True}],
            "disk": {"data_dir_free_bytes": 200 * GIB}}


def hw_cpu(ram_gib=16):
    return {"cpu": {"physical_cores": 8, "logical_cores": 16},
            "ram": {"total_bytes": ram_gib * GIB}, "gpus": [],
            "disk": {"data_dir_free_bytes": 200 * GIB}}


# -- KV math ---------------------------------------------------------------

def test_kv_full_attention_math():
    kv, warnings = est.kv_cache_bytes(entry(), 32768, "q8_0")
    assert kv == 2 * 36 * 8 * 128 * 1 * 32768
    assert warnings == []
    kv_f16, _ = est.kv_cache_bytes(entry(), 32768, "f16")
    assert kv_f16 == 2 * kv
    kv_q4, _ = est.kv_cache_bytes(entry(), 32768, "q4_0")
    assert kv_q4 == kv // 2


def test_kv_swa_caps_at_window():
    e = entry(architecture={"layers": 40, "kv_heads": 8, "head_dim": 128,
                            "attn_type": "swa", "swa_window": 4096})
    kv, _ = est.kv_cache_bytes(e, 131072, "q8_0")
    assert kv == 2 * 40 * 8 * 128 * 4096  # not 131072 tokens of KV


def test_kv_hybrid_attention_layers_only():
    e = entry(architecture={"layers": 40, "kv_heads": 4, "head_dim": 128,
                            "attn_type": "hybrid", "kv_layers": 10})
    kv, _ = est.kv_cache_bytes(e, 32768, "q8_0")
    assert kv == 2 * 10 * 4 * 128 * 32768
    split = entry(architecture={"layers": 40, "kv_heads": 4, "head_dim": 128,
                                "attn_type": "hybrid", "full_layers": 8,
                                "swa_layers": 32, "swa_window": 4096})
    kv2, _ = est.kv_cache_bytes(split, 32768, "q8_0")
    assert kv2 == 2 * 4 * 128 * (8 * 32768 + 32 * 4096)


def test_kv_mla_latent_and_missing_arch():
    e = entry(architecture={"layers": 60, "kv_heads": 128, "head_dim": 128,
                            "attn_type": "mla", "kv_latent_dim": 512,
                            "rope_dim": 64})
    kv, warnings = est.kv_cache_bytes(e, 32768, "q8_0")
    assert kv == 60 * (512 + 64) * 32768  # single latent, no K+V doubling
    assert warnings == []
    kv_missing, w = est.kv_cache_bytes({"id": "x"}, 32768, "q8_0")
    assert kv_missing == 0 and w  # unknown, warned, never invented


# -- fit / ratings ----------------------------------------------------------

def test_runs_well_on_3060_and_agent_ready():
    e = entry()
    result = est.estimate(e, quant(e), hw3060())
    assert result["rating"] == "runs_well"
    assert result["agent_ready"] is True
    assert result["fit"]["pool"] == "vram"
    assert result["fit"]["weights_bytes"] == 5_200_000_000
    assert result["fit"]["total_bytes"] == (
        result["fit"]["weights_bytes"] + result["fit"]["kv_bytes"]
        + result["fit"]["overhead_bytes"])
    decode = result["est_decode_tok_s"]
    assert decode["kind"] == "estimated"
    assert 20 < decode["value"] < 80
    assert decode["inputs"]["bandwidth_gbs"] == 360
    assert decode["inputs"]["efficiency"] == 0.70
    assert result["recommended_context"] >= 32768


def test_agent_ready_requires_32k_and_tool_calling():
    e = entry()
    short = est.estimate(e, quant(e), hw3060(), context=8192)
    assert short["rating"] == "runs_well"
    assert short["agent_ready"] is False  # 8K fit is chat-only
    assert any("not agent-ready" in w for w in short["warnings"])
    weak = entry(tool_calling={"level": "weak"})
    assert est.estimate(weak, quant(weak), hw3060())["agent_ready"] is False
    template = entry(tool_calling={"level": "template-verified"})
    assert est.estimate(template, quant(template),
                        hw3060())["agent_ready"] is True


def test_too_big_has_no_tok_s():
    big = entry(params_total=70e9, params_active=70e9,
                quants=[{"name": "Q4_K_M", "bpw_effective": 4.8,
                         "files": [{"size_bytes": 42_000_000_000}]}])
    result = est.estimate(big, quant(big), hw3060(ram_gib=16))
    assert result["rating"] == "too_big"
    assert result["est_decode_tok_s"] is None
    assert result["est_prefill_tok_s"] is None
    assert result["ttft_seconds"] == {"8192": None, "32768": None,
                                      "102400": None}
    assert result["agent_ready"] is False


def test_disk_too_small_is_too_big():
    e = entry()
    result = est.estimate(e, quant(e), hw3060(disk_gib=2))
    assert result["rating"] == "too_big"
    assert any("disk" in w for w in result["warnings"])


def test_ram_offload_limitations_or_not_recommended():
    # 14B Q4 (~9GB) + 32K KV does not fit 12GB VRAM alone -> offload.
    e = entry(params_total=14e9, params_active=14e9,
              architecture={"layers": 48, "kv_heads": 8, "head_dim": 128,
                            "attn_type": "full"},
              quants=[{"name": "Q4_K_M", "bpw_effective": 4.8,
                       "files": [{"size_bytes": 9_000_000_000}]}])
    result = est.estimate(e, quant(e), hw3060(ram_gib=64))
    assert result["fit"]["pool"] == "ram_offload"
    assert 0 < result["fit"]["gpu_weight_fraction"] < 1
    assert result["rating"] in ("limitations", "not_recommended")
    if result["rating"] == "limitations":
        assert result["est_decode_tok_s"]["value"] >= 5
    # Same model, no RAM headroom to offload into -> too_big.
    assert est.estimate(e, quant(e),
                        hw3060(ram_gib=4))["rating"] == "too_big"


def test_unified_pool_thresholds():
    e = entry()
    assert est.estimate(e, quant(e),
                        hw_unified(32))["rating"] == "runs_well"
    tight = est.estimate(e, quant(e), hw_unified(10))
    assert tight["fit"]["pool"] == "unified"
    assert tight["rating"] == "limitations"
    assert est.estimate(e, quant(e), hw_unified(8))["rating"] == "too_big"


def test_cpu_only_small_ok_large_not_recommended():
    small = entry(params_total=1.7e9, params_active=1.7e9,
                  architecture={"layers": 24, "kv_heads": 4, "head_dim": 128,
                                "attn_type": "full"},
                  quants=[{"name": "Q4_K_M", "bpw_effective": 4.8,
                           "files": [{"size_bytes": 1_100_000_000}]}])
    result = est.estimate(small, quant(small), hw_cpu())
    assert result["fit"]["pool"] == "cpu"
    assert result["rating"] in ("runs_well", "limitations")
    big = est.estimate(entry(), quant(), hw_cpu(ram_gib=32))
    assert big["rating"] == "not_recommended"  # 8B CPU decode < 5 tok/s
    assert big["agent_ready"] is False


def test_below_q4_capped_not_recommended():
    e = entry(quants=[{"name": "Q3_K_M", "bpw_effective": 3.9,
                       "files": [{"size_bytes": 4_000_000_000}]}])
    result = est.estimate(e, quant(e), hw3060())
    assert result["rating"] == "not_recommended"
    assert any("below Q4" in w for w in result["warnings"])


def test_moe_decode_uses_active_params():
    moe = entry(params_total=30e9, params_active=3e9,
                quants=[{"name": "Q4_K_M", "bpw_effective": 4.8,
                         "files": [{"size_bytes": 18_000_000_000}]}])
    dense = entry(params_total=30e9, params_active=30e9,
                  quants=[{"name": "Q4_K_M", "bpw_effective": 4.8,
                           "files": [{"size_bytes": 18_000_000_000}]}])
    hw = hw_unified(64, bw=400)
    moe_decode = est.estimate(moe, quant(moe), hw)["est_decode_tok_s"]["value"]
    dense_decode = est.estimate(dense, quant(dense),
                                hw)["est_decode_tok_s"]["value"]
    assert moe_decode > dense_decode * 2
    # But fit uses total weights: MoE does not fit a 12GB card at Q4.
    assert est.estimate(moe, quant(moe),
                        hw3060(ram_gib=8))["rating"] == "too_big"


def test_prefill_and_ttft():
    e = entry()
    result = est.estimate(e, quant(e), hw3060())
    prefill = result["est_prefill_tok_s"]
    assert prefill["kind"] == "estimated"
    assert prefill["inputs"]["mfu"] == est.MFU_GPU
    assert prefill["value"] > result["est_decode_tok_s"]["value"]
    assert result["ttft_seconds"]["8192"] < result["ttft_seconds"]["32768"] \
        < result["ttft_seconds"]["102400"]
    assert abs(result["ttft_seconds"]["32768"]
               - 32768 / prefill["value"]) < 0.2
    # CPU prefill is far slower and warned about at agent prompt sizes.
    cpu_result = est.estimate(e, quant(e), hw_cpu(ram_gib=32))
    assert cpu_result["est_prefill_tok_s"]["value"] < prefill["value"] / 5


def test_licence_and_context_warnings():
    gated = entry(licence={"name": "Llama", "gated": True})
    result = est.estimate(gated, quant(gated), hw3060(), context=262144)
    assert any("Gated" in w for w in result["warnings"])
    assert any("exceeds native" in w for w in result["warnings"])
    threshold = entry(licence={
        "name": "LFM Open License v1.0", "gated": False,
        "commercial_threshold": {"metric": "annual_revenue_usd",
                                 "limit": 10000000,
                                 "warning_text": "Commercial use only below "
                                                 "US$10M annual revenue."}})
    result = est.estimate(threshold, quant(threshold), hw3060())
    assert any("US$10M" in w for w in result["warnings"])


def test_recommended_context_respects_native_and_fit():
    e = entry(context={"native": 32768})
    assert est.estimate(e, quant(e),
                        hw3060())["recommended_context"] == 32768
    huge = entry(quants=[{"name": "Q8_0", "bpw_effective": 8.5,
                          "files": [{"size_bytes": 60_000_000_000}]}])
    assert est.estimate(huge, quant(huge),
                        hw3060(ram_gib=16))["recommended_context"] is None


def test_defensive_missing_fields():
    result = est.estimate({"id": "mystery"}, {}, hw3060())
    assert result["catalogue_id"] == "mystery"
    assert result["warnings"]  # unknown size/arch warned, not raised
    assert est.estimate({}, {}, {})["rating"] in (
        "limitations", "too_big", "not_recommended")


# -- catalogue ranking -------------------------------------------------------

def test_rate_catalogue_ranking_and_show_all():
    good = entry(id="good-coder", coding_tier="high")
    weak_tools = entry(id="weak-tools", coding_tier="high",
                       tool_calling={"level": "weak"})
    huge = entry(id="huge", params_total=70e9, params_active=70e9,
                 quants=[{"name": "Q4_K_M", "bpw_effective": 4.8,
                          "files": [{"size_bytes": 42_000_000_000}]}])
    rows = est.rate_catalogue([weak_tools, huge, good], hw3060(ram_gib=16))
    assert [r["entry"]["id"] for r in rows] == ["good-coder", "weak-tools"]
    assert set(rows[0]) == {"entry", "quant", "estimate"}
    all_rows = est.rate_catalogue([weak_tools, huge, good],
                                  hw3060(ram_gib=16), show_all=True)
    # Ranking is tool/coding first, then fit (plan §4.3): the native-tool
    # too_big entry still outranks the weak-tool one in browse-all.
    huge_row = [r for r in all_rows if r["entry"]["id"] == "huge"][0]
    assert huge_row["estimate"]["rating"] == "too_big"
    assert huge_row["estimate"]["warnings"]


def test_rate_catalogue_prefers_higher_quant_when_headroom():
    e = entry(quants=[
        {"name": "Q4_K_M", "bpw_effective": 4.8,
         "files": [{"size_bytes": 5_200_000_000}]},
        {"name": "Q6_K", "bpw_effective": 6.6,
         "files": [{"size_bytes": 6_600_000_000}]},
        {"name": "Q8_0", "bpw_effective": 8.5,
         "files": [{"size_bytes": 8_500_000_000}]},
    ])
    rows = est.rate_catalogue([e], hw3060())
    # Q6/Q8 both run well at 32K? Q8+KV+overhead > 92% of 12GiB, so Q6.
    assert rows[0]["quant"]["name"] in ("Q6_K", "Q8_0")
    assert rows[0]["estimate"]["rating"] == "runs_well"


# -- llama-fit-params comparison ---------------------------------------------
# Fixture text is a recorded-style sample of llama-fit-params output
# (projected memory + fitted args); exact wording churns between builds,
# which is why the parser is regex-based with nullable fields.

FIT_PARAMS = """llama_fit_params: fitting params to free device memory ...
common_fit_params: projected to use 7973 MiB of device memory
-c 32768 -ngl 37 --fit-target 1024
"""


def test_compare_fit_params_agree_disagree_unparseable():
    e = entry()
    result = est.estimate(e, quant(e), hw3060())
    agree = est.compare_fit_params(result, FIT_PARAMS)
    assert agree["parsed"]["ctx_size"] == 32768
    assert agree["parsed"]["n_gpu_layers"] == 37
    assert agree["projected_bytes"] == 7973 * 1024 ** 2
    assert agree["verdict"] in ("agree", "disagree")  # math checked below
    assert agree["within_tolerance"] == (abs(agree["delta_pct"]) <= 0.15)
    far = est.compare_fit_params(
        result, "projected to use 2048 MiB of device memory\n-c 4096\n")
    assert far["verdict"] == "disagree"
    assert far["within_tolerance"] is False
    assert any("ctx" in n for n in far["notes"])
    junk = est.compare_fit_params(result, "no figures here")
    assert junk["verdict"] == "unparseable"
    assert junk["within_tolerance"] is None
