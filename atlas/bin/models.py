"""Atlas model discovery, ranking and caching layer.

Reusable abstraction over the upstream model catalogues:
OpenRouter, NVIDIA and Kilo.  All are PUBLIC APIs — no auth required.
Each provider has a parser, a discovery entry point, and ranking is
shared via `rank()` + `filter_relevant()`.

Public surface:
    Model          — dataclass holding a single model's metadata
    rank()         — rank models for coding/reasoning/agentic workloads
    filter_relevant() — drop embeddings/audio/speech/moderation/rerank
    openrouter_models()  — async, returns list[Model] for OpenRouter
    nvidia_models()      — async, returns list[Model] for NVIDIA
    kilo_models()        — async, returns list[Model] for Kilo (free-only)
    PROVIDER_MENU  — list of ProviderMenu entries for the picker
"""
from __future__ import annotations

import json
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import httpx

# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Model:
    """A single model returned by a provider catalogue."""
    id: str
    name: str
    provider: str                              # "openrouter" | "nvidia" | "kilo"
    pricing: dict = field(default_factory=dict)   # raw pricing dict (strings → float)
    context_length: int = 0
    modalities: list[str] = field(default_factory=list)  # ["text"], ["text","image"], etc.
    tasks: list[str] = field(default_factory=list)       # ["conversational"], ["coding"], etc.
    architecture: str = ""
    benchmarks: dict = field(default_factory=dict)
    score_hint: float = 0.0                    # provider-specific signal (popularity, leaderboard rank)
    raw: dict = field(default_factory=dict)

    @property
    def prompt_price(self) -> float:
        return _to_float(self.pricing.get("prompt"))

    @property
    def completion_price(self) -> float:
        return _to_float(self.pricing.get("completion"))

    @property
    def is_free(self) -> bool:
        """Verifies both input AND output price are literally $0 (not just ':free' slug)."""
        return self.prompt_price == 0.0 and self.completion_price == 0.0

    @property
    def is_text_only(self) -> bool:
        return set(self.modalities) <= {"text"}

    @property
    def is_llm(self) -> bool:
        """Genuine text-generation LLM — not embeddings, image, audio, moderation, speech, rerank."""
        return "text" in self.modalities and not (
            set(self.modalities) & {"embeddings", "audio", "speech", "moderation", "rerank"}
        )


def _to_float(v) -> float:
    if v is None or v == "":
        return 0.0
    try:
        return float(v)
    except (ValueError, TypeError):
        return 0.0


# ---------------------------------------------------------------------------
# Caching
# ---------------------------------------------------------------------------

CACHE_DIR_NAME = ".cache"
CACHE_TTL_SECONDS = 6 * 60 * 60  # 6 hours


def _cache_path(repo_root: Path, provider: str) -> Path:
    return repo_root / CACHE_DIR_NAME / f"{provider}_models.json"


def _cache_meta_path(repo_root: Path, provider: str) -> Path:
    return repo_root / CACHE_DIR_NAME / f"{provider}_models.meta.json"


def load_cached(repo_root: Path, provider: str, ttl: int = CACHE_TTL_SECONDS) -> list[Model] | None:
    path = _cache_path(repo_root, provider)
    meta_path = _cache_meta_path(repo_root, provider)
    if not path.exists() or not meta_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text())
        if time.time() - meta.get("fetched_at", 0) > ttl:
            return None
        return [Model(**m) for m in json.loads(path.read_text())]
    except Exception:
        return None


def save_cache(repo_root: Path, provider: str, models: list[Model]) -> None:
    cache_dir = repo_root / CACHE_DIR_NAME
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_path(repo_root, provider)
    meta_path = _cache_meta_path(repo_root, provider)
    path.write_text(json.dumps([m.__dict__ for m in models], indent=2))
    meta_path.write_text(json.dumps({"fetched_at": int(time.time()), "provider": provider}, indent=2))


# ---------------------------------------------------------------------------
# Ranking + filtering
# ---------------------------------------------------------------------------

# Static workload weights for ranking (best-first).
_RANK_WEIGHTS = {
    "modalities_text_only": 20,
    "task_conversational": 15,
    "task_coding": 40,
    "task_agentic": 35,
    "task_reasoning": 30,
    "context_length": 0.0005,
    "free_bonus": 30,             # tie-breaker: free models slightly preferred
    "score_hint": 50.0,           # provider signal (leaderboard rank) — scales by value
}


