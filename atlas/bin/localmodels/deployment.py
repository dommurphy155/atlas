"""Model configuration + deployment flow (Builder C).

Selecting a model never downloads anything.  The flow is:

    descriptor(s) ──normalize──▶ model (quant options actually available)
                  ──configure──▶ config {quant, context, advanced}
                  ──summary────▶ Install / Back   (still no download)
                  ──deploy─────▶ disk/memory checks, runtime install,
                                 resumable download w/ progress+cancel,
                                 checksum verify when known, preset
                                 generation, managed-slot registration

Inputs accepted by ``normalize_descriptor``:

- Builder B descriptor v1 dict (``descriptor.py``: source catalogue /
  hf / url / path / existing) — one already-chosen quant;
- a *list* of B descriptors for the same model at different quants —
  merged into quant options so the user can still change quant here;
- a catalogue entry dict (``quants: [{name, files: [...]}]``);
- the loose selected-model shape ``{source, repo_id, filename(s),
  quant, size, context_max, metadata}`` (files may list several quants,
  grouped by the quant parsed from each filename; split shards of one
  quant stay together, mmproj files attach to every option).

Everything is plain JSON-safe dicts so the selector (A), HF browser (B)
and dashboard can drive the same functions the CLI uses.  Context is
the user's call: 8192 is allowed, with an honest agent-ready warning
(Claude Code-class agents want >= 32768); nothing is silently floored.
"""
from __future__ import annotations

import re
import threading
from pathlib import Path

try:  # package import (localmodels.* / atlas.bin.localmodels.*)
    from . import installer as _installer
except ImportError:  # loaded by file path
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import installer as _installer  # type: ignore

