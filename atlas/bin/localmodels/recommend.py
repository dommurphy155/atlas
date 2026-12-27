"""Recommendation ranking for Atlas local-model discovery.

Sits on top of ``estimator.estimate`` (fit / speed / agent-ready maths)
and turns the whole catalogue into a short, diverse, explained shortlist
(~5) for one hardware profile.  Nothing is hardcoded per model: ranking
is computed from catalogue fields (coding tier, tool-calling level,
parameter counts, quant quality) plus the estimator's fit/speed output,
so a catalogue update re-ranks automatically.

Why not just ``estimator.rate_catalogue`` order?  That sorts by rating,
then tool level, then coding tier, then raw decode tok/s -- so within a
tier the *smallest fastest* model wins (on an RTX 3060 a 1.7B model
outranked larger, more capable ones) and one family can fill the list
(3x Gemma 4 in the 3060 top 5).  This module instead scores quality,
scale, tool-calling, fit, decode *and* prefill, then greedily picks
with a same-family penalty so the shortlist is diverse without letting
a weak-but-different model jump a strong one.

Agent-ready here is stricter than the estimator's flag: on top of
context >= 32K + native/template-verified tool calling + a fitting
rating, decode must be >= 5 tok/s and estimated 32K-prompt prefill
(TTFT) must be <= 180s.  A CPU-only box can decode a 1.7B model at
18 tok/s yet need ~20 minutes to prefill a 32K agent prompt; calling
that "agent-ready" would be a lie, so it is labelled chat/short-task.

Hardware input is the ``hardware.py`` profile shape.  A simplified
profile is also accepted and normalised::

    {"ram_gb": 30, "disk_free_gb": 201, "cpu_cores": 6,
     "gpu": {"name": "RTX 3060", "vendor": "nvidia", "vram_gb": 12,
             "bandwidth_gbs": 360, "flops_tflops": 50,
             "kind": "dedicated"}}        # kind: dedicated|unified|shared
    # omit "gpu" (or set None) for CPU-only

All speed figures stay ``kind: "estimated"`` dicts from the estimator,
with inputs attached; this module never invents a benchmark.
"""
from __future__ import annotations

import math
import re

from . import estimator as _est

GIB = 1024 ** 3
AGENT_MIN_CONTEXT = _est.AGENT_MIN_CONTEXT
MAX_SUGGESTED_CONTEXT = 65536
AGENT_MAX_TTFT_32K_S = 180.0
AGENT_MIN_DECODE_TOK_S = 5.0
FAMILY_PENALTY = 6.0

_RATING_ORDER = {"runs_well": 3, "limitations": 2,
                 "not_recommended": 1, "too_big": 0}
_CODING_POINTS = {"excellent": 20.0, "high": 17.0, "good": 12.0,
                  "medium": 8.0, "mid": 8.0, "low": 4.0}
_TOOL_POINTS = {"native": 15.0, "template-verified": 13.0,
                "template_verified": 13.0, "template": 7.0,
                "weak": 2.0, "none": 0.0}
_BACKEND_NOTE = {
    "nvidia": "CUDA backend (llama.cpp)",
    "amd": "ROCm/Vulkan backend (llama.cpp); verify driver support",
    "intel": "SYCL/Vulkan backend (llama.cpp); verify driver support",
    "apple": "Metal backend, unified memory pool",
}


# --------------------------------------------------------------------------
# hardware normalisation
# --------------------------------------------------------------------------

def _is_canonical(hardware: dict) -> bool:
    return isinstance(hardware.get("gpus"), list) or \
        isinstance(hardware.get("ram"), dict)


def normalize_hardware(hardware: dict | None) -> dict:
    """Canonical hardware.py profile; simplified profiles are converted,
    canonical ones pass through untouched."""
    hardware = dict(hardware or {})
    if _is_canonical(hardware):
        return hardware
    gpu = hardware.get("gpu")
    gpus = []
    if isinstance(gpu, dict) and gpu:
        kind = str(gpu.get("kind") or "dedicated").lower()
        total_gb = gpu.get("vram_gb") or gpu.get("memory_gb") \
            or hardware.get("ram_gb")
        total = int(float(total_gb) * GIB) if total_gb else None
        usable = int(total * 0.75) if (total and kind in ("unified", "shared")) \
            else total
        gpus.append({
            "vendor": str(gpu.get("vendor") or "").lower() or None,
            "name": gpu.get("name"),
            "memory": {"kind": kind, "total_bytes": total,
                       "usable_bytes": usable},
            "bandwidth_gbs": ({"value": gpu["bandwidth_gbs"]}
                              if gpu.get("bandwidth_gbs") else None),
            "flops_tflops": ({"value": gpu["flops_tflops"]}
                             if gpu.get("flops_tflops") else None),
            "usable_for_compute": True,
        })
    ram_gb = hardware.get("ram_gb")
    disk_gb = hardware.get("disk_free_gb")
    cores = hardware.get("cpu_cores") or 4
    return {
        "cpu": {"name": hardware.get("cpu_name"),
                "physical_cores": int(cores),
                "logical_cores": int(hardware.get("cpu_threads") or cores)},
        "ram": {"total_bytes": int(float(ram_gb) * GIB) if ram_gb else None},
        "gpus": gpus,
        "disk": {"data_dir_free_bytes":
                 int(float(disk_gb) * GIB) if disk_gb else None},
    }


