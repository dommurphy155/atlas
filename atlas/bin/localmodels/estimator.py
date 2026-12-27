"""Estimator for Atlas local-model discovery (plan §4.3 / §5.3).

Pure functions over a catalogue entry (plan §4.2 schema, Builder B), one
quant, and a hardware profile (plan §5.1, hardware.py).  All catalogue
access is defensive ``.get`` with defaults: a missing architecture field
degrades the estimate with a warning, it never raises and never invents a
benchmark.  Every speed figure is ``kind: "estimated"`` with its inputs
attached, rounded to 2 significant figures, labelled ±30% typical.  No
tok/s is produced for ``too_big``.

Ratings (per model+quant+context+kv_quant, never the model in abstract):
  runs_well       fit <= 92% usable VRAM, or <= 75% of unified/shared pool
  limitations     92-100% of VRAM, unified above 75% but within the pool,
                  or RAM-offload with estimated decode >= 5 tok/s
  not_recommended offload/CPU decode < 5 tok/s, or quant below Q4 quality
  too_big         beyond VRAM + usable RAM, file > disk free, or context
                  beyond the model's native context is *not* too_big (it is
                  clamped with a warning -- the runtime would refuse it)

``agent_ready`` additionally requires configured context >= 32768 (an 8K
fit is chat-only: harness system prompt + tool definitions blow past it),
tool-calling level native/template-verified, and a runs_well/limitations
rating.
"""
from __future__ import annotations

import math
import re

GIB = 1024 ** 3
AGENT_MIN_CONTEXT = 32768
CONTEXT_PRESETS = (4096, 8192, 16384, 32768, 65536, 131072)
KV_BYTES_PER_VALUE = {"f32": 4.0, "f16": 2.0, "bf16": 2.0,
                      "q8_0": 1.0, "q5_0": 0.6875, "q5_1": 0.75,
                      "q4_0": 0.5, "q4_1": 0.625}
RAM_BANDWIDTH_GBS = 50.0          # assumed unless measured/known (§4.3)
EFFICIENCY_DISCRETE = 0.70
EFFICIENCY_UNIFIED = 0.65
EFFICIENCY_CPU = 0.55
PER_LAYER_OVERHEAD_S = 60e-6      # discrete-GPU kernel launch overhead
MFU_GPU = 0.40                    # prefill model FLOPS utilisation, labelled
MFU_CPU = 0.30
_RATING_ORDER = {"runs_well": 3, "limitations": 2,
                 "not_recommended": 1, "too_big": 0}
_TOOL_SCORE = {"native": 4, "template-verified": 3, "template_verified": 3,
               "template": 3, "weak": 1, "none": 0}
# Plain "template" (unverified) is deliberately excluded: agent-ready
# requires native or template-verified tool calling.
_AGENT_TOOL_LEVELS = {"native", "template-verified", "template_verified"}


# --------------------------------------------------------------------------
# defensive catalogue accessors
# --------------------------------------------------------------------------

def _num(value) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _entry_id(entry: dict):
    return entry.get("id") or entry.get("catalogue_id") or entry.get("name")


def _params(entry: dict) -> tuple[float | None, float | None]:
    params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
    total = _num(entry.get("params_total") or params.get("total")
                 or entry.get("params_b") and float(entry["params_b"]) * 1e9)
    active = _num(entry.get("params_active") or params.get("active"))
    if active is None:
        active = total
    return total, active


def _arch(entry: dict) -> dict:
    arch = entry.get("architecture")
    return arch if isinstance(arch, dict) else {}


def _native_context(entry: dict) -> int | None:
    ctx = entry.get("context")
    if isinstance(ctx, dict):
        val = _num(ctx.get("native") or ctx.get("max") or ctx.get("recommended"))
    else:
        val = _num(ctx or entry.get("context_length") or entry.get("native_context"))
    return int(val) if val else None


def _tool_level(entry: dict) -> str:
    tc = entry.get("tool_calling")
    if isinstance(tc, dict):
        level = tc.get("level") or "none"
    elif isinstance(tc, str):
        level = tc
    else:
        level = entry.get("tool_calling_level") or "none"
    return str(level).strip().lower()