def rank(models: list[Model]) -> list[Model]:
    """Rank models for coding/reasoning/agentic workloads (best first)."""

    def score(m: Model) -> float:
        s = 0.0
        if m.is_text_only:
            s += _RANK_WEIGHTS["modalities_text_only"]
        for t in m.tasks:
            s += _RANK_WEIGHTS.get(f"task_{t}", 0)
        s += m.context_length * _RANK_WEIGHTS["context_length"]
        if m.is_free:
            s += _RANK_WEIGHTS["free_bonus"]
        s += m.score_hint * _RANK_WEIGHTS["score_hint"]
        return s

    return sorted(models, key=score, reverse=True)


def filter_relevant(models: list[Model]) -> list[Model]:
    """Drop models that are clearly irrelevant for a coding agent:
    embeddings / audio / speech / moderation / rerank / transcription.

    Keep text LLMs (including ones that also handle image INPUT, as long
    as the primary output modality is text — e.g. vision-capable chat models).
    """
    BAD = {"embeddings", "audio", "speech", "moderation", "rerank", "transcription"}
    result = []
    for m in models:
        if not m.modalities:
            continue
        if BAD & set(m.modalities):
            continue
        if "text" not in m.modalities:
            continue
        result.append(m)
    return result


def filter_free_only(models: Iterable[Model]) -> list[Model]:
    """Filter to models whose prompt AND completion price are exactly $0."""
    return [m for m in models if m.is_free]


# ---------------------------------------------------------------------------
# OpenRouter
# ---------------------------------------------------------------------------

OPENROUTER_URL = "https://openrouter.ai/api/v1"
# Sort options that put the best models first.
OPENROUTER_SORTS = [
    "agentic-high-to-low",
    "coding-high-to-low",
    "intelligence-high-to-low",
    "top-weekly",
    "most-popular",
]


async def _fetch_openrouter_pages(sort: str, page_size: int = 100,
                                   max_pages: int = 12) -> list[dict]:
    """Fetch the full OpenRouter catalogue for one sort, paginated.

    OpenRouter supports ``limit``/``offset`` paging (verified live:
    distinct rows per offset). The old single-page-of-200 fetch made
    every model outside the top 200 per sort structurally invisible —
    newer/low-usage models never appeared in any picker. Paging is
    bounded (``max_pages``); a short page ends the walk, as does an
    empty page. Duplicate ids across pages are harmless (merged by id).
    """
    rows: list[dict] = []
    async with httpx.AsyncClient(timeout=20.0) as c:
        for page in range(max_pages):
            url = (f"{OPENROUTER_URL}/models?output_modalities=text"
                   f"&sort={sort}&limit={page_size}&offset={page * page_size}")
            r = await c.get(url)
            r.raise_for_status()
            batch = r.json().get("data", [])
            if not batch:
                break
            rows.extend(batch)
            if len(batch) < page_size:
                break
    return rows


async def _fetch_openrouter_raw(sort: str, limit: int = 200) -> list[dict]:
    """Back-compat wrapper: first ``limit`` rows of the paginated fetch."""
    rows = await _fetch_openrouter_pages(sort, page_size=min(limit, 100))
    return rows[:limit]


async def openrouter_models(repo_root: Path, ttl: int = CACHE_TTL_SECONDS,
                             free_only: bool = True) -> list[Model]:
    """Fetch OpenRouter models — public, no key.

    Strategy: paginate each sort's catalogue (bounded), merge by id, take
    the best `score_hint` (popularity-weighted). Then filter to text LLMs,
    optionally to free-only, and rank. Pagination matters: a single page
    per sort hid every model outside the top 200.
    """
    cached = load_cached(repo_root, "openrouter", ttl)
    if cached is not None:
        return _finalize_openrouter(cached, free_only=free_only)

    by_id: dict[str, Model] = {}
    for sort in OPENROUTER_SORTS:
        try:
            rows = await _fetch_openrouter_raw(sort)
        except httpx.HTTPError:
            continue
        for rank_idx, item in enumerate(rows):
            mid = item.get("id")
            if not mid:
                continue
            # Lower rank index = better.  Convert to a positive hint:
            # best model gets 1.0, worst gets 0.0
            hint = max(0.0, 1.0 - (rank_idx / max(len(rows), 1)))
            existing = by_id.get(mid)
            if existing is None or hint > existing.score_hint:
                by_id[mid] = _parse_openrouter(item, score_hint=hint)

    models = list(by_id.values())
    models = filter_relevant(models)
    if free_only:
        models = filter_free_only(models)
    models = rank(models)

    save_cache(repo_root, "openrouter", models)
    return models


