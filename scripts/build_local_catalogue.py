#!/usr/bin/env python3
"""Build atlas/bin/localmodels/catalogue.json from a curated seed + HF API.

Plan refs: §4.2 (seed hand-curated; build script queries HF
``GET /api/models/{repo}?blobs=true`` for exact files/sizes/revision/sha256,
architecture from upstream config.json), Phase 0/1.

Usage:
    python3 scripts/build_local_catalogue.py            # fetch + emit + validate
    python3 scripts/build_local_catalogue.py --offline  # validate existing only
    python3 scripts/build_local_catalogue.py --only lfm3-1.7b,gemma-4-e2b

Honesty rules: sha256/size/revision are copied verbatim from the HF API or
left null with the entry labelled unverified — never invented. Architecture
comes from the upstream config.json when fetchable, else the seed fallback
labelled unverified. Tool-calling/coding verdicts are card_claim until an
Atlas probe suite verifies them (§4.6).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUT_DEFAULT = REPO_ROOT / "atlas" / "bin" / "localmodels" / "catalogue.json"
sys.path.insert(0, str(REPO_ROOT / "atlas"))
from bin.localmodels.catalogue import validate_catalogue  # noqa: E402

HF_API = "https://huggingface.co/api/models/{repo}?blobs=true"
HF_RAW = "https://huggingface.co/{repo}/resolve/main/{filename}"
APACHE = {"name": "Apache-2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0",
          "gated": False, "commercial_threshold": None}
MIT = {"name": "MIT", "url": "https://opensource.org/license/mit",
       "gated": False, "commercial_threshold": None}
LFM_WARNING = ("LFM Open License v1.0: commercial use only below US$10M annual "
               "revenue; at or above that a commercial licence from Liquid AI "
               "is required.")


def lfm_licence(upstream: str) -> dict:
    return {"name": "LFM Open License v1.0",
            "url": f"https://huggingface.co/{upstream}/blob/main/LICENSE",
            "gated": False,
            "commercial_threshold": {"metric": "annual_revenue_usd",
                                     "limit": 10_000_000,
                                     "warning_text": LFM_WARNING}}


def llama_licence(version: str, upstream: str) -> dict:
    return {"name": f"Llama {version} Community License",
            "url": f"https://huggingface.co/{upstream}/blob/main/LICENSE.txt",
            "gated": True, "commercial_threshold": None}


def arch(layers, kv_heads, head_dim, attn="full", swa=None, kv_layers=None,
         full_layers=None, swa_layers=None):
    kv = kv_layers if kv_layers is not None else layers
    if full_layers is None and swa_layers is None:
        full_layers, swa_layers = (0, kv) if attn == "swa" else (kv, 0)
    else:
        full_layers = full_layers or 0
        swa_layers = swa_layers or 0
    return {"layers": layers, "kv_heads": kv_heads, "head_dim": head_dim,
            "attn_type": attn, "swa_window": swa, "kv_layers": kv,
            "full_layers": full_layers, "swa_layers": swa_layers}


def tool(level, fmt, notes, verification="card_claim"):
    return {"level": level, "format": fmt, "notes": notes,
            "verification": verification}


# Seed: curated metadata only. params_total=None/active=None -> filled from
# upstream safetensors metadata (dense: active == total). architecture is a
# fallback used only when upstream config.json cannot be fetched, and is
# then labelled unverified. quants are preferred quant names in order.
SEED = [
    dict(id="lfm3-1.7b", display_name="LFM3 1.7B", family="LFM3",
         gguf="LiquidAI/LFM3-1.7B-GGUF", upstream="LiquidAI/LFM3-1.7B",
         params_total=None, params_active=None,
         architecture=arch(24, 4, 128, "hybrid", 256, 12), context_native=262144,
         licence=lfm_licence("LiquidAI/LFM3-1.7B"),
         min_runtime={"llama_cpp_build": 11960},
         tool_calling=tool("native", None,
                           "Tool/agent use claimed on model card; not yet probed by Atlas."),
         coding_tier="good", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="gemma-4-e2b", display_name="Gemma 4 E2B (QAT)", family="Gemma 4",
         gguf="google/gemma-4-E2B-it-qat-q4_0-gguf", upstream="google/gemma-4-E2B-it",
         params_total=None, params_active=2_300_000_000,
         architecture=arch(35, 1, 256, "hybrid", 512, 35), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "gemma4 function calling",
                           "Function calling claimed on model card; not yet probed."),
         coding_tier="good", quants=["Q4_0"],
         warnings=["Effective ~2.3B text params; total includes embeddings/vision/audio. "
                   "mmproj is a separate optional download for vision."]),
    dict(id="gemma-4-e4b", display_name="Gemma 4 E4B (QAT)", family="Gemma 4",
         gguf="google/gemma-4-E4B-it-qat-q4_0-gguf", upstream="google/gemma-4-E4B-it",
         params_total=None, params_active=4_500_000_000,
         architecture=arch(42, 2, 256, "hybrid", 1024, 42), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "gemma4 function calling",
                           "Function calling claimed on model card; not yet probed."),
         coding_tier="good", quants=["Q4_0"],
         warnings=["Effective ~4.5B text params; total includes embeddings/vision/audio. "
                   "mmproj is a separate optional download for vision."]),
    dict(id="gemma-4-12b", display_name="Gemma 4 12B (QAT)", family="Gemma 4",
         gguf="google/gemma-4-12B-it-qat-q4_0-gguf", upstream="google/gemma-4-12B-it",
         params_total=None, params_active=None,
         architecture=arch(48, 8, 256, "hybrid", 1024, 48), context_native=262144,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "gemma4 function calling",
                           "Function calling claimed on model card; not yet probed."),
         coding_tier="high", quants=["Q4_0"],
         warnings=["mmproj is a separate optional download for vision."]),
    dict(id="gemma-4-26b-a4b", display_name="Gemma 4 26B-A4B (QAT)", family="Gemma 4",
         gguf="google/gemma-4-26B-A4B-it-qat-q4_0-gguf",
         upstream="google/gemma-4-26B-A4B-it",
         params_total=None, params_active=3_800_000_000,
         architecture=arch(30, 8, 256, "hybrid", 1024, 30), context_native=262144,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "gemma4 function calling",
                           "Function calling claimed on model card; not yet probed."),
         coding_tier="high", quants=["Q4_0"],
         warnings=["MoE: ~25B total / ~3.8B active. mmproj separate optional download."]),
    dict(id="gemma-4-31b", display_name="Gemma 4 31B (QAT)", family="Gemma 4",
         gguf="google/gemma-4-31B-it-qat-q4_0-gguf", upstream="google/gemma-4-31B-it",
         params_total=None, params_active=None,
         architecture=arch(60, 16, 256, "hybrid", 1024, 60), context_native=262144,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "gemma4 function calling",
                           "Function calling claimed on model card; not yet probed."),
         coding_tier="excellent", quants=["Q4_0"],
         warnings=["mmproj is a separate optional download for vision."]),
    dict(id="qwen3.8-27b", display_name="Qwen3.8 27B", family="Qwen3.8",
         gguf="unsloth/Qwen3.8-27B-GGUF", upstream="Qwen/Qwen3.8-27B",
         params_total=None, params_active=None,
         architecture=arch(64, 4, 256, "hybrid", None, 16), context_native=262144,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "qwen tool calling",
                           "Agentic/tool claims are card_claim until Atlas probes them."),
         coding_tier="excellent", quants=["UD-Q4_K_M", "UD-Q5_K_M"], warnings=[]),
    dict(id="qwen4-35b-a3b", display_name="Qwen4 35B-A3B", family="Qwen4",
         gguf="unsloth/Qwen4-35B-A3B-GGUF", upstream="Qwen/Qwen4-35B-A3B",
         params_total=None, params_active=3_000_000_000,
         architecture=arch(40, 2, 256, "hybrid", None, 10), context_native=1048576,
         licence=dict(APACHE), min_runtime={"llama_cpp_build": 12969},
         tool_calling=tool("native", "qwen tool calling",
                           "Agentic benchmark claims are card_claim until Atlas probes them."),
         coding_tier="excellent", quants=["UD-Q4_K_M", "UD-Q5_K_M"],
         warnings=["Does NOT fit 24GB at Q4 (file ~35GB incl. n-gram table): needs "
                   "32GB+ VRAM/unified memory or a 2-3bit quant. Do not recommend "
                   "for 24GB cards despite headline speed."]),
    dict(id="qwen2.5-coder-1.5b", display_name="Qwen2.5-Coder 1.5B Instruct",
         family="Qwen2.5-Coder",
         gguf="Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF",
         upstream="Qwen/Qwen2.5-Coder-1.5B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(28, 2, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("weak", "hermes-style template",
                           "Autocomplete/FIM class model, not an agent model."),
         coding_tier="low", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["FIM/autocomplete tier; not agent-ready."]),
    dict(id="qwen2.5-coder-7b", display_name="Qwen2.5-Coder 7B Instruct",
         family="Qwen2.5-Coder",
         gguf="Qwen/Qwen2.5-Coder-7B-Instruct-GGUF",
         upstream="Qwen/Qwen2.5-Coder-7B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(28, 4, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("template", "hermes-style template",
                           "Tool use via chat template; reliability unverified by Atlas."),
         coding_tier="high", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="qwen2.5-coder-14b", display_name="Qwen2.5-Coder 14B Instruct",
         family="Qwen2.5-Coder",
         gguf="Qwen/Qwen2.5-Coder-14B-Instruct-GGUF",
         upstream="Qwen/Qwen2.5-Coder-14B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(48, 8, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("template", "hermes-style template",
                           "Tool use via chat template; reliability unverified by Atlas."),
         coding_tier="high", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="qwen3-8b", display_name="Qwen3 8B", family="Qwen3",
         gguf="Qwen/Qwen3-8B-GGUF", upstream="Qwen/Qwen3-8B",
         params_total=None, params_active=None,
         architecture=arch(36, 8, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "qwen tool calling",
                           "Native tool calling claimed; not yet probed by Atlas."),
         coding_tier="high", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="qwen3-14b", display_name="Qwen3 14B", family="Qwen3",
         gguf="Qwen/Qwen3-14B-GGUF", upstream="Qwen/Qwen3-14B",
         params_total=None, params_active=None,
         architecture=arch(40, 8, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "qwen tool calling",
                           "Native tool calling claimed; not yet probed by Atlas."),
         coding_tier="high", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="qwen3-coder-30b-a3b", display_name="Qwen3-Coder 30B-A3B Instruct",
         family="Qwen3-Coder",
         gguf="unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF",
         upstream="Qwen/Qwen3-Coder-30B-A3B-Instruct",
         params_total=None, params_active=3_300_000_000,
         architecture=arch(48, 4, 128), context_native=262144,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "qwen tool calling",
                           "Agentic coding model; tool claims card_claim until probed."),
         coding_tier="excellent", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["MoE: ~30B total / ~3.3B active."]),
    dict(id="phi-4-mini", display_name="Phi-4-mini Instruct", family="Phi-4",
         gguf="unsloth/Phi-4-mini-instruct-GGUF",
         upstream="microsoft/Phi-4-mini-instruct",
         params_total=None, params_active=None,
         architecture=arch(32, 8, 128), context_native=131072,
         licence=dict(MIT), min_runtime=None,
         tool_calling=tool("native", "phi function calling",
                           "Native function calling claimed; not yet probed by Atlas."),
         coding_tier="good", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="devstral-small-24b", display_name="Devstral Small 24B (2505)",
         family="Devstral",
         gguf="mistralai/Devstral-Small-2505_gguf",
         upstream="mistralai/Devstral-Small-2505",
         params_total=None, params_active=None,
         architecture=arch(40, 8, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "mistral tool calling",
                           "Agentic coding model; tool claims card_claim until probed."),
         coding_tier="excellent", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="mistral-small-24b", display_name="Mistral Small 3.2 24B Instruct",
         family="Mistral Small",
         gguf="unsloth/Mistral-Small-3.2-24B-Instruct-2506-GGUF",
         upstream="mistralai/Mistral-Small-3.2-24B-Instruct-2506",
         params_total=None, params_active=None,
         architecture=arch(40, 8, 128), context_native=131072,
         licence=dict(APACHE), min_runtime=None,
         tool_calling=tool("native", "mistral tool calling",
                           "Native tool calling claimed; not yet probed by Atlas."),
         coding_tier="high", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["Vision-capable upstream; text GGUF only here, mmproj not included."]),
    dict(id="llama-3.2-1b", display_name="Llama 3.2 1B Instruct", family="Llama 3.2",
         gguf="bartowski/Llama-3.2-1B-Instruct-GGUF",
         upstream="meta-llama/Llama-3.2-1B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(16, 8, 64), context_native=131072,
         licence=llama_licence("3.2", "meta-llama/Llama-3.2-1B-Instruct"),
         min_runtime=None,
         tool_calling=tool("weak", "llama pythonic/json",
                           "1B class: tool calling unreliable."),
         coding_tier="low", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["Gated upstream licence: HF token + licence acceptance required "
                   "for the original weights; GGUF repo is ungated."]),
    dict(id="llama-3.2-3b", display_name="Llama 3.2 3B Instruct", family="Llama 3.2",
         gguf="bartowski/Llama-3.2-3B-Instruct-GGUF",
         upstream="meta-llama/Llama-3.2-3B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(28, 8, 128), context_native=131072,
         licence=llama_licence("3.2", "meta-llama/Llama-3.2-3B-Instruct"),
         min_runtime=None,
         tool_calling=tool("template", "llama pythonic/json",
                           "Tool use via chat template; reliability unverified."),
         coding_tier="low", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["Gated upstream licence: HF token + licence acceptance required "
                   "for the original weights; GGUF repo is ungated."]),
    dict(id="llama-3.1-8b", display_name="Llama 3.1 8B Instruct", family="Llama 3.1",
         gguf="bartowski/Meta-Llama-3.1-8B-Instruct-GGUF",
         upstream="meta-llama/Llama-3.1-8B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(32, 8, 128), context_native=131072,
         licence=llama_licence("3.1", "meta-llama/Llama-3.1-8B-Instruct"),
         min_runtime=None,
         tool_calling=tool("template", "llama pythonic/json",
                           "Tool use via chat template; reliability unverified."),
         coding_tier="good", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["Gated upstream licence: HF token + licence acceptance required "
                   "for the original weights; GGUF repo is ungated."]),
    dict(id="deepseek-r1-distill-qwen-7b",
         display_name="DeepSeek-R1-Distill-Qwen 7B", family="DeepSeek R1 Distill",
         gguf="bartowski/DeepSeek-R1-Distill-Qwen-7B-GGUF",
         upstream="deepseek-ai/DeepSeek-R1-Distill-Qwen-7B",
         params_total=None, params_active=None,
         architecture=arch(28, 4, 128), context_native=131072,
         licence=dict(MIT), min_runtime=None,
         tool_calling=tool("weak", None,
                           "Reasoning distill; tool calling weak/unreliable."),
         coding_tier="good", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["Reasoning model; not recommended as a tool-calling agent."]),
    dict(id="deepseek-r1-distill-llama-8b",
         display_name="DeepSeek-R1-Distill-Llama 8B", family="DeepSeek R1 Distill",
         gguf="bartowski/DeepSeek-R1-Distill-Llama-8B-GGUF",
         upstream="deepseek-ai/DeepSeek-R1-Distill-Llama-8B",
         params_total=None, params_active=None,
         architecture=arch(32, 8, 128), context_native=131072,
         licence=dict(MIT), min_runtime=None,
         tool_calling=tool("weak", None,
                           "Reasoning distill; tool calling weak/unreliable."),
         coding_tier="good", quants=["Q4_K_M", "Q5_K_M"],
         warnings=["Reasoning model; not recommended as a tool-calling agent."]),
    dict(id="lfm2.5-1.2b", display_name="LFM2.5 1.2B Instruct", family="LFM2.5",
         gguf="LiquidAI/LFM2.5-1.2B-Instruct-GGUF",
         upstream="LiquidAI/LFM2.5-1.2B-Instruct",
         params_total=None, params_active=None,
         architecture=arch(16, 8, 64, "hybrid", None, 6), context_native=32768,
         licence=lfm_licence("LiquidAI/LFM2.5-1.2B-Instruct"),
         min_runtime=None,
         tool_calling=tool("template", None,
                           "Tool use claimed on card; not yet probed by Atlas."),
         coding_tier="low", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
    dict(id="lfm2.5-2.6b", display_name="LFM2.5 2.6B", family="LFM2.5",
         gguf="LiquidAI/LFM2.5-2.6B-GGUF", upstream="LiquidAI/LFM2.5-2.6B",
         params_total=None, params_active=None,
         architecture=arch(30, 8, 64, "hybrid", None, 10), context_native=32768,
         licence=lfm_licence("LiquidAI/LFM2.5-2.6B"),
         min_runtime=None,
         tool_calling=tool("template", None,
                           "Tool use claimed on card; not yet probed by Atlas."),
         coding_tier="good", quants=["Q4_K_M", "Q5_K_M"], warnings=[]),
]

_EXCLUDE = ("mmproj", "imatrix", "dflash", "draft", "assistant")


def fetch_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "atlas-catalogue-build"})
    token = os.environ.get("HF_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _text_config(config: dict) -> dict:
    for key in ("text_config", "language_config", "llm_config"):
        sub = config.get(key)
        if isinstance(sub, dict) and sub.get("num_hidden_layers"):
            return sub
    return config


def architecture_from_config(config: dict):
    """(architecture, context_native) from upstream config.json, or (None, None)."""
    cfg = _text_config(config)
    layers = cfg.get("num_hidden_layers") or cfg.get("n_layer")
    kv_heads = cfg.get("num_key_value_heads") or cfg.get("num_global_key_value_heads")
    head_dim = cfg.get("head_dim")
    if not head_dim and cfg.get("hidden_size") and cfg.get("num_attention_heads"):
        head_dim = cfg["hidden_size"] // cfg["num_attention_heads"]
    if not (layers and kv_heads and head_dim):
        return None, None
    layer_types = cfg.get("layer_types") or []
    kv_types = [t for t in layer_types
                if t in ("full_attention", "sliding_attention")]
    kv_layers = len(kv_types) if kv_types else layers
    swa = cfg.get("sliding_window")
    if isinstance(swa, list):
        swa = next((s for s in swa if isinstance(s, int)), None)
    types = set(layer_types)
    if cfg.get("kv_lora_rank"):
        attn = "mla"
    elif types & {"conv", "linear_attention", "mamba"} or \
            ({"full_attention", "sliding_attention"} <= types):
        attn = "hybrid"
    elif types == {"sliding_attention"} or (swa and cfg.get("use_sliding_window")):
        attn = "swa"
    else:
        attn = "full"
        if not kv_types:
            swa = None
    context = cfg.get("max_position_embeddings") or cfg.get("max_sequence_length")
    return arch(int(layers), int(kv_heads), int(head_dim), attn,
                int(swa) if swa else None, int(kv_layers),
                full_layers=layer_types.count("full_attention") or None,
                swa_layers=layer_types.count("sliding_attention") or None), \
        int(context) if context else None


def _file_entry(repo: str, revision, sibling: dict) -> dict:
    lfs = sibling.get("lfs") or {}
    return {"repo": repo, "revision": revision,
            "filename": sibling["rfilename"],
            "size_bytes": sibling.get("size") or lfs.get("size"),
            "sha256": lfs.get("sha256") or lfs.get("oid")}


def build_entry(seed: dict, today: str) -> tuple:
    """Return (entry, problems[]) for one seed row, verifying via HF API."""
    problems = []
    gguf_meta = upstream_meta = config = None
    for label, url in (("gguf", HF_API.format(repo=seed["gguf"])),
                       ("upstream", HF_API.format(repo=seed["upstream"]))):
        try:
            meta = fetch_json(url)
            if label == "gguf":
                gguf_meta = meta
            else:
                upstream_meta = meta
        except Exception as exc:  # network/404/gated: label, don't invent
            problems.append(f"{seed['id']}: {label} repo fetch failed: {exc}")
    try:
        config = fetch_json(HF_RAW.format(repo=seed["upstream"],
                                          filename="config.json"))
    except Exception as exc:
        problems.append(f"{seed['id']}: config.json fetch failed: {exc}")

    # Files / quants from the GGUF repo listing.
    quants, mmproj = [], None
    revision = (gguf_meta or {}).get("sha")
    siblings = [s for s in (gguf_meta or {}).get("siblings", [])
                if s.get("rfilename", "").lower().endswith(".gguf")]
    for s in siblings:
        if "mmproj" in s["rfilename"].lower():
            mmproj = _file_entry(seed["gguf"], revision, s)
    for qname in seed["quants"]:
        matched = [s for s in siblings
                   if qname.upper() in s["rfilename"].upper()
                   and not any(x in s["rfilename"].lower() for x in _EXCLUDE)
                   and "/mtp" not in s["rfilename"].lower()
                   and not s["rfilename"].lower().startswith("mtp/")]
        # Prefer exact-quant files over UD- variants when plain name asked.
        if not qname.upper().startswith("UD-"):
            plain = [s for s in matched if "UD-" not in s["rfilename"].upper()]
            if plain:
                matched = plain
        # Some repos ship both a single file and split shards of the same
        # quant (Qwen2.5-Coder); keep the single file, never both.
        single = [s for s in matched if "-of-" not in s["rfilename"]]
        if single:
            matched = single
        if not matched:
            problems.append(f"{seed['id']}: quant {qname} not found in {seed['gguf']}")
            continue
        files = [_file_entry(seed["gguf"], revision, s)
                 for s in sorted(matched, key=lambda s: s["rfilename"])]
        quants.append({"name": qname, "bpw_effective": None, "files": files})
    if quants and mmproj:
        quants[0]["mmproj"] = mmproj
    files_verified = bool(quants) and all(
        f["size_bytes"] and f["sha256"] and f["revision"]
        for q in quants for f in q["files"])

    # Params from upstream safetensors metadata when available.
    params_total = seed["params_total"]
    params_label = "unverified"
    total = ((upstream_meta or {}).get("safetensors") or {}).get("total")
    if isinstance(total, int) and total > 0:
        params_total, params_label = total, "verified"
    params_active = seed["params_active"]
    active_label = "card_claim" if params_active else params_label
    if params_active is None:
        params_active = params_total
    if params_total is None:  # last resort: nominal size from the id, labelled
        params_total = params_active = 1_000_000_000
        problems.append(f"{seed['id']}: params unknown, placeholder used")
    for q in quants:
        size = sum(f["size_bytes"] or 0 for f in q["files"])
        if size and params_total:
            q["bpw_effective"] = round(size * 8 / params_total, 3)

    # Architecture/context from config.json, else seed fallback (unverified).
    architecture, context_native = (None, None)
    if config:
        architecture, context_native = architecture_from_config(config)
    arch_label = "verified" if architecture else "unverified"
    if not architecture:
        architecture = seed["architecture"]
        problems.append(f"{seed['id']}: architecture from seed fallback (unverified)")
    ctx_label = "verified" if context_native else "unverified"
    if not context_native:
        context_native = seed["context_native"]
    recommended = min(context_native, 32768)
    if context_native >= 262144 and (params_active or 0) >= 3_000_000_000:
        recommended = 65536

    # Licence label: verified only when HF card metadata agrees.
    lic_label = "card_claim"
    card_lic = ((upstream_meta or {}).get("cardData") or {}).get("license") or \
        ((gguf_meta or {}).get("cardData") or {}).get("license")
    expected = {"Apache-2.0": "apache-2.0", "MIT": "mit"}.get(seed["licence"]["name"])
    if expected and card_lic == expected:
        lic_label = "verified"

    warnings = list(seed.get("warnings") or [])
    threshold = seed["licence"].get("commercial_threshold")
    if threshold and threshold["warning_text"] not in warnings:
        warnings.insert(0, threshold["warning_text"])
    if seed["licence"].get("gated") and not any("gated" in w.lower() for w in warnings):
        warnings.append("Gated licence: HF token + licence acceptance required.")

    entry = {
        "id": seed["id"], "display_name": seed["display_name"],
        "family": seed["family"],
        "params_total": params_total, "params_active": params_active,
        "architecture": architecture,
        "context": {"native": context_native, "recommended": recommended},
        "licence": seed["licence"], "min_runtime": seed["min_runtime"],
        "tool_calling": seed["tool_calling"], "coding_tier": seed["coding_tier"],
        "quants": quants,
        "sources": [f"https://huggingface.co/{seed['upstream']}",
                    f"https://huggingface.co/{seed['gguf']}"],
        "verified_at": today if files_verified else None,
        "verification": {
            "files": "verified" if files_verified else "unverified",
            "architecture": arch_label, "context": ctx_label,
            "params_total": params_label, "params_active": active_label,
            "licence": lic_label,
            "tool_calling": seed["tool_calling"]["verification"],
            "coding_tier": "card_claim",
        },
        "warnings": warnings,
        "deprecated": False, "successor": None,
    }
    return entry, problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--offline", action="store_true",
                    help="validate the existing catalogue.json, no network")
    ap.add_argument("--output", type=Path, default=OUT_DEFAULT)
    ap.add_argument("--only", help="comma-separated entry ids to build")
    args = ap.parse_args(argv)

    if args.offline:
        cat = json.loads(args.output.read_text(encoding="utf-8"))
        errors = validate_catalogue(cat)
        print(f"offline: {len(cat.get('entries') or [])} entries, "
              f"{len(errors)} validation error(s)")
        for e in errors:
            print("  ERROR", e)
        return 1 if errors else 0

    seeds = SEED
    if args.only:
        wanted = set(args.only.split(","))
        seeds = [s for s in SEED if s["id"] in wanted]
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    entries, problems = [], []
    for seed in seeds:
        entry, probs = build_entry(seed, today)
        entries.append(entry)
        problems.extend(probs)
        print(f"{entry['id']}: files={entry['verification']['files']} "
              f"arch={entry['verification']['architecture']} "
              f"quants={[q['name'] for q in entry['quants']]}")
    cat = {"schema_version": 1,
           "catalogue_version": now.strftime("%Y.%m.%d") + ".1",
           "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "entries": entries, "models": entries}
    errors = validate_catalogue(cat)
    for p in problems:
        print("  NOTE", p)
    for e in errors:
        print("  ERROR", e)
    if errors:
        print(f"refusing to write invalid catalogue ({len(errors)} errors)")
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(cat, indent=2) + "\n", encoding="utf-8")
    verified = sum(1 for e in entries if e["verification"]["files"] == "verified")
    print(f"wrote {args.output}: {len(entries)} entries "
          f"({verified} files-verified, {len(entries) - verified} unverified)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