def _coding_score(entry: dict) -> float:
    tier = entry.get("coding_tier")
    if isinstance(tier, (int, float)):
        return float(tier)
    return {"excellent": 5, "high": 4, "good": 3, "medium": 2, "mid": 2,
            "low": 1, "poor": 0, "none": 0}.get(str(tier).strip().lower(), 0)


def _quant_name(quant: dict) -> str | None:
    return quant.get("name") or quant.get("quant")


def _quant_bpw(quant: dict) -> float | None:
    return _num(quant.get("bpw_effective") or quant.get("bpw")
                or quant.get("bits_per_weight"))


def _quant_weight_bytes(quant: dict, entry: dict) -> int | None:
    files = quant.get("files") or []
    total = 0
    seen = False
    for f in files:
        if isinstance(f, dict):
            size = _num(f.get("size_bytes") or f.get("size"))
            if size:
                total += int(size)
                seen = True
    if seen:
        return total
    direct = _num(quant.get("size_bytes") or quant.get("size"))
    if direct:
        return int(direct)
    total_params, _ = _params(entry)
    bpw = _quant_bpw(quant)
    if total_params and bpw:
        return int(total_params * bpw / 8)
    return None


def _mmproj_bytes(entry: dict, quant: dict) -> int:
    for src in (quant, entry):
        mm = src.get("mmproj")
        if isinstance(mm, dict):
            size = _num(mm.get("size_bytes") or mm.get("size"))
            if size:
                return int(size)
        size = _num(src.get("mmproj_size_bytes"))
        if size:
            return int(size)
    return 0


# --------------------------------------------------------------------------
# hardware accessors (tolerate dict-or-number bandwidth/flops)
# --------------------------------------------------------------------------

def _value_of(field) -> float | None:
    if isinstance(field, dict):
        return _num(field.get("value"))
    return _num(field)


def _best_gpu(hardware: dict) -> dict | None:
    gpus = [g for g in (hardware or {}).get("gpus") or []
            if isinstance(g, dict) and g.get("usable_for_compute", True)]
    if not gpus:
        return None
    def score(g):
        mem = g.get("memory") or {}
        return (mem.get("usable_bytes") or mem.get("total_bytes") or 0,
                _value_of(g.get("bandwidth_gbs")) or 0)
    return max(gpus, key=score)


def _ram_total(hardware: dict) -> int | None:
    ram = (hardware or {}).get("ram") or {}
    val = _num(ram.get("total_bytes"))
    return int(val) if val else None


def _usable_ram(hardware: dict) -> int | None:
    """RAM available to a model after OS headroom (>=4 GiB or 25%)."""
    total = _ram_total(hardware)
    if not total:
        return None
    headroom = max(4 * GIB, int(total * 0.25))
    return max(0, total - headroom)


def _cpu_cores(hardware: dict) -> int:
    cpu = (hardware or {}).get("cpu") or {}
    return int(cpu.get("physical_cores") or cpu.get("logical_cores") or 4)


def _round2sf(x: float) -> float:
    if x <= 0:
        return 0.0
    digits = 1 - int(math.floor(math.log10(x)))
    return round(x, digits)


# --------------------------------------------------------------------------
# KV cache math
# --------------------------------------------------------------------------