def _load_theme():
    """Shared theme (atlas/bin/theme.py), however this module was
    imported; loaded by path if a foreign ``theme`` shadows it."""
    try:
        import theme as _t
        if hasattr(_t, "section"):
            return _t
    except ImportError:
        pass
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "theme.py"
    spec = importlib.util.spec_from_file_location("atlas_theme", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_theme = _load_theme()

AGENT_READY_CONTEXT = 32768
MIN_CONTEXT = 512
MAX_CONTEXT = 1048576
CONTEXT_PRESETS = (4096, 8192, 16384, 32768, 65536)
KV_QUANTS = ("f16", "q8_0", "q5_0", "q5_1", "q4_0", "q4_1")
BACKENDS = ("auto", "cpu", "vulkan", "cuda", "metal", "rocm")
FLASH_ATTENTION = ("auto", "on", "off")

ADVANCED_DEFAULTS = {
    "gpu_layers": "auto",      # "auto" | 0..999 (999 = all layers)
    "cpu_threads": None,       # None = runtime auto
    "batch_size": None,        # None = runtime auto
    "flash_attention": "auto",  # auto | on | off
    "kv_quant": "q8_0",
    "backend": "auto",         # auto | cpu | vulkan | cuda | metal | rocm
}


class ConfigError(ValueError):
    """Invalid deployment configuration; ``errors`` lists every problem."""

    def __init__(self, errors):
        self.errors = list(errors) if isinstance(errors, (list, tuple)) \
            else [str(errors)]
        super().__init__("; ".join(self.errors))


class DeploymentError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def format_bytes(n) -> str:
    if n is None:
        return "unknown size"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def format_duration(seconds) -> str:
    if seconds is None:
        return "--:--"
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def format_context(n) -> str:
    n = int(n)
    return f"{n // 1024}K" if n % 1024 == 0 and n >= 1024 else str(n)


# --------------------------------------------------------------------------
# Quant parsing / ordering (only quants that actually exist are offered)
# --------------------------------------------------------------------------

_QUANT_RE = re.compile(
    r"(?<![A-Z0-9])(IQ\d(?:_[A-Z0-9]+)+|Q\d(?:_[A-Z0-9]+)*|BF16|F16|F32|"
    r"MXFP4(?:_[A-Z0-9]+)?)(?![A-Z0-9])", re.IGNORECASE)
# Approximate bits-per-weight for ordering/default choice only.
_QUANT_BPW = {"Q2": 2.6, "IQ2": 2.4, "Q3": 3.4, "IQ3": 3.2, "Q4": 4.6,
              "IQ4": 4.3, "Q5": 5.6, "Q6": 6.6, "Q8": 8.5, "MXFP4": 4.3,
              "BF16": 16.0, "F16": 16.0, "F32": 32.0}


def parse_quant(filename: str | None) -> str | None:
    """Quant token from a GGUF filename, e.g. ``...-Q4_K_M.gguf``."""
    if not filename:
        return None
    stem = Path(str(filename)).name
    stem = re.sub(r"-\d{5}-of-\d{5}", "", stem)  # split-shard suffix
    matches = _QUANT_RE.findall(stem)
    if not matches:
        return None
    # Prefer the most specific (longest) token: Q4_K_M over Q4.
    return max(matches, key=len).upper()


def quant_bpw(name: str | None) -> float | None:
    if not name:
        return None
    name = str(name).upper()
    for prefix in sorted(_QUANT_BPW, key=len, reverse=True):
        if name.startswith(prefix):
            return _QUANT_BPW[prefix]
    return None


def _slug(text, fallback="local-model") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return slug[:64] or fallback


def _is_mmproj(filename) -> bool:
    return "mmproj" in Path(str(filename or "")).name.lower()


# --------------------------------------------------------------------------
# Descriptor normalisation
# --------------------------------------------------------------------------

def _norm_file(f, repo_id=None, revision=None) -> dict:
    if isinstance(f, str):
        f = {"filename": f}
    filename = f.get("filename") or f.get("path") or f.get("name")
    size = f.get("size_bytes") or f.get("size")
    return {
        "filename": filename,
        "local_name": Path(str(filename)).name if filename else None,
        "repo_id": f.get("repo_id") or f.get("repo") or repo_id,
        "revision": f.get("revision") or revision,
        "size_bytes": int(size) if size else None,
        "sha256": f.get("sha256"),
        "download_url": f.get("download_url") or f.get("url"),
        "mmproj": bool(f.get("_mmproj") or f.get("mmproj")
                       or _is_mmproj(filename)),
    }


def _option(name, files, descriptor=None, bpw=None) -> dict:
    sizes = [f["size_bytes"] for f in files]
    return {"name": name, "files": files,
            "size_bytes": sum(sizes) if files and all(sizes) else None,
            "bpw_effective": bpw or quant_bpw(name),
            "descriptor": descriptor}


def _arch_dict(raw, metadata) -> dict | None:
    for src in (raw.get("architecture"), (metadata or {}).get("architecture"),
                (metadata or {}).get("gguf")):
        if isinstance(src, dict) and src:
            return src
    return None


def _from_single_descriptor(d: dict) -> dict:
    """B descriptor v1 or the loose {source, repo_id, filename(s), ...}."""
    metadata = d.get("metadata") or {}
    source = str(d.get("source") or "hf").lower()
    source = {"huggingface": "hf", "existing_server": "existing"}.get(
        source, source)
    repo_id = d.get("repo_id") or d.get("repo") or d.get("hf_repo")
    revision = d.get("revision") or metadata.get("revision") \
        or metadata.get("sha")
    files_raw = d.get("files")
    if not files_raw:
        names = d.get("filenames") or d.get("filename") \
            or d.get("file") or []
        if isinstance(names, str):
            names = [names]
        files_raw = [{"filename": n} for n in names]
    files = [_norm_file(f, repo_id, revision) for f in files_raw]
    total = d.get("size_bytes") or d.get("size") or metadata.get("size_bytes")
    if total and len(files) == 1 and not files[0]["size_bytes"]:
        files[0]["size_bytes"] = int(total)
    sha = d.get("sha256") or metadata.get("sha256")
    if sha and len(files) == 1 and not files[0]["sha256"]:
        files[0]["sha256"] = sha
    if d.get("download_url") and files and not files[0]["download_url"]:
        files[0]["download_url"] = d["download_url"]

    # Loose shape may list several quants' files at once: group them.
    # A B descriptor (descriptor_version set) is already one quant.
    quant = d.get("quant")
    groups: dict[str, list] = {}
    mmproj = [f for f in files if f["mmproj"]]
    body = [f for f in files if not f["mmproj"]]
    if d.get("descriptor_version") or quant or len(body) <= 1:
        name = (quant or parse_quant(body[0]["filename"]) if body else quant) \
            or "GGUF"
        groups[str(name).upper()] = body
    else:
        for f in body:
            groups.setdefault(parse_quant(f["filename"]) or "GGUF",
                              []).append(f)
    options = [_option(name, [*fs, *mmproj],
                       descriptor=d if len(groups) == 1 else None)
               for name, fs in groups.items()]
    options.sort(key=lambda o: quant_bpw(o["name"]) or 0)

    display = d.get("display_name") or d.get("name") \
        or (repo_id.split("/")[-1] if repo_id else None) \
        or d.get("model_id") or "Local model"
    model_id = d.get("catalogue_id") or d.get("id") \
        or _slug(repo_id.split("/")[-1] if repo_id else display)
    ctx = d.get("context") if isinstance(d.get("context"), dict) else {}
    return {
        "source": source, "id": model_id, "catalogue_id": d.get("catalogue_id"),
        "display_name": display, "repo_id": repo_id, "revision": revision,
        "context_max": d.get("context_max") or ctx.get("native")
        or metadata.get("context_max"),
        "context_recommended": d.get("context_recommended")
        or ctx.get("recommended"),
        "architecture": _arch_dict(d, metadata),
        "params_total": d.get("params_total") or metadata.get("params_total"),
        "licence": d.get("licence") or d.get("license"),
        "gated": bool(d.get("gated")
                      or (d.get("licence") or {}).get("gated")),
        "warnings": list(d.get("warnings") or []),
        "metadata": metadata, "quants": options,
        "catalogue_entry": None, "descriptor": d,
        "suggested_preset": d.get("suggested_preset"),
        "local_path": d.get("local_path"), "base_url": d.get("base_url"),
        "model_id": d.get("model_id"), "runtime_kind": d.get("runtime_kind"),
        "download_url": d.get("download_url"),
        "estimate": d.get("estimate"),
    }


def _from_catalogue_entry(entry: dict) -> dict:
    options = []
    quants = entry.get("quants") or []
    if isinstance(quants, dict):
        quants = [{"name": k, **(v or {})} for k, v in quants.items()]
    for q in quants:
        name = q.get("name") or q.get("quant")
        files = [_norm_file(f, q.get("repo") or entry.get("repo")
                            or entry.get("hf_repo"),
                            q.get("revision") or entry.get("revision")
                            or entry.get("hf_revision"))
                 for f in q.get("files") or []]
        if not files and (q.get("filename") or q.get("path")):
            files = [_norm_file(q, entry.get("repo"), entry.get("revision"))]
        if isinstance(q.get("mmproj"), dict):
            files.append(_norm_file({**q["mmproj"], "_mmproj": True}))
        if name and files:
            options.append(_option(str(name).upper(), files,
                                   bpw=q.get("bpw_effective")))
    options.sort(key=lambda o: quant_bpw(o["name"]) or 0)
    ctx = entry.get("context") or {}
    repo_id = next((f["repo_id"] for o in options for f in o["files"]
                    if f["repo_id"]), None)
    return {
        "source": "catalogue", "id": entry.get("id")
        or entry.get("catalogue_id"), "catalogue_id": entry.get("id")
        or entry.get("catalogue_id"),
        "display_name": entry.get("display_name") or entry.get("name")
        or entry.get("id"), "repo_id": repo_id, "revision": None,
        "context_max": ctx.get("native") if isinstance(ctx, dict)
        else entry.get("context_max"),
        "context_recommended": ctx.get("recommended")
        if isinstance(ctx, dict) else None,
        "architecture": entry.get("architecture")
        if isinstance(entry.get("architecture"), dict) else None,
        "params_total": entry.get("params_total"),
        "licence": entry.get("licence") or entry.get("license"),
        "gated": bool((entry.get("licence") or {}).get("gated")),
        "warnings": list(entry.get("warnings") or []),
        "metadata": {"family": entry.get("family"),
                     "tool_calling": entry.get("tool_calling"),
                     "coding_tier": entry.get("coding_tier")},
        "quants": options, "catalogue_entry": entry, "descriptor": None,
        "suggested_preset": None, "local_path": None, "base_url": None,
        "model_id": None, "runtime_kind": None, "download_url": None,
        "estimate": None,
    }


def normalize_descriptor(raw) -> dict:
    """Any accepted selected-model shape -> normalized model dict.

    A list of descriptors (same model, different quants) merges into
    one model with a quant option per descriptor; the chosen option
    keeps its descriptor so deploy downloads exactly those files.
    """
    if isinstance(raw, (list, tuple)):
        if not raw:
            raise ConfigError("no model descriptor given")
        models = [normalize_descriptor(r) for r in raw]
        base = models[0]
        options, seen = [], set()
        for m in models:
            for o in m["quants"]:
                if o["name"] not in seen:
                    seen.add(o["name"])
                    options.append(o)
        options.sort(key=lambda o: quant_bpw(o["name"]) or 0)
        base = {**base, "quants": options}
        return base
    if not isinstance(raw, dict):
        raise ConfigError(f"model descriptor must be an object, got "
                          f"{type(raw).__name__}")
    if raw.get("quants") and (raw.get("id") or raw.get("catalogue_id")) \
            and not raw.get("descriptor_version"):
        return _from_catalogue_entry(raw)
    if raw.get("quants") and isinstance(raw["quants"], list) \
            and raw["quants"] and isinstance(raw["quants"][0], dict) \
            and (raw["quants"][0].get("filename")
                 or raw["quants"][0].get("filenames")):
        # Loose shape with per-quant file lists.
        merged = []
        for q in raw["quants"]:
            merged.append({**raw, "quants": None,
                           "quant": q.get("name") or q.get("quant"),
                           "filename": q.get("filename"),
                           "filenames": q.get("filenames"),
                           "files": q.get("files"),
                           "size": q.get("size_bytes") or q.get("size")})
        return normalize_descriptor(merged)
    return _from_single_descriptor(raw)


def quant_option(model: dict, quant: str | None) -> dict | None:
    if not model.get("quants"):
        return None
    if quant is None:
        return default_quant(model)
    wanted = str(quant).upper()
    return next((o for o in model["quants"] if o["name"] == wanted), None)


def default_quant(model: dict) -> dict | None:
    """Q4_K_M if offered, else smallest quant at/above Q4 quality,
    else the largest available (never invent one that isn't there)."""
    options = model.get("quants") or []
    if not options:
        return None
    for o in options:
        if o["name"] == "Q4_K_M":
            return o
    at_least_q4 = [o for o in options if (quant_bpw(o["name"]) or 0) >= 4.0]
    if at_least_q4:
        return min(at_least_q4, key=lambda o: quant_bpw(o["name"]))
    return max(options, key=lambda o: quant_bpw(o["name"]) or 0)


# --------------------------------------------------------------------------
# Memory estimation (weights + KV + overhead vs VRAM / RAM)
# --------------------------------------------------------------------------

def _gpu_pool(hardware: dict | None) -> dict | None:
    gpus = [g for g in (hardware or {}).get("gpus") or []
            if isinstance(g, dict) and g.get("usable_for_compute", True)]
    if not gpus:
        return None
    def usable(g):
        mem = g.get("memory") or {}
        return mem.get("usable_bytes") or mem.get("total_bytes") or 0
    gpu = max(gpus, key=usable)
    mem = gpu.get("memory") or {}
    return {"name": gpu.get("name") or gpu.get("vendor") or "GPU",
            "vendor": gpu.get("vendor"), "kind": mem.get("kind"),
            "total_bytes": mem.get("total_bytes"),
            "usable_bytes": usable(gpu) or None}


def _ram_pool(hardware: dict | None) -> dict:
    ram = (hardware or {}).get("ram") or {}
    total = ram.get("total_bytes")
    usable = None
    if total:
        usable = max(0, int(total) - max(4 * 1024 ** 3, int(total * 0.25)))
    return {"total_bytes": total, "usable_bytes": usable,
            "available_bytes": ram.get("available_bytes")}


def memory_estimate(model: dict, quant: str | None, context: int,
                    hardware: dict | None = None,
                    kv_quant: str = "q8_0") -> dict:
    """Weights + KV cache + runtime overhead at ``context``.

    KV is exact when the architecture is known (estimator math);
    otherwise ``kv_bytes`` is None and the total is a floor, labelled
    as such — never presented as the whole requirement.
    """
    option = quant_option(model, quant)
    if model.get("context_max"):
        context = min(int(context), int(model["context_max"]))
    weights = option["size_bytes"] if option else None
    warnings: list[str] = []
    kv_bytes = None
    if model.get("architecture"):
        try:
            try:
                from . import estimator as _est
            except ImportError:
                import estimator as _est  # type: ignore
            entry = {"architecture": model["architecture"],
                     "params_total": model.get("params_total")}
            kv, kv_warnings = _est.kv_cache_bytes(entry, int(context),
                                                  kv_quant)
            if kv:
                kv_bytes = kv
            warnings.extend(kv_warnings)
        except Exception:
            kv_bytes = None
    if kv_bytes is None:
        warnings.append("KV cache size unknown (architecture not provided); "
                        "memory total excludes KV and is a floor.")
    overhead = int(max(0.7 * 1024 ** 3, (weights or 0) * 0.09)) \
        if weights else None
    total = None
    if weights:
        total = weights + (kv_bytes or 0) + (overhead or 0)
    gpu, ram = _gpu_pool(hardware), _ram_pool(hardware)
    fits = "unknown"
    if total and hardware:
        vram = (gpu or {}).get("usable_bytes")
        ram_usable = ram.get("usable_bytes")
        unified = gpu and gpu.get("kind") in ("unified", "shared")
        if unified and vram:
            fits = "unified" if total <= vram else "too_big"
            if total > vram:
                warnings.append(
                    f"Needs ~{format_bytes(total)} but unified memory is "
                    f"{format_bytes(vram)} usable — will swap or fail to load.")
        elif vram and total <= vram:
            fits = "vram"
        elif vram and ram_usable and total <= vram + ram_usable:
            fits = "ram_offload"
            warnings.append(
                f"Needs ~{format_bytes(total)} vs {format_bytes(vram)} "
                f"usable VRAM — partial RAM offload (slower decode).")
        elif ram_usable and total <= ram_usable:
            fits = "ram"
            if not vram:
                warnings.append("CPU/RAM only: decode and especially "
                                "prefill will be slow for agent prompts.")
        elif ram_usable or vram:
            fits = "too_big"
            warnings.append(
                f"Needs ~{format_bytes(total)} but only "
                f"{format_bytes(vram)} VRAM + {format_bytes(ram_usable)} "
                "usable RAM — likely OOM/swap; pick a smaller quant or "
                "shorter context.")
    return {"weights_bytes": weights, "kv_bytes": kv_bytes,
            "overhead_bytes": overhead, "total_bytes": total,
            "kv_quant": kv_quant, "context": int(context), "fits": fits,
            "gpu": gpu, "ram": ram, "warnings": warnings}


def quant_options(model: dict, hardware: dict | None = None,
                  context: int = AGENT_READY_CONTEXT,
                  kv_quant: str = "q8_0") -> list[dict]:
    """Actually-available quants with download size + memory requirement."""
    out = []
    for o in model.get("quants") or []:
        mem = memory_estimate(model, o["name"], context, hardware, kv_quant)
        out.append({"name": o["name"], "size_bytes": o["size_bytes"],
                    "download_size_bytes": o["size_bytes"],
                    "files": [f["filename"] for f in o["files"]],
                    "shards": len([f for f in o["files"]
                                   if not f["mmproj"]]),
                    "bpw_effective": o.get("bpw_effective"),
                    "memory": mem, "fits": mem["fits"],
                    "warnings": mem["warnings"]})
    return out


def context_options(model: dict) -> list[dict]:
    """Preset contexts the model supports (custom values also allowed)."""
    ctx_max = model.get("context_max")
    values = [c for c in CONTEXT_PRESETS if not ctx_max or c <= ctx_max]
    if ctx_max and ctx_max < CONTEXT_PRESETS[0]:
        values = [int(ctx_max)]
    return [{"value": c, "label": format_context(c),
             "agent_ready": c >= AGENT_READY_CONTEXT} for c in values]


# --------------------------------------------------------------------------
# Configuration: build + validate (no download anywhere in here)
# --------------------------------------------------------------------------

def _norm_advanced(advanced: dict | None) -> tuple[dict, list[str]]:
    adv = dict(ADVANCED_DEFAULTS)
    errors: list[str] = []
    for key, value in (advanced or {}).items():
        if key not in ADVANCED_DEFAULTS:
            errors.append(f"unknown advanced option {key!r} "
                          f"(known: {', '.join(ADVANCED_DEFAULTS)})")
            continue
        if value is not None:
            adv[key] = value
    gl = adv["gpu_layers"]
    if isinstance(gl, str) and gl.lower() in ("auto", "all"):
        adv["gpu_layers"] = "auto" if gl.lower() == "auto" else 999
    else:
        try:
            adv["gpu_layers"] = int(gl)
            if not 0 <= adv["gpu_layers"] <= 999:
                errors.append("gpu_layers must be auto or 0..999")
        except (TypeError, ValueError):
            errors.append(f"gpu_layers must be auto or a number, got {gl!r}")
    for key, lo, hi in (("cpu_threads", 1, 256), ("batch_size", 32, 8192)):
        v = adv[key]
        if v is None or (isinstance(v, str) and v.lower() == "auto"):
            adv[key] = None
        else:
            try:
                adv[key] = int(v)
                if not lo <= adv[key] <= hi:
                    errors.append(f"{key} must be auto or {lo}..{hi}")
            except (TypeError, ValueError):
                errors.append(f"{key} must be auto or a number, got {v!r}")
    fa = adv["flash_attention"]
    if isinstance(fa, bool):
        fa = "on" if fa else "off"
    adv["flash_attention"] = str(fa).lower()
    if adv["flash_attention"] not in FLASH_ATTENTION:
        errors.append("flash_attention must be auto, on or off")
    adv["kv_quant"] = str(adv["kv_quant"]).lower()
    if adv["kv_quant"] not in KV_QUANTS:
        errors.append(f"kv_quant must be one of {', '.join(KV_QUANTS)}")
    backend = str(adv["backend"]).lower()
    if backend.startswith("cuda"):
        backend = "cuda"
    elif backend.startswith("rocm"):
        backend = "rocm"
    adv["backend"] = backend
    if backend not in BACKENDS:
        errors.append(f"backend must be one of {', '.join(BACKENDS)}")
    return adv, errors


def parse_context(value) -> int:
    """8192 | '8192' | '8k' | '32K' | '64k' -> int tokens."""
    if isinstance(value, int):
        return value
    text = str(value).strip().lower().replace(",", "").replace("_", "")
    mult = 1
    if text.endswith("k"):
        mult, text = 1024, text[:-1]
    return int(float(text) * mult)


def validate_config(model: dict, config: dict,
                    hardware: dict | None = None) -> dict:
    """{ok, errors, warnings, memory, download_size_bytes, config}.

    Errors block deployment; warnings (sub-agent context, VRAM/RAM
    pressure, unknown KV) are the user's call and never block.
    """
    errors: list[str] = []
    warnings: list[str] = list(model.get("warnings") or [])
    option = quant_option(model, config.get("quant"))
    if model.get("source") != "existing" and not model.get("quants"):
        errors.append("model has no downloadable GGUF files")
    elif config.get("quant") and option is None:
        available = ", ".join(o["name"] for o in model.get("quants") or [])
        errors.append(f"quant {config['quant']!r} is not available for "
                      f"this model (available: {available or 'none'})")
    try:
        context = parse_context(config.get("context")
                                or AGENT_READY_CONTEXT)
    except (TypeError, ValueError):
        context, errors = AGENT_READY_CONTEXT, errors + [
            f"context must be a number of tokens, got "
            f"{config.get('context')!r}"]
    ctx_max = model.get("context_max")
    if context < MIN_CONTEXT:
        errors.append(f"context {context} is below the {MIN_CONTEXT} "
                      "token minimum llama.cpp will run")
    if context > MAX_CONTEXT:
        errors.append(f"context {context} exceeds the {MAX_CONTEXT} "
                      "token runtime cap")
    if ctx_max and context > ctx_max:
        errors.append(f"context {context} exceeds this model's native "
                      f"context {ctx_max}")
    if context % 256:
        warnings.append(f"context {context} is not a multiple of 256; "
                        "llama.cpp may round it.")
    if context < AGENT_READY_CONTEXT:
        warnings.append(
            f"context {context} ({format_context(context)}) is below the "
            f"{format_context(AGENT_READY_CONTEXT)} agent-ready guidance: "
            "fine for chat/short tasks, but Claude Code-class agents "
            "will truncate/compact constantly. Your call — it will "
            "install exactly as chosen.")
    adv, adv_errors = _norm_advanced(config.get("advanced"))
    errors.extend(adv_errors)
    if model.get("gated"):
        warnings.append("gated model: download needs a Hugging Face token "
                        "and licence acceptance on the repo page.")
    licence = model.get("licence") or {}
    threshold = licence.get("commercial_threshold") \
        if isinstance(licence, dict) else None
    if threshold:
        text = threshold.get("warning_text") if isinstance(threshold, dict) \
            else threshold
        if text and not any(str(text) in w for w in warnings):
            warnings.append(f"licence: {text}")
    memory = memory_estimate(model, option["name"] if option else None,
                             context, hardware, adv["kv_quant"]) \
        if option else None
    if memory:
        for w in memory["warnings"]:
            if w not in warnings:
                warnings.append(w)
    normalised = {"quant": option["name"] if option else config.get("quant"),
                  "context": context, "advanced": adv,
                  "include_mmproj": bool(config.get("include_mmproj", True))}
    warnings = list(dict.fromkeys(warnings))
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "memory": memory,
            "download_size_bytes": option["size_bytes"] if option else None,
            "config": normalised}


