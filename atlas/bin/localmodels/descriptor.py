"""Selected-model descriptor: the one shape every local-model source
(catalogue / Hugging Face / GGUF URL / local path / existing server)
hands to deployment (installer / runtime manager / config-apply).

This module is the contract between discovery+browser (Builder B) and
deployment+management (Builder C).  A descriptor is a plain JSON-safe
dict; ``validate_descriptor`` is the gate C should run before acting.

Descriptor shape (version 1)::

    {
      "descriptor_version": 1,
      "source": "catalogue" | "hf" | "url" | "path" | "existing",
      "display_name": str,
      "suggested_preset": str,          # slug C may use as preset name
      # download identity (catalogue / hf; url uses download_url)
      "catalogue_id": str | None,
      "repo_id": str | None,            # HF repo, e.g. "Qwen/Qwen3-8B-GGUF"
      "revision": str | None,           # commit SHA or branch; None = main
      "quant": str | None,              # e.g. "Q5_K_M" (None if unknown)
      "filename": str | None,           # first/primary file
      "filenames": [str, ...],          # all files incl. split shards
      "files": [{"repo_id", "revision", "filename", "size_bytes",
                 "sha256", "download_url"}, ...],
      "download_url": str | None,       # source=url (or single-file hf)
      "size_bytes": int | None,         # total download size if known
      # model facts (None = unknown, never invented)
      "params_total": int | None,
      "architecture": str | None,
      "context_max": int | None,        # native context if known
      "context_recommended": int | None,
      "licence": {"name", "url", "gated", "commercial_threshold"} | None,
      "gated": bool,
      # source=path
      "local_path": str | None,
      # source=existing (connect, do not download)
      "base_url": str | None,           # OpenAI-compatible, ends /v1
      "model_id": str | None,           # id as listed by /v1/models
      "runtime_kind": str | None,       # ollama|lm_studio|llama_server|...
      # judgement at selection time (estimator output or None)
      "estimate": dict | None,
      "warnings": [str, ...],
      "metadata": {...},                # source-specific extras (HF stats…)
    }

Rules C can rely on:
- catalogue/hf: ``files`` non-empty, every file has filename; size/sha256
  present when the source knew them (catalogue verified files always do;
  HF tree files carry lfs sha256 when LFS).  Split GGUFs list every shard
  in order; ``filename`` is shard 1 (the one llama.cpp is pointed at).
- url: ``download_url`` is https (or http on loopback), filename ends
  .gguf; size_bytes may be None if the server hid it.
- path: ``local_path`` exists and starts with GGUF magic (validated at
  selection); ``files`` lists shard siblings when split.
- existing: ``base_url`` + ``model_id`` probed live; nothing to download.
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

DESCRIPTOR_VERSION = 1
SOURCES = ("catalogue", "hf", "url", "path", "existing")
HF_BASE = "https://huggingface.co"


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")
    return slug[:64] or "local-model"


def hf_resolve_url(repo_id: str, revision: str | None, filename: str) -> str:
    rev = quote(revision or "main", safe="")
    path = "/".join(quote(part, safe="").replace("..", "%2E%2E")
                    for part in filename.split("/"))
    repo = "/".join(quote(part, safe="").replace("..", "%2E%2E") for part in str(repo_id).split("/"))
    return f"{HF_BASE}/{repo}/resolve/{rev}/{path}"


def _norm_file(f: dict, repo_id=None, revision=None) -> dict:
    repo = f.get("repo_id") or f.get("repo") or repo_id
    rev = f.get("revision") or revision
    filename = f.get("filename") or f.get("path") or f.get("name")
    url = f.get("download_url") or f.get("url")
    if not url and repo and filename:
        url = hf_resolve_url(repo, rev, filename)
    return {"repo_id": repo, "revision": rev, "filename": filename,
            "size_bytes": f.get("size_bytes") or f.get("size"),
            "sha256": f.get("sha256"), "download_url": url}


def make_descriptor(source: str, *, display_name: str, catalogue_id=None,
                    repo_id=None, revision=None, quant=None, files=None,
                    download_url=None, size_bytes=None, params_total=None,
                    architecture=None, context_max=None,
                    context_recommended=None, licence=None, gated=False,
                    local_path=None, base_url=None, model_id=None,
                    runtime_kind=None, estimate=None, warnings=None,
                    metadata=None) -> dict:
    if source not in SOURCES:
        raise ValueError(f"unknown descriptor source {source!r}")
    norm_files = [_norm_file(f, repo_id, revision) for f in (files or [])]
    if size_bytes is None and norm_files and all(
            isinstance(f["size_bytes"], int) for f in norm_files):
        size_bytes = sum(f["size_bytes"] for f in norm_files)
    filenames = [f["filename"] for f in norm_files if f["filename"]]
    preset_seed = catalogue_id or model_id or display_name
    if quant and quant.lower() not in str(preset_seed).lower():
        preset_seed = f"{preset_seed}-{quant}"
    return {
        "descriptor_version": DESCRIPTOR_VERSION,
        "source": source,
        "display_name": display_name,
        "suggested_preset": slugify(preset_seed),
        "catalogue_id": catalogue_id,
        "repo_id": repo_id,
        "revision": revision,
        "quant": quant,
        "filename": filenames[0] if filenames else None,
        "filenames": filenames,
        "files": norm_files,
        "download_url": download_url,
        "size_bytes": size_bytes,
        "params_total": params_total,
        "architecture": architecture,
        "context_max": context_max,
        "context_recommended": context_recommended,
        "licence": licence,
        "gated": bool(gated or (licence or {}).get("gated")),
        "local_path": local_path,
        "base_url": base_url,
        "model_id": model_id,
        "runtime_kind": runtime_kind,
        "estimate": estimate,
        "warnings": list(warnings or []),
        "metadata": dict(metadata or {}),
    }


def validate_descriptor(d) -> list[str]:
    """Errors C should treat as fatal ([] = safe to deploy/connect)."""
    if not isinstance(d, dict):
        return ["descriptor is not an object"]
    errors = []
    if d.get("descriptor_version") != DESCRIPTOR_VERSION:
        errors.append(f"unsupported descriptor_version "
                      f"{d.get('descriptor_version')!r}")
    source = d.get("source")
    if source not in SOURCES:
        errors.append(f"unknown source {source!r}")
        return errors
    if not d.get("display_name"):
        errors.append("display_name missing")
    if source in ("catalogue", "hf"):
        if not d.get("files"):
            errors.append(f"{source} descriptor has no files")
        for f in d.get("files") or []:
            if not f.get("filename"):
                errors.append("file without filename")
            if not f.get("download_url"):
                errors.append(f"file {f.get('filename')!r} has no download_url")
        if source == "catalogue" and not d.get("catalogue_id"):
            errors.append("catalogue descriptor without catalogue_id")
        if source == "hf" and not d.get("repo_id"):
            errors.append("hf descriptor without repo_id")
    elif source == "url":
        url = d.get("download_url") or ""
        from urllib.parse import urlparse
        parsed = urlparse(url)
        if not (parsed.scheme == "https" and parsed.hostname) and not (
                parsed.scheme == "http" and parsed.hostname in
                ("127.0.0.1", "localhost", "::1")):
            errors.append("url descriptor needs an https download_url "
                          "(http only on loopback)")
        if parsed.username or parsed.password:
            errors.append("download_url must not embed credentials")
        if not str(d.get("filename") or "").lower().endswith(".gguf"):
            errors.append("url descriptor filename must end .gguf")
    elif source == "path":
        if not d.get("local_path"):
            errors.append("path descriptor without local_path")
    elif source == "existing":
        if not d.get("base_url"):
            errors.append("existing descriptor without base_url")
        if not d.get("model_id"):
            errors.append("existing descriptor without model_id")
    size = d.get("size_bytes")
    if size is not None and (not isinstance(size, int) or size <= 0):
        errors.append("size_bytes must be a positive int or null")
    return errors


# --------------------------------------------------------------------------
# constructors per source
# --------------------------------------------------------------------------

def from_catalogue(entry: dict, quant, estimate: dict | None = None) -> dict:
    """``quant`` is a catalogue quant dict or a quant name."""
    if isinstance(quant, str):
        match = [q for q in entry.get("quants") or []
                 if q.get("name") == quant]
        if not match:
            raise ValueError(f"catalogue entry {entry.get('id')} has no "
                             f"quant {quant!r}")
        quant = match[0]
    files = [dict(f) for f in quant.get("files") or []]
    repo_id = files[0].get("repo") if files else None
    revision = files[0].get("revision") if files else None
    ctx = entry.get("context") or {}
    warnings = list(entry.get("warnings") or [])
    if estimate:
        warnings += [w for w in estimate.get("warnings") or []
                     if w not in warnings]
    return make_descriptor(
        "catalogue",
        display_name=entry.get("display_name") or entry.get("id") or "?",
        catalogue_id=entry.get("id"), repo_id=repo_id, revision=revision,
        quant=quant.get("name"), files=files,
        params_total=entry.get("params_total"),
        architecture=(entry.get("architecture") or {}).get("attn_type"),
        context_max=ctx.get("native"),
        context_recommended=(estimate or {}).get("recommended_context")
        or ctx.get("recommended"),
        licence=entry.get("licence"), estimate=estimate, warnings=warnings,
        metadata={"family": entry.get("family"),
                  # Full arch dict so deployment can do exact KV maths.
                  "architecture": entry.get("architecture"),
                  "params_active": entry.get("params_active"),
                  "coding_tier": entry.get("coding_tier"),
                  "tool_calling": entry.get("tool_calling"),
                  "min_runtime": entry.get("min_runtime"),
                  "mmproj": quant.get("mmproj"),
                  "verified_at": entry.get("verified_at")})


def from_hf(repo: dict, quant_group: dict,
            estimate: dict | None = None) -> dict:
    """``repo`` is hf.parse_model() output; ``quant_group`` is one
    hf.group_gguf_files() entry."""
    repo_id = repo.get("repo_id") or repo.get("id")
    revision = quant_group.get("revision") or repo.get("sha")
    files = [{"repo_id": repo_id, "revision": revision,
              "filename": f["filename"], "size_bytes": f.get("size_bytes"),
              "sha256": f.get("sha256")}
             for f in quant_group.get("files") or []]
    warnings = []
    if repo.get("gated"):
        warnings.append("Gated repo: download needs a Hugging Face token "
                        "and licence acceptance on the repo page.")
    if not quant_group.get("complete", True):
        warnings.append("Split GGUF is missing shards in the repo listing; "
                        "download would be incomplete.")
    if estimate:
        warnings += list(estimate.get("warnings") or [])
    licence = None
    if repo.get("licence"):
        licence = {"name": repo["licence"], "url": None,
                   "gated": bool(repo.get("gated")),
                   "commercial_threshold": None}
    name = repo_id.split("/")[-1] if repo_id else "HF model"
    return make_descriptor(
        "hf", display_name=name, repo_id=repo_id, revision=revision,
        quant=quant_group.get("quant"), files=files,
        params_total=repo.get("params_total"),
        architecture=repo.get("architecture"),
        context_max=repo.get("context_max"),
        context_recommended=(estimate or {}).get("recommended_context"),
        licence=licence, gated=bool(repo.get("gated")), estimate=estimate,
        warnings=warnings,
        metadata={"author": repo.get("author"),
                  "downloads": repo.get("downloads"),
                  "likes": repo.get("likes"),
                  "last_modified": repo.get("last_modified"),
                  "pipeline_tag": repo.get("pipeline_tag"),
                  "tags": repo.get("tags") or [],
                  "split": bool(quant_group.get("split")),
                  "shard_count": quant_group.get("shard_count")})


def from_url(url: str, validation: dict) -> dict:
    filename = validation.get("filename") or Path(url.split("?")[0]).name
    return make_descriptor(
        "url", display_name=Path(filename).stem, quant=validation.get("quant"),
        files=[{"filename": filename,
                "size_bytes": validation.get("size_bytes"),
                "download_url": url}],
        download_url=url, size_bytes=validation.get("size_bytes"),
        warnings=list(validation.get("warnings") or []),
        metadata={"content_type": validation.get("content_type"),
                  "gguf_magic_checked": bool(validation.get("magic_checked"))})


def from_path(path: str, validation: dict) -> dict:
    gguf = validation.get("gguf") or {}
    files = [{"filename": Path(p).name, "size_bytes": s}
             for p, s in zip(validation.get("files") or [path],
                             validation.get("file_sizes") or
                             [validation.get("size_bytes")], strict=False)]
    return make_descriptor(
        "path", display_name=gguf.get("name") or Path(path).stem,
        quant=validation.get("quant"), files=files, local_path=str(path),
        size_bytes=validation.get("size_bytes"),
        architecture=gguf.get("architecture"),
        context_max=gguf.get("context_length"),
        warnings=list(validation.get("warnings") or []),
        metadata={"gguf": gguf})


def from_existing(base_url: str, model_id: str, kind: str | None = None,
                  warnings=None, metadata=None) -> dict:
    return make_descriptor(
        "existing", display_name=model_id, base_url=base_url,
        model_id=model_id, runtime_kind=kind, warnings=warnings,
        metadata=metadata)


__all__ = ["DESCRIPTOR_VERSION", "SOURCES", "make_descriptor",
           "validate_descriptor", "from_catalogue", "from_hf", "from_url",
           "from_path", "from_existing", "slugify", "hf_resolve_url"]