def kv_cache_bytes(entry: dict, context: int, kv_quant: str = "q8_0"
                   ) -> tuple[int, list[str]]:
    """KV bytes for one sequence at ``context`` tokens.

    full:   2 (K+V) x kv_layers x kv_heads x head_dim x bytes/value x ctx
    swa:    same, but tokens capped at the sliding window
    hybrid: attention layers only (kv_layers); optional full_layers /
            swa_layers split is honoured when the catalogue provides it
    mla:    single compressed latent per token per layer (no separate K/V);
            uses kv_latent_dim when present, else head_dim with a warning
    """
    arch = _arch(entry)
    warnings: list[str] = []
    layers = _num(arch.get("layers") or arch.get("n_layers"))
    kv_heads = _num(arch.get("kv_heads") or arch.get("n_kv_heads")
                    or arch.get("heads"))
    head_dim = _num(arch.get("head_dim"))
    attn = str(arch.get("attn_type") or "full").strip().lower()
    bpv = KV_BYTES_PER_VALUE.get(str(kv_quant).lower(), 1.0)
    if str(kv_quant).lower() not in KV_BYTES_PER_VALUE:
        warnings.append(f"Unknown KV quant {kv_quant!r}; assumed q8_0 size.")
    if not layers or not kv_heads or not head_dim:
        warnings.append("Architecture incomplete in catalogue "
                        "(layers/kv_heads/head_dim); KV cache size unknown "
                        "and excluded from fit -- treat fit as optimistic.")
        return 0, warnings
    per_token_layer = 2 * kv_heads * head_dim * bpv
    swa_window = _num(arch.get("swa_window"))
    if attn == "mla":
        latent = _num(arch.get("kv_latent_dim") or arch.get("mla_latent_dim"))
        rope = _num(arch.get("rope_dim")) or 0
        if latent is None:
            latent = head_dim
            warnings.append("MLA model without kv_latent_dim in catalogue; "
                            "KV approximated from head_dim (low confidence).")
        kv_layers = _num(arch.get("kv_layers")) or layers
        return int(kv_layers * (latent + rope) * bpv * context), warnings
    if attn == "swa":
        if not swa_window:
            warnings.append("SWA model without swa_window; KV sized as full "
                            "attention (pessimistic).")
            eff_ctx = context
        else:
            eff_ctx = min(context, int(swa_window))
        kv_layers = _num(arch.get("kv_layers")) or layers
        return int(per_token_layer * kv_layers * eff_ctx), warnings
    if attn == "hybrid":
        full_layers = _num(arch.get("full_layers"))
        swa_layers = _num(arch.get("swa_layers"))
        if full_layers is not None or swa_layers is not None:
            total = per_token_layer * (
                (full_layers or 0) * context
                + (swa_layers or 0) * min(context, int(swa_window or context)))
            return int(total), warnings
        kv_layers = _num(arch.get("kv_layers"))
        if kv_layers is None:
            kv_layers = max(1, math.ceil(layers / 4))
            warnings.append("Hybrid model without kv_layers; assumed "
                            f"{int(kv_layers)} of {int(layers)} layers carry KV "
                            "(low confidence).")
        eff_ctx = min(context, int(swa_window)) if swa_window else context
        return int(per_token_layer * kv_layers * eff_ctx), warnings
    kv_layers = _num(arch.get("kv_layers")) or layers
    return int(per_token_layer * kv_layers * context), warnings


def _overhead_bytes(weights: int) -> int:
    return int(max(0.7 * GIB, weights * 0.09))


# --------------------------------------------------------------------------
# speed model
# --------------------------------------------------------------------------

def _cpu_flops_tflops(hardware: dict) -> float:
    # Rough FP16-equivalent CPU throughput for prefill labelling only.
    return max(0.1, _cpu_cores(hardware) * 0.06)


def _gpu_flops_tflops(gpu: dict | None) -> float | None:
    if not gpu:
        return None
    flops = _value_of(gpu.get("flops_tflops"))
    if flops:
        return flops
    bw = _value_of(gpu.get("bandwidth_gbs"))
    if bw:  # class heuristic when the chip table had no FLOPS figure
        return max(2.0, bw * 0.07)
    return None