def build_config(model: dict, quant: str | None = None,
                 context=None, advanced: dict | None = None,
                 hardware: dict | None = None,
                 include_mmproj: bool = True) -> dict:
    """Validated config with sensible defaults; raises ConfigError."""
    option = quant_option(model, quant)
    if context is None:
        context = min(AGENT_READY_CONTEXT,
                      model.get("context_max") or AGENT_READY_CONTEXT)
    config = {"quant": option["name"] if option else quant,
              "context": context, "advanced": advanced or {},
              "include_mmproj": include_mmproj}
    result = validate_config(model, config, hardware)
    if not result["ok"]:
        raise ConfigError(result["errors"])
    return result["config"]


def default_config(model: dict, hardware: dict | None = None) -> dict:
    return build_config(model, hardware=hardware)


# --------------------------------------------------------------------------
# Deployment summary screen
# --------------------------------------------------------------------------

def _offload_label(adv: dict, hardware) -> str:
    gl = adv.get("gpu_layers", "auto")
    gpu = _gpu_pool(hardware)
    if gl == "auto":
        return f"auto (runtime decides{'; GPU ' + gpu['name'] if gpu else ''})"
    if gl == 0:
        return "0 layers (CPU only)"
    if gl >= 999:
        return "all layers on GPU"
    return f"{gl} layers on GPU"