def _best_gpu(hardware: dict) -> dict | None:
    gpus = [g for g in hardware.get("gpus") or []
            if isinstance(g, dict) and g.get("usable_for_compute", True)]
    if not gpus:
        return None
    return max(gpus, key=lambda g: ((g.get("memory") or {}).get("usable_bytes")
                                    or (g.get("memory") or {}).get("total_bytes")
                                    or 0))


def _family_root(entry: dict) -> str:
    """Diversity key: qwen3 / qwen2.5-coder / qwen3-coder are one family
    for shortlist purposes; likewise lfm3/lfm2.5, gemma-4 variants."""
    fam = str(entry.get("family") or entry.get("id") or "?").lower()
    fam = re.sub(r"[^a-z]+", " ", fam).strip()
    return fam.split()[0] if fam else "?"


def _tool_level(entry: dict) -> str:
    tc = entry.get("tool_calling")
    if isinstance(tc, dict):
        return str(tc.get("level") or "none").strip().lower()
    return str(tc or entry.get("tool_calling_level") or "none").strip().lower()


# --------------------------------------------------------------------------
# per-entry candidate: context + quant choice
# --------------------------------------------------------------------------

def _preferred_context(entry: dict) -> int:
    """Catalogue-recommended context, floored at the 32K agent minimum
    and capped at 64K (beyond that prefill/KV cost buys little for an
    agent harness; the estimator's recommended_context can claim 128K
    purely because it fits, which is not guidance)."""
    ctx = entry.get("context") if isinstance(entry.get("context"), dict) else {}
    recommended = ctx.get("recommended") or AGENT_MIN_CONTEXT
    native = ctx.get("native")
    preferred = min(max(int(recommended), AGENT_MIN_CONTEXT),
                    MAX_SUGGESTED_CONTEXT)
    if native:
        preferred = min(preferred, int(native))
    return preferred


def _best_quant_at(entry, hardware, context, kv_quant):
    """Best quant at one context: rating first, then agent-ready, then
    quant quality (bpw capped at 6 -- Q5/Q6 over Q4 when headroom
    allows, no prize for Q8 bloat), then decode speed."""
    quants = [q for q in entry.get("quants") or [] if isinstance(q, dict)]
    if not quants:
        return None, _est.estimate(entry, {}, hardware, context, kv_quant)
    scored = []
    for quant in quants:
        est = _est.estimate(entry, quant, hardware, context, kv_quant)
        bpw = quant.get("bpw_effective") or quant.get("bpw") or 0
        decode = (est["est_decode_tok_s"] or {}).get("value") or 0
        # Below 10 tok/s speed is scarce: no quality bonus, so the
        # smaller/faster quant wins the decode tiebreak (CPU/offload).
        quality = min(float(bpw), 6.0) if decode >= 10 else 0.0
        key = (_RATING_ORDER[est["rating"]], bool(est["agent_ready"]),
               quality, min(decode, 60.0))
        scored.append((key, quant, est))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1], scored[0][2]


def _candidate(entry, hardware, kv_quant):
    """(quant, estimate, context) -- preferred context unless it costs
    rating/agent-readiness versus the 32K floor, in which case 32K."""
    preferred = _preferred_context(entry)
    quant, est = _best_quant_at(entry, hardware, preferred, kv_quant)
    if preferred != AGENT_MIN_CONTEXT:
        q32, est32 = _best_quant_at(entry, hardware, AGENT_MIN_CONTEXT,
                                    kv_quant)
        if (_RATING_ORDER[est32["rating"]], bool(est32["agent_ready"])) > \
                (_RATING_ORDER[est["rating"]], bool(est["agent_ready"])):
            return q32, est32, AGENT_MIN_CONTEXT
    return quant, est, preferred