def _speeds(entry, quant, hardware, gpu, pool, weights, kv_bytes, context,
            gpu_weight_frac):
    """(decode_dict|None, prefill_dict|None) for a fitting configuration."""
    total_params, active_params = _params(entry)
    bpw = _quant_bpw(quant)
    if weights is None:
        return None, None
    if active_params and bpw:
        active_bytes = active_params * bpw / 8
    elif total_params and active_params and total_params > 0:
        active_bytes = weights * (active_params / total_params)
    else:
        active_bytes = float(weights)
    layers = _num(_arch(entry).get("layers")) or 32
    # Expected used context for speed (fit uses configured context): a
    # half-full cache is the representative agent steady state.
    used_ctx = max(1024, context // 2)
    kv_per_token = kv_bytes / context if context else 0
    kv_read = kv_per_token * used_ctx

    kind = ((gpu or {}).get("memory") or {}).get("kind")
    gpu_bw = _value_of((gpu or {}).get("bandwidth_gbs"))
    if pool == "cpu" or not gpu or not gpu_bw:
        eff_bw = RAM_BANDWIDTH_GBS * EFFICIENCY_CPU
        decode_time = (active_bytes + kv_read) / (eff_bw * 1e9) \
            + layers * PER_LAYER_OVERHEAD_S * 4
        decode_inputs = {"bandwidth_gbs": RAM_BANDWIDTH_GBS,
                         "efficiency": EFFICIENCY_CPU, "pool": "cpu",
                         "active_weight_bytes": int(active_bytes),
                         "kv_bytes_read": int(kv_read),
                         "expected_context": used_ctx}
        gpu_frac = 0.0
    elif pool == "ram_offload":
        gpu_active = active_bytes * gpu_weight_frac
        ram_active = active_bytes - gpu_active
        decode_time = gpu_active / (gpu_bw * EFFICIENCY_DISCRETE * 1e9) \
            + ram_active / (RAM_BANDWIDTH_GBS * EFFICIENCY_CPU * 1e9) \
            + kv_read / (gpu_bw * EFFICIENCY_DISCRETE * 1e9) \
            + layers * PER_LAYER_OVERHEAD_S
        decode_inputs = {"bandwidth_gbs": gpu_bw,
                         "efficiency": EFFICIENCY_DISCRETE,
                         "ram_bandwidth_gbs": RAM_BANDWIDTH_GBS,
                         "gpu_weight_fraction": round(gpu_weight_frac, 3),
                         "pool": pool,
                         "active_weight_bytes": int(active_bytes),
                         "kv_bytes_read": int(kv_read),
                         "expected_context": used_ctx}
        gpu_frac = gpu_weight_frac
    else:
        eff = EFFICIENCY_UNIFIED if kind in ("unified", "shared") \
            else EFFICIENCY_DISCRETE
        decode_time = (active_bytes + kv_read) / (gpu_bw * eff * 1e9) \
            + layers * PER_LAYER_OVERHEAD_S
        decode_inputs = {"bandwidth_gbs": gpu_bw, "efficiency": eff,
                         "pool": pool,
                         "active_weight_bytes": int(active_bytes),
                         "kv_bytes_read": int(kv_read),
                         "expected_context": used_ctx}
        gpu_frac = 1.0
    decode = None
    if decode_time > 0:
        decode = {"value": _round2sf(1.0 / decode_time), "kind": "estimated",
                  "inputs": decode_inputs,
                  "note": "bandwidth model, ±30% typical until measured"}

    prefill = None
    if active_params:
        arch = _arch(entry)
        kv_heads = _num(arch.get("kv_heads") or arch.get("heads")) or 8
        head_dim = _num(arch.get("head_dim")) or 128
        # Attention FLOPs/token at average sequence length used_ctx/2,
        # kv_heads as a lower-bound proxy for query heads under GQA.
        attn_flops = 4 * layers * kv_heads * head_dim * (used_ctx / 2)
        flops_per_token = 2 * active_params + attn_flops
        gpu_flops = _gpu_flops_tflops(gpu) if gpu_frac > 0 else None
        cpu_flops = _cpu_flops_tflops(hardware)
        if gpu_flops and gpu_frac >= 1.0:
            eff_flops = gpu_flops * 1e12 * MFU_GPU
            mfu, peak = MFU_GPU, gpu_flops
        elif gpu_flops and gpu_frac > 0:
            # Harmonic split: part of the weights compute on CPU/RAM.
            eff_flops = 1.0 / (gpu_frac / (gpu_flops * 1e12 * MFU_GPU)
                               + (1 - gpu_frac) / (cpu_flops * 1e12 * MFU_CPU))
            mfu, peak = MFU_GPU, gpu_flops
        else:
            eff_flops = cpu_flops * 1e12 * MFU_CPU
            mfu, peak = MFU_CPU, cpu_flops
        if eff_flops > 0 and flops_per_token > 0:
            prefill = {"value": _round2sf(eff_flops / flops_per_token),
                       "kind": "estimated",
                       "inputs": {"peak_flops_tflops": peak, "mfu": mfu,
                                  "params_active": int(active_params),
                                  "pool": pool,
                                  "gpu_weight_fraction": round(gpu_frac, 3)},
                       "note": "compute model (peak FLOPS x MFU), "
                               "±30% typical until measured"}
    return decode, prefill


# --------------------------------------------------------------------------
# main estimate
# --------------------------------------------------------------------------

def estimate(entry: dict, quant: dict, hardware: dict,
             context: int = 32768, kv_quant: str = "q8_0") -> dict:
    entry = entry or {}
    quant = quant or {}
    hardware = hardware or {}
    context = int(context or 32768)
    warnings: list[str] = []

    native = _native_context(entry)
    eff_context = context
    if native and context > native:
        warnings.append(f"Context {context} exceeds native {native}; "
                        "sized at native context.")
        eff_context = native

    weights = _quant_weight_bytes(quant, entry)
    mmproj = _mmproj_bytes(entry, quant)
    kv_bytes, kv_warnings = kv_cache_bytes(entry, eff_context, kv_quant)
    warnings.extend(kv_warnings)
    overhead = _overhead_bytes(weights or 0)
    fit_total = (weights or 0) + mmproj + kv_bytes + overhead

    gpu = _best_gpu(hardware)
    mem = (gpu or {}).get("memory") or {}
    kind = mem.get("kind")
    gpu_total = _num(mem.get("total_bytes"))
    gpu_usable = _num(mem.get("usable_bytes")) or gpu_total
    ram_usable = _usable_ram(hardware)
    disk_free = _num(((hardware.get("disk") or {}).get("data_dir_free_bytes")))

    # Licence / tool-calling / quality warnings (independent of fit).
    licence = entry.get("licence") or entry.get("license") or {}
    if isinstance(licence, dict):
        if licence.get("gated"):
            warnings.append("Gated licence: download needs a Hugging Face "
                            "token and licence acceptance.")
        threshold = licence.get("commercial_threshold")
        if isinstance(threshold, dict) and threshold:
            warnings.append(threshold.get("warning_text")
                            or "Licence has a commercial-use threshold; "
                               "check terms before commercial use.")
    tool_level = _tool_level(entry)
    if tool_level in ("weak", "none"):
        warnings.append(f"Tool-calling level is {tool_level!r}: not suitable "
                        "as an agent model.")
    elif tool_level == "template":
        warnings.append("Tool-calling via chat template (not yet "
                        "probe-verified for this entry).")
    bpw = _quant_bpw(quant)
    below_q4 = bpw is not None and bpw < 4.0
    if below_q4:
        warnings.append(f"Quant {_quant_name(quant) or ''} is below Q4 quality "
                        f"({bpw:g} bpw): expect degraded reasoning/tool JSON.")
    if str(kv_quant).lower() in ("q4_0", "q4_1"):
        warnings.append("q4 KV cache: saves memory, can degrade long-context "
                        "recall.")
    if context < AGENT_MIN_CONTEXT:
        warnings.append(f"Context {context} < {AGENT_MIN_CONTEXT}: chat / "
                        "short tasks only, not agent-ready.")
    if weights is None:
        warnings.append("Quant file size unknown; fit cannot be verified.")
    ram_avail = _num(((hardware.get("ram") or {}).get("available_bytes")))
    if ram_avail is not None and fit_total > ram_avail:
        warnings.append(
            f"Only {ram_avail / GIB:.1f} GiB RAM available right now vs "
            f"~{fit_total / GIB:.1f} GiB needed: expect swapping until "
            "other load clears (fit is rated against total RAM).")

    # ---- pool + rating -------------------------------------------------
    pool = "cpu"
    rating = "too_big"
    gpu_weight_frac = 0.0
    headroom_bytes = None
    if weights is not None and disk_free is not None and weights > disk_free:
        rating = "too_big"
        pool = "vram" if gpu and kind == "dedicated" else \
            ("unified" if gpu else "cpu")
        warnings.append("Model file is larger than free disk space on the "
                        "data volume.")
    elif gpu and kind in ("unified", "shared") and gpu_total:
        pool = "unified"
        headroom_bytes = int(gpu_total - fit_total)
        if fit_total <= 0.75 * gpu_total:
            rating = "runs_well"
        elif fit_total <= max(gpu_usable or 0, 0.92 * gpu_total):
            rating = "limitations"
            warnings.append("Fits unified memory above the comfortable 75% "
                            "mark; expect memory pressure / swapping under "
                            "other load.")
        else:
            rating = "too_big"
        gpu_weight_frac = 1.0 if rating != "too_big" else 0.0
    elif gpu and kind == "dedicated" and gpu_usable:
        headroom_bytes = int(gpu_usable - fit_total)
        if fit_total <= 0.92 * gpu_usable:
            pool, rating, gpu_weight_frac = "vram", "runs_well", 1.0
        elif fit_total <= gpu_usable:
            pool, rating, gpu_weight_frac = "vram", "limitations", 1.0
            warnings.append("Fits VRAM with <8% headroom; display/other GPU "
                            "use may OOM it.")
        elif ram_usable is not None and fit_total <= gpu_usable + ram_usable:
            pool = "ram_offload"
            gpu_weight_bytes = max(0.0, gpu_usable - kv_bytes - overhead - mmproj)
            gpu_weight_frac = min(1.0, gpu_weight_bytes / weights) if weights else 0.0
            rating = "limitations"  # may drop below on decode speed
            warnings.append("Does not fit VRAM alone: partial RAM offload "
                            f"(~{gpu_weight_frac:.0%} of weights on GPU).")
        else:
            pool, rating = "vram", "too_big"
    else:
        pool = "cpu"
        if ram_usable is not None:
            headroom_bytes = int(ram_usable - fit_total)
            rating = "limitations" if fit_total <= ram_usable else "too_big"
        elif weights is not None:
            rating = "limitations"
            warnings.append("RAM size unknown; CPU fit unverified.")
        if rating != "too_big":
            warnings.append("CPU-only inference: decode and especially "
                            "prefill will be slow for agent prompts.")

    # ---- speeds (never for too_big) ------------------------------------
    decode = prefill = None
    if rating != "too_big" and weights is not None:
        decode, prefill = _speeds(entry, quant, hardware, gpu, pool, weights,
                                  kv_bytes, eff_context, gpu_weight_frac)
        if pool == "cpu" and decode and decode["value"] >= 15 \
                and ram_usable and fit_total <= 0.75 * (_ram_total(hardware) or fit_total):
            rating = "runs_well"
        if pool in ("ram_offload", "cpu") and decode and decode["value"] < 5:
            rating = "not_recommended"
            warnings.append(f"Estimated decode {decode['value']:g} tok/s "
                            "(<5): painful for interactive/agent use.")
        if below_q4 and rating in ("runs_well", "limitations"):
            rating = "not_recommended"
    if rating == "too_big":
        decode = prefill = None
        if not any("disk" in w for w in warnings):
            warnings.append("Too big for this host at this context/quant: "
                            "try a smaller quant, shorter context, or q8/q4 KV.")

    ttft = {}
    for prompt in (8192, 32768, 102400):
        ttft[str(prompt)] = (round(prompt / prefill["value"], 1)
                             if prefill and prefill["value"] else None)
    if prefill and ttft["32768"] and ttft["32768"] > 60:
        warnings.append(f"Prefill is slow: ~{ttft['32768']:g}s to first token "
                        "on a 32K agent prompt (estimated).")

    agent_ready = bool(context >= AGENT_MIN_CONTEXT
                       and tool_level in _AGENT_TOOL_LEVELS
                       and rating in ("runs_well", "limitations"))

    return {
        "catalogue_id": _entry_id(entry),
        "quant": _quant_name(quant),
        "context": context,
        "kv_quant": kv_quant,
        "rating": rating,
        "agent_ready": agent_ready,
        "fit": {"weights_bytes": weights, "kv_bytes": kv_bytes,
                "mmproj_bytes": mmproj, "overhead_bytes": overhead,
                "total_bytes": fit_total if weights is not None else None,
                "pool": pool, "headroom_bytes": headroom_bytes,
                "gpu_weight_fraction": round(gpu_weight_frac, 3)},
        "est_decode_tok_s": decode,
        "est_prefill_tok_s": prefill,
        "ttft_seconds": ttft,
        "recommended_context": _recommended_context(
            entry, quant, hardware, kv_quant, weights, mmproj),
        "warnings": warnings,
    }


def _recommended_context(entry, quant, hardware, kv_quant, weights, mmproj):
    """Largest preset (<= native) fitting comfortably; None if even 4K
    does not fit at all."""
    if weights is None:
        return None
    native = _native_context(entry)
    gpu = _best_gpu(hardware)
    mem = (gpu or {}).get("memory") or {}
    kind = mem.get("kind")
    gpu_total = _num(mem.get("total_bytes"))
    gpu_usable = _num(mem.get("usable_bytes")) or gpu_total
    if gpu and kind in ("unified", "shared") and gpu_total:
        comfortable, ceiling = 0.75 * gpu_total, max(gpu_usable or 0, 0.92 * gpu_total)
    elif gpu and gpu_usable:
        comfortable, ceiling = 0.92 * gpu_usable, gpu_usable
    else:
        ram_usable = _usable_ram(hardware)
        if ram_usable is None:
            return None
        comfortable = ceiling = ram_usable
    overhead = _overhead_bytes(weights)
    best_comfortable = None
    smallest_fitting = None
    for preset in CONTEXT_PRESETS:
        if native and preset > native:
            continue
        kv, _ = kv_cache_bytes(entry, preset, kv_quant)
        total = weights + mmproj + kv + overhead
        if total <= ceiling and smallest_fitting is None:
            smallest_fitting = preset
        if total <= comfortable:
            best_comfortable = preset
    return best_comfortable or smallest_fitting


# --------------------------------------------------------------------------
# catalogue ranking
# --------------------------------------------------------------------------

def _best_quant(entry: dict, hardware: dict, context: int, kv_quant: str):
    quants = [q for q in entry.get("quants") or [] if isinstance(q, dict)]
    if not quants:
        return None, estimate(entry, {}, hardware, context, kv_quant)
    scored = []
    for quant in quants:
        est = estimate(entry, quant, hardware, context, kv_quant)
        bpw = _quant_bpw(quant) or 0
        decode = (est["est_decode_tok_s"] or {}).get("value") or 0
        # Prefer the highest-quality quant that still runs well with usable
        # speed (Q5/Q6 over Q4 when headroom allows, plan §4.6); otherwise
        # rating first, then speed.
        quality_bonus = min(bpw, 6.5) if est["rating"] == "runs_well" \
            and decode >= 10 else 0
        scored.append(((_RATING_ORDER[est["rating"]], quality_bonus, decode),
                       quant, est))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1], scored[0][2]