def render_summary(model: dict, config: dict, hardware: dict | None = None,
                   runtime: dict | None = None, width: int | None = None,
                   ansi: bool | None = None) -> str:
    """The pre-install summary. Rendering it downloads nothing.

    Sectioned HARDWARE / MODEL / CONTEXT / RESOURCE ESTIMATE with the
    actions last; colour only on a TTY (never under NO_COLOR), and
    no line exceeds 80 columns."""
    result = validate_config(model, config, hardware)
    cfg, adv = result["config"], result["config"]["advanced"]
    option = quant_option(model, cfg["quant"])
    mem = result["memory"] or {}
    gpu = _gpu_pool(hardware)
    th = _theme.Theme(_theme.color_enabled() if ansi is None else ansi)
    width = _theme.terminal_width() if width is None else width
    model_value = (f"{model.get('display_name')} ({model.get('source')}"
                   + (f", {model['repo_id']}" if model.get("repo_id")
                      else "") + ")")
    lines = _theme.title("Deployment summary", width, th)
    if model.get("source") == "existing":
        lines += _theme.section("Model", width, th)
        lines += _theme.kv_lines([
            ("Model", model_value),
            ("Server", f"{model.get('base_url')} "
                       f"(model {model.get('model_id')})"),
        ], width, th)
        lines += _theme.section("Resource estimate", width, th)
        lines += _theme.kv_lines([
            ("Download", "none — connecting to the existing server"),
        ], width, th)
    else:
        shards = len([f for f in (option or {}).get("files") or []
                      if not f["mmproj"]])
        gpu_label = (f"{gpu['name']} {format_bytes(gpu['usable_bytes'])} usable"
                     if gpu and gpu.get("usable_bytes")
                     else gpu["name"] if gpu
                     else "none detected (CPU)" if hardware else "unknown")
        extra = []
        if adv["cpu_threads"]:
            extra.append(f"threads {adv['cpu_threads']}")
        if adv["batch_size"]:
            extra.append(f"batch {adv['batch_size']}")
        if adv["flash_attention"] != "auto":
            extra.append(f"flash-attn {adv['flash_attention']}")
        extra.append(f"KV cache {adv['kv_quant']}")
        if adv["backend"] != "auto":
            extra.append(f"backend {adv['backend']}")
        lines += _theme.section("Hardware", width, th)
        lines += _theme.kv_lines([
            ("GPU", gpu_label),
            ("Offload", _offload_label(adv, hardware)),
            ("Runtime", f"llama.cpp {runtime.get('version')} "
                        f"({runtime.get('backend')}) — already installed"
                        if runtime else
                        "managed llama.cpp (pinned build, "
                        f"backend {adv['backend']}) — will install"),
            ("Advanced", ", ".join(extra)),
        ], width, th)
        lines += _theme.section("Model", width, th)
        lines += _theme.kv_lines([
            ("Model", model_value),
            ("Quant", cfg["quant"]
             + (f" ({shards} shard files)" if shards > 1 else "")),
        ], width, th)
        lines += _theme.section("Context", width, th)
        lines += _theme.kv_lines([
            ("Context", f"{cfg['context']} tokens "
                        f"({format_context(cfg['context'])})"
                        + (" — agent-ready" if cfg["context"]
                           >= AGENT_READY_CONTEXT else
                           " — below agent-ready "
                           f"{format_context(AGENT_READY_CONTEXT)} guidance")),
        ], width, th)
        size = result["download_size_bytes"]
        estimate = [("Download", format_bytes(size) if size
                     else "size unknown until transfer")]
        if mem.get("total_bytes"):
            kv = format_bytes(mem["kv_bytes"]) if mem.get("kv_bytes") \
                else "unknown"
            estimate.append(
                ("Memory", f"~{format_bytes(mem['total_bytes'])} "
                           f"(weights {format_bytes(mem['weights_bytes'])}"
                           f" + KV {kv} + overhead "
                           f"{format_bytes(mem['overhead_bytes'])})"
                           f" — fits: {mem['fits']}"))
        lines += _theme.section("Resource estimate", width, th)
        lines += _theme.kv_lines(estimate, width, th)
    for w in result["warnings"]:
        lines += _theme.warning(f"warning: {w}", width, th)
    for e in result["errors"]:
        lines += _theme.error(f"error: {e}", width, th)
    lines += _theme.actions(
        ["[I]nstall", "[B]ack", "[Q]uit"], width, th,
        hint="Nothing downloads until you choose Install.")
    return "\n".join(lines)