# --------------------------------------------------------------------------
# scoring
# --------------------------------------------------------------------------

def _score(entry, quant, est) -> tuple[float, dict, list[str]]:
    decode = (est["est_decode_tok_s"] or {}).get("value") or 0.0
    prefill = (est["est_prefill_tok_s"] or {}).get("value") or 0.0
    total_b = (entry.get("params_total") or 0) / 1e9
    bpw = float((quant or {}).get("bpw_effective")
                or (quant or {}).get("bpw") or 0)
    pool = est["fit"].get("pool")

    parts = {
        "fit": {"runs_well": 20.0, "limitations": 12.0}.get(est["rating"], 0.0),
        "tool_calling": _TOOL_POINTS.get(_tool_level(entry), 0.0),
        "coding_tier": _CODING_POINTS.get(
            str(entry.get("coding_tier") or "").lower(), 6.0),
        # Scale: bigger (total params, so MoE counts its experts) tends
        # to be more capable; log so 1.7B->8B matters more than 24B->31B.
        "scale": min(15.0, 3.0 * math.log2(total_b + 1)) if total_b else 0.0,
        # Decode: log scale, saturates ~40 tok/s (past that, quality
        # should win over more speed -- this is what stops tiny models
        # topping the list on speed alone).
        "decode_speed": min(15.0, 5.0 * math.log2(decode / 5.0))
                        if decode > 5 else 0.0,
        # Prefill: agent prompts are huge; CPU prefill is the killer.
        "prefill_speed": max(-6.0, min(10.0, 2.5 * math.log2(prefill / 50.0)))
                         if prefill else -6.0,
        "quant_quality": 3.0 if bpw >= 5.5 else 2.0 if bpw >= 4.7
                         else 1.0 if bpw >= 4.0 else 0.0,
        "context": 3.0 if est["context"] >= 65536
                   else 2.0 if est["context"] >= AGENT_MIN_CONTEXT else 0.0,
    }
    if pool == "ram_offload":
        parts["fit"] -= 6.0
    elif pool == "cpu":
        parts["fit"] -= 4.0
    score = round(sum(parts.values()), 1)
    parts = {k: round(v, 1) for k, v in parts.items()}

    reasons = []
    tier = str(entry.get("coding_tier") or "").lower()
    if tier in ("excellent", "high"):
        reasons.append(f"{tier} coding tier")
    if _tool_level(entry) in ("native", "template-verified",
                              "template_verified"):
        reasons.append("native/verified tool calling")
    if pool == "vram" and est["rating"] == "runs_well":
        reasons.append("fits fully in VRAM")
    elif pool == "unified" and est["rating"] == "runs_well":
        reasons.append("fits unified memory comfortably")
    elif pool == "ram_offload":
        frac = est["fit"].get("gpu_weight_fraction") or 0
        reasons.append(f"partial RAM offload (~{frac:.0%} of weights on GPU)")
    elif pool == "cpu":
        reasons.append("CPU-only")
    if decode >= 25:
        reasons.append(f"fast estimated decode (~{decode:g} tok/s, estimated)")
    if est["context"] >= 65536:
        reasons.append("64K context fits")
    return score, parts, reasons


def _agent_ready(est) -> tuple[bool, list[str]]:
    """Estimator flag + decode/prefill sanity for real agent prompts."""
    notes = []
    decode = (est["est_decode_tok_s"] or {}).get("value") or 0.0
    ttft32 = (est.get("ttft_seconds") or {}).get("32768")
    ready = bool(est["agent_ready"])
    if ready and decode < AGENT_MIN_DECODE_TOK_S:
        ready = False
        notes.append(f"Estimated decode {decode:g} tok/s is below the "
                     f"{AGENT_MIN_DECODE_TOK_S:g} tok/s agent floor.")
    if ttft32 is not None and ttft32 > AGENT_MAX_TTFT_32K_S:
        if ready:
            notes.append(
                f"Not agent-ready despite fitting: estimated 32K-prompt "
                f"prefill is ~{ttft32 / 60:.0f} min (chat/short tasks only).")
        ready = False
    # 60s<TTFT<=180s already carries the estimator's slow-prefill
    # warning; do not duplicate it.
    return ready, notes


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------