def rate_catalogue(entries, hardware: dict, context: int = 32768,
                   kv_quant: str = "q8_0", show_all: bool = False) -> list[dict]:
    """Rate every entry (best quant each) and rank for agent use:
    fit class first (a too_big model must never top browse-all), then
    tool-calling/coding, decode tok/s, headroom.
    ``show_all=False`` hides not_recommended/too_big; True includes them
    (with their warnings) for browse-all."""
    rows = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        quant, est = _best_quant(entry, hardware, context, kv_quant)
        if not show_all and est["rating"] in ("not_recommended", "too_big"):
            continue
        decode = (est["est_decode_tok_s"] or {}).get("value") or 0
        headroom = est["fit"].get("headroom_bytes")
        rank_key = (_RATING_ORDER[est["rating"]],
                    _TOOL_SCORE.get(_tool_level(entry), 0),
                    _coding_score(entry),
                    decode,
                    headroom if headroom is not None else -10 ** 18)
        rows.append((rank_key, {"entry": entry, "quant": quant,
                                "estimate": est}))
    rows.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in rows]


# --------------------------------------------------------------------------
# llama-fit-params comparison (plan §4.3 validation helper)
# --------------------------------------------------------------------------

def parse_fit_params(text: str) -> dict:
    """Extract projected memory + fitted args from llama-fit-params output.

    Output format churns between llama.cpp builds, so extraction is regex
    based and every field is nullable: projected MiB/GB near
    memory/projected wording, ``-c/--ctx-size``, ``-ngl/--n-gpu-layers``.
    """
    text = text or ""
    projected = None
    patterns = [
        r"projected[^\n]*?([\d.]+)\s*(MiB|MB|GiB|GB)",
        r"(?:device|gpu|vram)[^\n]*?memory[^\n]*?([\d.]+)\s*(MiB|MB|GiB|GB)",
        r"memory[^\n]*?([\d.]+)\s*(MiB|MB|GiB|GB)",
    ]
    for pattern in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            value, unit = float(m.group(1)), m.group(2).lower()
            mult = {"mib": 1024 ** 2, "mb": 1000 ** 2,
                    "gib": 1024 ** 3, "gb": 1000 ** 3}[unit]
            projected = int(value * mult)
            break
    ctx_m = re.search(r"(?:-c|--ctx-size)[ =](\d+)", text)
    ngl_m = re.search(r"(?:-ngl|--n-gpu-layers)[ =](\d+)", text)
    return {"projected_bytes": projected,
            "ctx_size": int(ctx_m.group(1)) if ctx_m else None,
            "n_gpu_layers": int(ngl_m.group(1)) if ngl_m else None}