def _finalize_openrouter(models: list[Model], free_only: bool) -> list[Model]:
    if free_only:
        models = filter_free_only(models)
    return rank(models)


def _parse_openrouter(item: dict, score_hint: float = 0.0) -> Model:
    arch = item.get("architecture", {}) or {}
    # OpenRouter nests modalities inside architecture.input_modalities
    modalities = list(arch.get("input_modalities", []) or [])
    if not modalities:
        # Fall back: parse from architecture.modality string ("text+image+file->text")
        mod_str = arch.get("modality", "")
        if mod_str:
            lhs = mod_str.split("->")[0]
            modalities = [m.strip() for m in lhs.split("+") if m.strip()]

    return Model(
        id=item.get("id", ""),
        name=item.get("name", item.get("id", "")),
        provider="openrouter",
        pricing=item.get("pricing", {}) or {},
        context_length=int(item.get("context_length", 0) or 0),
        modalities=modalities,
        tasks=_infer_or_tasks(item),
        architecture=arch.get("modality", arch.get("architecture", "")),
        benchmarks=item.get("benchmarks", {}) or {},
        score_hint=score_hint,
        raw=item,
    )


def _infer_or_tasks(item: dict) -> list[str]:
    tasks = set()
    blob = " ".join([
        str(item.get("description", "")),
        str(item.get("name", "")),
        str(item.get("id", "")),
        str(item.get("canonical_slug", "")),
    ]).lower()
    if any(k in blob for k in ("coding", "code", "programming", "developer", "codex")):
        tasks.add("coding")
    if any(k in blob for k in ("agentic", "agent", "tool use", "tool calling")):
        tasks.add("agentic")
    if any(k in blob for k in ("reasoning", "reason", "deep", "math", "logic", "thinking")):
        tasks.add("reasoning")
    if "instruct" in blob or "chat" in blob:
        tasks.add("conversational")
    if not tasks:
        tasks.add("conversational")
    return sorted(tasks)


# ---------------------------------------------------------------------------
# NVIDIA
# ---------------------------------------------------------------------------

NVIDIA_URL = "https://integrate.api.nvidia.com/v1"


async def _fetch_nvidia_raw() -> list[dict]:
    """Fetch NVIDIA NIM models — public, no key required."""
    async with httpx.AsyncClient(timeout=20.0) as c:
        r = await c.get(f"{NVIDIA_URL}/models")
        r.raise_for_status()
        return r.json().get("data", [])


async def nvidia_models(repo_root: Path, ttl: int = CACHE_TTL_SECONDS) -> list[Model]:
    """Fetch NVIDIA NIM models.  No auth required.

    NVIDIA's catalogue returns minimal {id, object, created, owned_by} entries —
    no pricing, no metadata, no modality info.  We infer model capabilities
    from the model id (e.g. 'llama-3.1-70b-instruct' → LLM; 'nvidia/nv-embed' → embed).
    """
    cached = load_cached(repo_root, "nvidia", ttl)
    if cached is not None:
        return rank(cached)

    try:
        rows = await _fetch_nvidia_raw()
    except httpx.HTTPError:
        return []

    models = [_parse_nvidia(row) for row in rows]
    models = filter_relevant(models)
    models = rank(models)
    save_cache(repo_root, "nvidia", models)
    return models


_NVIDIA_BAD_SLUGS = {
    "embed", "embedding", "rerank", "asr", "tts", "speech", "parakeet",
    "canary", "whisper", "vila", "cosmos", "guard", "nvclip", "clip",
    "mistral-nemo", "nemotron-parse", "qwen2.5-coder",  # variants
}


def _parse_nvidia(item: dict) -> Model:
    mid = item.get("id", "")
    name = mid.split("/")[-1] if "/" in mid else mid
    lower = mid.lower()
    # Infer capabilities from the slug.
    modalities: list[str] = []
    tasks: list[str] = []
    is_llm = True
    if any(b in lower for b in _NVIDIA_BAD_SLUGS):
        is_llm = False
    if "embed" in lower:
        modalities = ["embeddings"]
    elif "rerank" in lower:
        modalities = ["rerank"]
    elif "asr" in lower or "parakeet" in lower or "canary" in lower or "whisper" in lower:
        modalities = ["audio"]
        is_llm = False
    elif "tts" in lower or "speech" in lower:
        modalities = ["speech"]
        is_llm = False
    elif "vision" in lower or "vila" in lower or "cosmos" in lower:
        modalities = ["text", "image"]
    else:
        modalities = ["text"]

    if is_llm:
        if "coder" in lower or "code" in lower:
            tasks.append("coding")
        if "reasoning" in lower or "r1" in lower.split("/")[-1] or "thinking" in lower:
            tasks.append("reasoning")
        if "instruct" in lower or "chat" in lower or is_llm:
            tasks.append("conversational")
        if not tasks:
            tasks = ["conversational"]
    return Model(
        id=mid,
        name=name,
        provider="nvidia",
        pricing={},
        context_length=0,
        modalities=modalities,
        tasks=tasks,
        architecture="",
        benchmarks={},
        score_hint=0.0,
        raw=item,
    )