# --------------------------------------------------------------------------
# Interactive configuration (quant -> context -> advanced -> summary)
# --------------------------------------------------------------------------

def _ask(input_fn, output_fn, prompt):
    try:
        return input_fn(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return None


def configure_interactively(model: dict, hardware: dict | None = None,
                            defaults: dict | None = None,
                            input_fn=input, output_fn=print,
                            runtime: dict | None = None) -> dict | None:
    """Walk quant/context/advanced/summary. Returns the chosen config,
    or None on quit/cancel. Downloads nothing — deploy() is separate.
    Back at the summary returns to the quant step with choices kept."""
    if model.get("source") == "existing":
        # Nothing to configure/download: summary is the confirm step.
        config = build_config(model)
        output_fn(render_summary(model, config, hardware, runtime))
        while True:
            ans = _ask(input_fn, output_fn, "Connect / Quit [I/q]: ")
            if ans is None or ans.lower() in ("q", "quit", "b", "back"):
                return None
            if ans.lower() in ("", "i", "install", "c", "connect",
                               "y", "yes"):
                return config
            output_fn("  choose I (connect) or Q (quit)")
    th = _theme.Theme.for_stream()
    width = _theme.terminal_width()

    def show(lines):
        for line in lines:
            output_fn(line)

    def refresh():
        # Re-read size/colour per screen so a resize between prompts
        # is honoured instead of rendering at the stale width.
        return _theme.Theme.for_stream(), _theme.terminal_width()

    base = defaults or {}
    quant = base.get("quant")
    context = base.get("context")
    advanced = dict(base.get("advanced") or {})
    while True:
        # --- quant (only what actually exists) ---
        options = quant_options(model, hardware,
                                parse_context(context)
                                if context else AGENT_READY_CONTEXT)
        if len(options) > 1:
            th, width = refresh()
            show(_theme.section("Model", width, th))
            show(_theme.kv_lines(
                [("Model", model.get("display_name"))], width, th))
            show(_theme.note(
                "Choose a quant — only GGUF files that actually exist "
                "are listed; sizes are estimates.", width, th))
            default_name = (quant_option(model, quant) or {}).get("name")
            show(_theme.option_rows([
                {"label": o["name"]
                 + (" (default)" if o["name"] == default_name else ""),
                 "detail": f"download {format_bytes(o['size_bytes'])} · "
                           f"memory ~{format_bytes(o['memory']['total_bytes'])}"
                           f" · [{o['memory']['fits']}]"}
                for o in options], width, th))
            while True:
                ans = _ask(input_fn, output_fn,
                           "Quant [number/name, Enter=default, q=quit]: ")
                if ans is None or ans.lower() in ("q", "quit"):
                    return None
                if not ans:
                    quant = default_name
                    break
                picked = None
                if ans.isdigit() and 1 <= int(ans) <= len(options):
                    picked = options[int(ans) - 1]["name"]
                elif quant_option(model, ans):
                    picked = quant_option(model, ans)["name"]
                if picked:
                    quant = picked
                    break
                output_fn(f"  not an available quant: {ans}")
        elif options:
            quant = options[0]["name"]
            th, width = refresh()
            show(_theme.section("Model", width, th))
            show(_theme.kv_lines([
                ("Model", model.get("display_name")),
                ("Quant", f"{quant} "
                          f"({format_bytes(options[0]['size_bytes'])} "
                          "download)"),
            ], width, th))
        # --- context ---
        ctx_opts = context_options(model)
        default_ctx = parse_context(context) if context else \
            AGENT_READY_CONTEXT
        if model.get("context_max"):
            default_ctx = min(default_ctx, model["context_max"])
        th, width = refresh()
        show(_theme.section("Context", width, th))
        show(_theme.note(
            f"Agent-ready guidance: >= "
            f"{format_context(AGENT_READY_CONTEXT)} for Claude "
            "Code-class agents; smaller is allowed.", width, th))
        show(_theme.option_rows([
            {"label": o["label"]
             + (" (default)" if o["value"] == default_ctx else ""),
             "detail": f"{o['value']} tokens · memory "
                       f"~{format_bytes(memory_estimate(model, quant, o['value'], hardware, advanced.get('kv_quant', 'q8_0'))['total_bytes'])}"
                       f" · [{'agent-ready' if o['agent_ready'] else 'chat/short'}]"}
            for o in ctx_opts], width, th))
        show(_theme.note(
            "Or type a custom token count (e.g. 12288, 48k).",
            width, th))
        while True:
            ans = _ask(input_fn, output_fn,
                       "Context [number/tokens, Enter=default, q=quit]: ")
            if ans is None or ans.lower() in ("q", "quit"):
                return None
            if not ans:
                context = default_ctx
                break
            try:
                picked = ctx_opts[int(ans) - 1]["value"] \
                    if ans.isdigit() and 1 <= int(ans) <= len(ctx_opts) \
                    else parse_context(ans)
            except (ValueError, IndexError):
                output_fn(f"  not a context value: {ans}")
                continue
            check = validate_config(model, {"quant": quant,
                                            "context": picked,
                                            "advanced": advanced}, hardware)
            ctx_errors = [e for e in check["errors"]
                          if e.startswith("context")]
            if ctx_errors:
                output_fn(f"  {ctx_errors[0]}")
                continue
            context = picked
            for w in check["warnings"]:
                if "agent-ready" in w or "VRAM" in w or "OOM" in w:
                    output_fn(f"  warning: {w}")
            break
        # --- advanced (skippable; progressive disclosure) ---
        th, width = refresh()
        show(_theme.section("Advanced", width, th))
        show(_theme.note(
            "Optional — auto defaults suit most machines; edit only "
            "if you know why.", width, th))
        ans = _ask(input_fn, output_fn,
                   "Advanced options? [Enter=skip (auto defaults), "
                   "a=edit, q=quit]: ")
        if ans is None or ans.lower() in ("q", "quit"):
            return None
        if ans.lower() in ("a", "advanced", "edit"):
            prompts = [
                ("gpu_layers", "GPU offload layers [auto/0..999]"),
                ("cpu_threads", "CPU threads [auto/N]"),
                ("batch_size", "Batch size [auto/N]"),
                ("flash_attention", "Flash attention [auto/on/off]"),
                ("kv_quant", f"KV cache quant [{'/'.join(KV_QUANTS)}]"),
                ("backend", f"Backend [{'/'.join(BACKENDS)}]"),
            ]
            for key, label in prompts:
                current = advanced.get(key, ADVANCED_DEFAULTS[key])
                shown = "auto" if current is None else current
                value = _ask(input_fn, output_fn,
                             f"  {label} (current {shown}, Enter=keep): ")
                if value is None:
                    return None
                if value:
                    advanced[key] = value
        # --- summary: Install / Back ---
        try:
            config = build_config(model, quant=quant, context=context,
                                  advanced=advanced, hardware=hardware)
        except ConfigError as e:
            output_fn(f"error: {e}")
            continue
        output_fn(render_summary(model, config, hardware, runtime))
        while True:
            ans = _ask(input_fn, output_fn, "Install / Back / Quit "
                       "[I/b/q]: ")
            if ans is None or ans.lower() in ("q", "quit"):
                return None
            if ans.lower() in ("", "i", "install", "y", "yes"):
                return config
            if ans.lower() in ("b", "back"):
                break  # loop back to quant, choices kept as defaults
            output_fn("  choose I (install), B (back) or Q (quit)")


# --------------------------------------------------------------------------
# Deployment (the only step that downloads)
# --------------------------------------------------------------------------

def deploy(model: dict, config: dict, data_dir, manager=None,
           hardware: dict | None = None, progress_cb=None,
           cancel_event: threading.Event | None = None, opener=None,
           hf_token: str | None = None, ensure_runtime: bool = True,
           start_runtime: bool = False, activate: bool = False) -> dict:
    """Install a configured model and register it in Atlas.

    Disk shortage and invalid config are hard errors; memory pressure
    is warned, not blocked (user's call).  Cancel (event or Ctrl-C)
    leaves partial files in place for resume.  Returns the registry
    record plus warnings/registration/base_url.
    """
    result = validate_config(model, config, hardware)
    if not result["ok"]:
        raise ConfigError(result["errors"])
    cfg = result["config"]
    warnings = list(result["warnings"])
    if manager is None:
        try:
            from .runtime_manager import RuntimeManager
        except ImportError:
            from runtime_manager import RuntimeManager  # type: ignore
        manager = RuntimeManager(str(data_dir))

    if model.get("source") == "existing":
        if progress_cb:
            progress_cb({"state": "registering", "stage": "install",
                         "detail": model["base_url"]})
        connected = manager.connect_external(
            model["base_url"], model["model_id"], activate=activate)
        if progress_cb:
            progress_cb({"state": "stage_done", "stage": "install",
                         "detail": model["model_id"]})
        return {"source": "existing", "preset_name": model["model_id"],
                "base_url": model["base_url"], "connected": connected,
                "warnings": warnings, "config": cfg}

    # Disk gate before anything downloads.
    size = result["download_size_bytes"]
    if size and model.get("source") != "path":
        _installer.disk_precheck(
            Path(data_dir) / "local_data" / "models", size)

    runtime = (manager.installed() or {}).get("runtime") \
        if hasattr(manager, "installed") else None
    backend = cfg["advanced"]["backend"]
    backend_mismatch = bool(runtime and backend != "auto"
                            and not str(runtime.get("backend", ""))
                            .startswith(backend))
    if ensure_runtime and (not runtime or backend_mismatch):
        if progress_cb:
            progress_cb({"state": "installing_runtime", "stage": "runtime",
                         "backend": backend})
        runtime = manager.install_runtime(
            hardware=hardware, progress_cb=progress_cb,
            cancel_event=cancel_event,
            backend=None if backend == "auto" else backend)
    elif progress_cb:
        progress_cb({"state": "skipped", "stage": "runtime",
                     "detail": "already installed" if runtime
                     else "not needed"})
    if progress_cb and model.get("source") == "path":
        for stage in ("download", "verify"):
            progress_cb({"state": "skipped", "stage": stage,
                         "detail": "local file, no download"})
        progress_cb({"state": "registering", "stage": "install",
                     "detail": "registering local GGUF in place"})

    try:
        record = manager.install_configured(
            model, cfg, progress_cb=progress_cb,
            cancel_event=cancel_event, opener=opener, hf_token=hf_token)
    except KeyboardInterrupt:
        if cancel_event is not None:
            cancel_event.set()
        raise _installer.Cancelled(
            "deployment cancelled — partial download kept for resume; "
            "run install again to continue") from None

    registered = manager.register_managed(record["preset_name"],
                                          activate=activate)
    out = {**record, "warnings": warnings, "config": cfg,
           "registered": registered.get("registered"),
           "registration": registered,
           "base_url": manager.base_url(),
           "runtime": runtime}
    if start_runtime:
        try:
            started = manager.start()
            if activate:
                try:
                    out["load"] = manager.load(record["preset_name"])
                except Exception as e:  # noqa: BLE001
                    out["warnings"] = [*out["warnings"],
                                       f"model load failed: {e}"]
            out["runtime_start"] = started
            if isinstance(started, dict) and not started.get("ok", True):
                out["warnings"] = [*warnings,
                                   f"runtime start: {started.get('message')}"]
        except Exception as e:  # noqa: BLE001 — installed; start is retryable
            out["warnings"] = [*warnings, f"runtime start failed: {e}"]
    return out


__all__ = ["AGENT_READY_CONTEXT", "MIN_CONTEXT", "CONTEXT_PRESETS",
           "KV_QUANTS", "BACKENDS", "ADVANCED_DEFAULTS", "ConfigError",
           "DeploymentError", "format_bytes", "format_duration",
           "format_context", "parse_quant", "quant_bpw",
           "normalize_descriptor", "quant_option", "default_quant",
           "memory_estimate", "quant_options", "context_options",
           "parse_context", "validate_config", "build_config",
           "default_config", "render_summary", "configure_interactively",
           "deploy"]