def compare_fit_params(estimate: dict, fit_params_text: str,
                       tolerance: float = 0.15) -> dict:
    """Compare an estimator fit against recorded llama-fit-params output.

    Disagreement beyond ``tolerance`` (default 15%) flags the estimate as
    low-confidence; unparseable output is reported as such, never as
    agreement."""
    parsed = parse_fit_params(fit_params_text)
    fit = (estimate or {}).get("fit") or {}
    est_total = fit.get("total_bytes")
    projected = parsed["projected_bytes"]
    notes = []
    if projected is None:
        return {"parsed": parsed, "estimate_fit_bytes": est_total,
                "projected_bytes": None, "delta_bytes": None,
                "delta_pct": None, "within_tolerance": None,
                "verdict": "unparseable",
                "notes": ["No projected-memory figure found in "
                          "llama-fit-params output; cannot validate."]}
    if est_total is None:
        return {"parsed": parsed, "estimate_fit_bytes": None,
                "projected_bytes": projected, "delta_bytes": None,
                "delta_pct": None, "within_tolerance": None,
                "verdict": "unparseable",
                "notes": ["Estimate has no fit total to compare."]}
    delta = est_total - projected
    delta_pct = delta / projected if projected else None
    within = delta_pct is not None and abs(delta_pct) <= tolerance
    if parsed["ctx_size"] and (estimate or {}).get("context") \
            and parsed["ctx_size"] != estimate["context"]:
        notes.append(f"fit-params ctx {parsed['ctx_size']} != estimate ctx "
                     f"{estimate['context']}; comparison is approximate.")
    if not within:
        notes.append("Estimator disagrees with llama-fit-params beyond "
                     f"{tolerance:.0%}; flag estimate low-confidence.")
    return {"parsed": parsed, "estimate_fit_bytes": est_total,
            "projected_bytes": projected, "delta_bytes": delta,
            "delta_pct": round(delta_pct, 4) if delta_pct is not None else None,
            "within_tolerance": within,
            "verdict": "agree" if within else "disagree",
            "notes": notes}