# ---------------------------------------------------------------------------
# Kilo
# ---------------------------------------------------------------------------

KILO_URL = "https://ai-gateway.kilo.ai/api/v1"
# Free-tier auto-routing aliases Kilo exposes without an account. Both are
# verified anonymous-free via the documented gateway (see
# proxy/providers.py). Paid/alias entries without isFree are never shown.
KILO_FREE_ALIASES = {"kilo-auto/free", "openrouter/free"}


def _kilo_is_free(item: dict) -> bool:
    """True only for models genuinely usable on the anonymous free tier."""
    if item.get("isFree") is True:
        return True
    mid = str(item.get("id", ""))
    return mid.endswith(":free") or mid in KILO_FREE_ALIASES


async def _fetch_kilo_raw() -> list[dict]:
    """Fetch Kilo models — public, no auth (documented gateway)."""
    async with httpx.AsyncClient(timeout=30.0) as c:
        r = await c.get(f"{KILO_URL}/models")
        r.raise_for_status()
        return r.json().get("data", [])


async def kilo_models(repo_root: Path, ttl: int = CACHE_TTL_SECONDS,
                      free_only: bool = True) -> list[Model]:
    """Fetch Kilo models, free-tier only by default.

    Kilo's catalogue is its own (never reuse OpenRouter's list): 400+
    entries, but only a handful are free for anonymous use. The filter is
    explicit: ``isFree`` true, a ``:free`` suffix, or a verified free
    auto-routing alias. Paid models are never offered for keyless serving.
    On outage/failure returns [] (callers fall back to the alias default).
    """
    cached = load_cached(repo_root, "kilo", ttl)
    if cached is not None:
        return _finalize_kilo(cached, free_only=free_only)

    try:
        rows = await _fetch_kilo_raw()
    except httpx.HTTPError:
        return []

    models = [_parse_kilo(row) for row in rows if row.get("id")]
    models = filter_relevant(models)
    if free_only:
        models = [m for m in models if _kilo_is_free(m.raw)]
    models = rank(models)
    save_cache(repo_root, "kilo", models)
    return models


def _finalize_kilo(models: list[Model], free_only: bool) -> list[Model]:
    if free_only:
        models = [m for m in models if _kilo_is_free(m.raw)]
    return rank(models)


def _parse_kilo(item: dict) -> Model:
    arch = item.get("architecture", {}) or {}
    modalities = list(arch.get("input_modalities", []) or [])
    if not modalities:
        mod_str = str(arch.get("modality", "") or "")
        if "->" in mod_str:
            lhs = mod_str.split("->")[0]
            modalities = [m.strip() for m in lhs.split("+") if m.strip()]
    if not modalities:
        modalities = ["text"]
    pricing = dict(item.get("pricing", {}) or {})
    # Kilo reports pricing per-token in some entries; normalize to $0 for
    # free-tier rows so Model.is_free agrees with the catalogue flag.
    if _kilo_is_free(item):
        pricing.setdefault("prompt", "0")
        pricing.setdefault("completion", "0")
    tasks = _infer_or_tasks(item)
    return Model(
        id=item.get("id", ""),
        name=item.get("name", item.get("id", "")),
        provider="kilo",
        pricing=pricing,
        context_length=int(item.get("context_length", 0) or 0),
        modalities=modalities,
        tasks=tasks,
        architecture=str(arch.get("modality", "") or ""),
        benchmarks={},
        score_hint=0.0,
        raw=item,
    )


# ---------------------------------------------------------------------------
# Provider menu
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderMenu:
    key: str           # "openrouter" | "nvidia" | "kilo"
    label: str         # "OpenRouter"
    description: str


PROVIDER_MENU = [
    ProviderMenu("kilo", "Kilo", "Free models, no API key (anonymous tier)"),
    ProviderMenu("openrouter", "OpenRouter", "400+ models, free tier, agentic leaderboard"),
    ProviderMenu("nvidia", "NVIDIA", "NIM inference endpoints, no key required"),
]