def recommend(hardware: dict | None, entries: list | None = None,
              limit: int = 5, kv_quant: str = "q8_0") -> list[dict]:
    """Ranked, diverse shortlist (~``limit``) for one hardware profile.

    Only models that actually fit (runs_well/limitations at >=32K
    context) are recommended; the list is shorter rather than padded
    with too_big/not_recommended entries.  Deprecated catalogue entries
    are excluded.  Each row carries quant, suggested context, labelled
    speed estimates, memory/offload detail, agent-ready flag, score
    breakdown, reasons and warnings.
    """
    hw = normalize_hardware(hardware)
    if entries is None:
        from .catalogue import load_catalogue
        entries = load_catalogue().get("entries") or []
    gpu = _best_gpu(hw)
    vendor = str((gpu or {}).get("vendor") or "").lower()
    backend = _BACKEND_NOTE.get(vendor, "CPU backend (llama.cpp)"
                                if not gpu else "llama.cpp backend")

    candidates = []
    for entry in entries or []:
        if not isinstance(entry, dict) or entry.get("deprecated"):
            continue
        quant, est, context = _candidate(entry, hw, kv_quant)
        if est["rating"] not in ("runs_well", "limitations"):
            continue
        score, parts, reasons = _score(entry, quant, est)
        agent_ready, agent_notes = _agent_ready(est)
        warnings = list(est["warnings"]) + agent_notes
        bw = (gpu or {}).get("bandwidth_gbs")
        bw_value = bw.get("value") if isinstance(bw, dict) else bw
        if gpu and not bw_value:
            warnings.append("GPU memory bandwidth unknown; speed estimate "
                            "fell back to a CPU/RAM model (low confidence).")
        fit = est["fit"]
        candidates.append({
            "id": entry.get("id"),
            "display_name": entry.get("display_name") or entry.get("id"),
            "family": entry.get("family"),
            "_family_root": _family_root(entry),
            "quant": (quant or {}).get("name") or est.get("quant"),
            "context": context,
            "kv_quant": kv_quant,
            "rating": est["rating"],
            "agent_ready": agent_ready,
            "score": score,
            "score_breakdown": parts,
            "reasons": reasons,
            "warnings": warnings,
            "tool_calling": _tool_level(entry),
            "coding_tier": entry.get("coding_tier"),
            "params_total_b": round((entry.get("params_total") or 0) / 1e9, 2),
            "params_active_b": round((entry.get("params_active") or 0) / 1e9, 2),
            "backend_note": backend,
            "memory": {
                "pool": fit.get("pool"),
                "fit_gib": round(fit["total_bytes"] / GIB, 2)
                           if fit.get("total_bytes") else None,
                "weights_gib": round(fit["weights_bytes"] / GIB, 2)
                               if fit.get("weights_bytes") else None,
                "kv_gib": round((fit.get("kv_bytes") or 0) / GIB, 2),
                "headroom_gib": round(fit["headroom_bytes"] / GIB, 2)
                                if fit.get("headroom_bytes") is not None else None,
                "gpu_weight_fraction": fit.get("gpu_weight_fraction"),
                "offloaded": fit.get("pool") == "ram_offload",
                "full_gpu": fit.get("pool") in ("vram", "unified")
                            and (fit.get("gpu_weight_fraction") or 0) >= 1.0,
            },
            "est_decode_tok_s": est["est_decode_tok_s"],
            "est_prefill_tok_s": est["est_prefill_tok_s"],
            "ttft_seconds": est["ttft_seconds"],
            "estimate": est,
        })

    # Greedy diverse pick: each already-picked same-family model costs
    # FAMILY_PENALTY, so a second Gemma must earn its place and a third
    # rarely does -- but a clearly stronger same-family model still can.
    candidates.sort(key=lambda c: c["score"], reverse=True)
    picked: list[dict] = []
    family_counts: dict[str, int] = {}
    remaining = list(candidates)
    while remaining and len(picked) < max(0, int(limit)):
        best = max(remaining, key=lambda c: c["score"]
                   - FAMILY_PENALTY * family_counts.get(c["_family_root"], 0))
        best["diversity_penalty_applied"] = FAMILY_PENALTY * \
            family_counts.get(best["_family_root"], 0)
        remaining.remove(best)
        family_counts[best["_family_root"]] = \
            family_counts.get(best["_family_root"], 0) + 1
        picked.append(best)
    for rank, row in enumerate(picked, start=1):
        row["rank"] = rank
        del row["_family_root"]
    return picked


__all__ = ["recommend", "normalize_hardware",
           "AGENT_MIN_CONTEXT", "MAX_SUGGESTED_CONTEXT"]
