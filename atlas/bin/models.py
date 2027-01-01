"""Atlas model discovery, ranking and caching layer.

Reusable abstraction over the upstream model catalogues: free providers,
keyless Kilo, the paid model makers, and local model servers.
Each provider has a parser, a discovery entry point, and ranking is
shared via `rank()` + `filter_relevant()`.

Public surface:
    Model          — dataclass holding a single model's metadata
    rank()         — rank models for coding/reasoning/agentic workloads
    filter_relevant() — drop embeddings/audio/speech/moderation/rerank
    openrouter_models()  — async, returns list[Model] for OpenRouter
    nvidia_models()      — async, returns list[Model] for NVIDIA
    kilo_models()        — async, returns list[Model] for Kilo (free-only)
    groq_models()        — async, returns list[Model] for Groq (free)
    dahl_models()        — async, Dahl trial/prepaid credits (paid)
    inferaft_models()    — async, Inferaft credits/plan (paid)
    PROVIDER_MENU  — list of ProviderMenu entries for the picker
"""
from __future__ import annotations

import json
import os
import threading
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
    provider: str                              # registered provider slug
    pricing: dict = field(default_factory=dict)   # raw pricing dict (strings → float)
    context_length: int = 0
    modalities: list[str] = field(default_factory=list)  # INPUT ["text"], ["text","image"], etc.
    output_modalities: list[str] = field(default_factory=list)  # OUTPUT; [] = unknown/legacy cache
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
        if isinstance(self.raw, dict) and self.raw.get("paid"):
            return False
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


# In-process memo for load_cached, keyed by the cache files' identity
# (mtime_ns + size of data and meta). The dashboard re-read and re-parsed
# the multi-MB catalogue JSON on every operator turn / picker open /
# attachment check; with the memo those are two stat() calls. TTL and
# require_full are still evaluated per call from the memoised meta, and
# any rewrite of either file changes the stamp and forces a re-read.
# Model is frozen; its dict/list fields are shared between calls and
# must be treated as read-only (every current caller only reads).
_LOAD_MEMO: dict[str, tuple[tuple, float, bool, list[Model]]] = {}
_LOAD_MEMO_LOCK = threading.Lock()


def _cache_stamp(path: Path, meta_path: Path) -> tuple | None:
    try:
        a, b = path.stat(), meta_path.stat()
    except OSError:
        return None
    return (a.st_mtime_ns, a.st_size, b.st_mtime_ns, b.st_size)


def load_cached(repo_root: Path, provider: str, ttl: int = CACHE_TTL_SECONDS,
                require_full: bool = False) -> list[Model] | None:
    path = _cache_path(repo_root, provider)
    meta_path = _cache_meta_path(repo_root, provider)
    stamp = _cache_stamp(path, meta_path)
    if stamp is None:
        return None
    with _LOAD_MEMO_LOCK:
        hit = _LOAD_MEMO.get(str(path))
    if hit is not None and hit[0] == stamp:
        _, fetched_at, full, models = hit
        if time.time() - fetched_at > ttl:
            return None
        if require_full and not full:
            return None
        return list(models)
    try:
        meta = json.loads(meta_path.read_text())
        fetched_at = meta.get("fetched_at", 0)
        if time.time() - fetched_at > ttl:
            return None
        # Older caches stored only the free-filtered list, so the
        # "all" catalogue could never show a paid model (swarm4).
        # A full-list request must refetch rather than trust them.
        if require_full and not meta.get("full"):
            return None
        models = [Model(**m) for m in json.loads(path.read_text())]
    except Exception:
        return None
    # Re-stat: only memoise when the files are still the ones we stamped,
    # so a concurrent save_cache cannot pin stale models to a fresh stamp.
    if _cache_stamp(path, meta_path) == stamp:
        with _LOAD_MEMO_LOCK:
            if len(_LOAD_MEMO) > 64:  # tmp roots in tests; providers are ~15
                _LOAD_MEMO.clear()
            _LOAD_MEMO[str(path)] = (stamp, fetched_at, bool(meta.get("full")),
                                     models)
    return list(models)


def save_cache(repo_root: Path, provider: str, models: list[Model]) -> None:
    cache_dir = repo_root / CACHE_DIR_NAME
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _cache_path(repo_root, provider)
    meta_path = _cache_meta_path(repo_root, provider)
    path.write_text(json.dumps([m.__dict__ for m in models], indent=2))
    meta_path.write_text(json.dumps(
        {"fetched_at": int(time.time()), "provider": provider, "full": True},
        indent=2))
    with _LOAD_MEMO_LOCK:
        _LOAD_MEMO.pop(str(path), None)


# ---------------------------------------------------------------------------
# Ranking + filtering
# ---------------------------------------------------------------------------

# Ranking: general-purpose chat first (the picker serves ordinary chat and
# coding agents), then coding/agentic strength, a small context bonus, and
# free/leaderboard signal only as tie-breakers. Reasoning ids are NOT
# rewarded here — reasoning-only models are filtered out below unless they
# also answer ordinary chat (conversational task + chat params).
_RANK_WEIGHTS = {
    "task_conversational": 100,
    "task_coding": 25,
    "task_agentic": 15,
    "context_length": 0.00002,    # 1M ctx ≈ +20, small tie-break only
    "free_bonus": 5,              # tie-breaker, never quality
    "score_hint": 10.0,           # leaderboard/popularity signal (tie-break)
    "reasoning_penalty": -30,     # reasoning-flavoured ids sort below plain chat
}


def rank(models: list[Model]) -> list[Model]:
    """Rank models for general chat / coding-agent workloads (best first)."""

    def score(m: Model) -> float:
        s = 0.0
        for t in m.tasks:
            s += _RANK_WEIGHTS.get(f"task_{t}", 0)
        if _is_reasoning_model(m):
            s += _RANK_WEIGHTS["reasoning_penalty"]
        s += m.context_length * _RANK_WEIGHTS["context_length"]
        if m.is_free:
            s += _RANK_WEIGHTS["free_bonus"]
        s += m.score_hint * _RANK_WEIGHTS["score_hint"]
        return s

    return sorted(models, key=score, reverse=True)


# ---------------------------------------------------------------------------
# Chat-usability classification (single source for every picker)
# ---------------------------------------------------------------------------

# Markers that a catalogue entry does not produce ordinary chat text:
#  - tool-constrained decoders (answer only with tool calls)
#  - classifier / decoder / detector / guard / safety / PII / entity-extraction
#    heads, translators, audio/video generators and detectors
#  - reasoning/decision-only heads (no chat generation surface)
# The catalogue marks these via description, supported_parameters, output
# modalities, or the id itself; _is_tool_only / _is_reasoning_model /
# _is_chat_usable read exactly those signals — no per-picker blocklists.
_TOOL_ONLY_MARKERS = (
    "never generates text",
    "only returns",
    "constrained decoding",
    "toolcall is a constrained",
    "requires a non-empty 'tools'",
)
_CLASSIFIER_MARKERS = (
    "classifier", "classification model", "detector", "guard model",
    "safety model", "content moderation", "pii", "named entity",
    "entity extraction", "gliner", "synthetic video", "ising",
    "calibration model", "translate-", "-translate", "translation model",
    "speech-to-text", "text-to-speech", "audio generation",
    "image generation", "video generation", "music generation",
    "audio generation model", "song generation", "decider", "topic control",
)
_DECISION_ONLY_MARKERS = (
    "decision-only", "decision only", "reasoning-only", "reasoning only",
    "only reasons", "does not answer", "no chat",
)


def _model_blob(m: Model) -> str:
    """Lowercased id+name+description blob used by the classifiers."""
    parts = [m.id, m.name, str(m.raw.get("description", "") if isinstance(m.raw, dict) else "")]
    return " ".join(p for p in parts if p).lower()


def _supported_params(m: Model) -> set[str]:
    if not isinstance(m.raw, dict):
        return set()
    raw = m.raw.get("supported_parameters") or []
    return {str(p).lower() for p in raw if isinstance(raw, (list, tuple))}


def _is_tool_only(m: Model) -> bool:
    """True when the model cannot answer plain chat (tool-choice only).

    Signals: catalogue text saying so, an id naming a toolcall model, or a
    supported-parameter surface with tool-calling but no generation knobs
    (no temperature/max_tokens/top_p) — the live-verified ScaleDown shape.
    """
    blob = _model_blob(m)
    if any(k in blob for k in _TOOL_ONLY_MARKERS):
        return True
    mid = m.id.lower()
    if "toolcall" in mid or "/tool" in mid:
        return True
    params = _supported_params(m)
    if params and "tools" in params and not (params & {"temperature", "max_tokens", "max_completion_tokens", "top_p"}):
        return True
    return False


def _is_reasoning_model(m: Model) -> bool:
    """True when the model is branded as a reasoning/decision model."""
    mid = m.id.lower()
    last = mid.split("/")[-1]
    if "reasoning" in last or last.endswith("-r1") or "-r1-" in last or "thinking" in last:
        return True
    blob = _model_blob(m)
    return any(k in blob for k in _DECISION_ONLY_MARKERS)


def _is_chat_usable(m: Model) -> bool:
    """True when *m* can serve an ordinary text conversation.

    Requires text output, excludes tool-only and classifier/detector-style
    heads (via id/description markers), and requires a chat generation
    surface: either a conversational task signal, a `tools`+sampling
    parameter surface (Kilo/OR entries), or — for minimal catalogues like
    NVIDIA's id-only rows — a plain instruct/chat id that also parses as a
    general chat model. Reasoning branding alone does not exclude a model
    that also answers chat (verified live); it only demotes it in rank().
    """
    if not m.modalities:
        return False
    if "text" not in m.modalities:
        return False
    # Input surface: pure non-chat heads (embeddings/rerank/moderation/
    # transcription) never chat. Audio/vision/file INPUT is fine — plenty
    # of general chat models (muse-ember, nemotron-omni) accept them.
    if {"embeddings", "rerank", "moderation", "transcription"} & set(m.modalities):
        return False
    # Output surface: must generate text, and text must be the primary
    # output. Audio/image/video-out rows (Lyria music, TTS, image gen)
    # are not chat models even when a text side-channel exists.
    if m.output_modalities and "text" not in m.output_modalities:
        return False
    if m.output_modalities and len(m.output_modalities) > 1 and "text" != m.output_modalities[0]:
        # Primary output is not text (e.g. text+audio music models).
        return False
    if _is_tool_only(m):
        return False
    blob = _model_blob(m)
    mid = m.id.lower()
    if any(k in blob for k in _CLASSIFIER_MARKERS):
        return False
    if any(k in mid for k in ("guard", "safety", "gliner", "detector", "decider", "translate", "ising", "nvclip", "clip", "cosmos", "pii")):
        return False
    if any(k in blob for k in _DECISION_ONLY_MARKERS):
        return False
    params = _supported_params(m)
    if "conversational" in m.tasks:
        return True
    if params & {"temperature", "max_tokens", "max_completion_tokens"}:
        return True
    # Minimal-catalogue rows (NVIDIA): plain instruct/chat ids only.
    last = mid.split("/")[-1]
    return any(k in last for k in ("instruct", "chat", "-it", "inst"))


def filter_relevant(models: list[Model]) -> list[Model]:
    """Keep only models usable for ordinary chat / coding-agent work.

    Drops embeddings/audio/speech/moderation/rerank/transcription by
    modality, tool-constrained decoders, classifier/guard/detector heads,
    and entries whose catalogue gives no text output or no chat surface.
    Vision-*input* chat models are kept (text output is what matters).
    """
    return [m for m in models if _is_chat_usable(m)]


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
    cached = load_cached(repo_root, "openrouter", ttl,
                         require_full=not free_only)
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
    models = rank(models)
    # Cache the FULL relevant list; free-filtering happens on read,
    # or "all" permanently equals "free" (swarm4).
    save_cache(repo_root, "openrouter", models)
    return _finalize_openrouter(models, free_only=free_only)


def _finalize_openrouter(models: list[Model], free_only: bool) -> list[Model]:
    if free_only:
        models = filter_free_only(models)
    return rank(models)


def _parse_openrouter(item: dict, score_hint: float = 0.0) -> Model:
    arch = item.get("architecture", {}) or {}
    # OpenRouter nests modalities inside architecture.input_modalities;
    # output_modalities is the generation surface (audio-out rows such as
    # Lyria music models must never look like text chat).
    modalities = list(arch.get("input_modalities", []) or [])
    output_modalities = list(arch.get("output_modalities", []) or [])
    if not modalities:
        # Fall back: parse from architecture.modality string ("text+image+file->text")
        mod_str = arch.get("modality", "")
        if mod_str:
            lhs = mod_str.split("->")[0]
            modalities = [m.strip() for m in lhs.split("+") if m.strip()]
    if not output_modalities and arch.get("modality"):
        rhs = str(arch["modality"]).split("->")[-1]
        output_modalities = [m.strip() for m in rhs.split("+") if m.strip()]

    return Model(
        id=item.get("id", ""),
        name=item.get("name", item.get("id", "")),
        provider="openrouter",
        pricing=item.get("pricing", {}) or {},
        context_length=int(item.get("context_length", 0) or 0),
        modalities=modalities,
        output_modalities=output_modalities,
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
    # Infer capabilities from the slug. NVIDIA serves chat LLMs plus
    # embedding/rerank/audio/video/detector/guard heads under one /models
    # list; filter_relevant() (via _is_chat_usable) keeps only chat rows.
    modalities: list[str] = []
    output_modalities: list[str] = []
    tasks: list[str] = []
    if "embed" in lower:
        modalities = ["embeddings"]
        output_modalities = ["embeddings"]
    elif "rerank" in lower:
        modalities = ["rerank"]
        output_modalities = ["rerank"]
    elif "asr" in lower or "parakeet" in lower or "canary" in lower or "whisper" in lower:
        modalities = ["audio"]
        output_modalities = ["text"]
    elif "tts" in lower or "speech" in lower:
        modalities = ["text"]
        output_modalities = ["speech"]
    elif "detect" in lower or "detector" in lower or "guard" in lower or "safety" in lower:
        modalities = ["text"]
        output_modalities = ["text"]
        tasks = []
    elif "vision" in lower or "vl" in lower.split("/")[-1] or "omni" in lower:
        modalities = ["text", "image"]
        output_modalities = ["text"]
    else:
        modalities = ["text"]
        output_modalities = ["text"]

    if output_modalities == ["text"] and modalities and "text" in modalities:
        if "coder" in lower or "code" in lower:
            tasks.append("coding")
        if "instruct" in lower or "chat" in lower or "-it" in lower:
            tasks.append("conversational")
        elif not _is_reasoning_model_name(lower):
            # Plain catalogue ids (llama-*, mistral-*, kimi-*, glm-*) are
            # general chat/instruct models even without the word in the id.
            tasks.append("conversational")
    return Model(
        id=mid,
        name=name,
        provider="nvidia",
        pricing={},
        context_length=0,
        modalities=modalities,
        output_modalities=output_modalities,
        tasks=tasks,
        architecture="",
        benchmarks={},
        score_hint=0.0,
        raw=item,
    )


def _is_reasoning_model_name(lower_id: str) -> bool:
    last = lower_id.split("/")[-1]
    return "reasoning" in last or "thinking" in last or last.endswith("-r1")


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
    cached = load_cached(repo_root, "kilo", ttl,
                         require_full=not free_only)
    if cached is not None:
        return _finalize_kilo(cached, free_only=free_only)

    try:
        rows = await _fetch_kilo_raw()
    except httpx.HTTPError:
        return []

    models = [_parse_kilo(row) for row in rows if row.get("id")]
    models = filter_relevant(models)
    models = rank(models)
    save_cache(repo_root, "kilo", models)  # full list; filter on read
    return _finalize_kilo(models, free_only=free_only)


def _finalize_kilo(models: list[Model], free_only: bool) -> list[Model]:
    if free_only:
        models = [m for m in models if _kilo_is_free(m.raw)]
    return rank(models)


def _parse_kilo(item: dict) -> Model:
    arch = item.get("architecture", {}) or {}
    modalities = list(arch.get("input_modalities", []) or [])
    output_modalities = list(arch.get("output_modalities", []) or [])
    if not modalities:
        mod_str = str(arch.get("modality", "") or "")
        if "->" in mod_str:
            lhs = mod_str.split("->")[0]
            modalities = [m.strip() for m in lhs.split("+") if m.strip()]
    if not output_modalities:
        mod_str = str(arch.get("modality", "") or "")
        if "->" in mod_str:
            rhs = mod_str.split("->")[-1]
            output_modalities = [m.strip() for m in rhs.split("+") if m.strip()]
    if not modalities:
        modalities = ["text"]
    pricing = dict(item.get("pricing", {}) or {})
    # Kilo reports pricing per-token in some entries; normalize to $0 for
    # free-tier rows so Model.is_free agrees with the catalogue flag.
    if _kilo_is_free(item):
        # Force, not setdefault: a priced ":free" row leaked into the
        # free tab showing a nonzero price (swarm4).
        pricing["prompt"] = "0"
        pricing["completion"] = "0"
    tasks = _infer_or_tasks(item)
    return Model(
        id=item.get("id", ""),
        name=item.get("name", item.get("id", "")),
        provider="kilo",
        pricing=pricing,
        context_length=int(item.get("context_length", 0) or 0),
        modalities=modalities,
        output_modalities=output_modalities,
        tasks=tasks,
        architecture=str(arch.get("modality", "") or ""),
        benchmarks={},
        score_hint=0.0,
        raw=item,
    )


# ---------------------------------------------------------------------------
# Dahl
# ---------------------------------------------------------------------------

DAHL_URL = "https://inference.dahl.global/v1"
_DAHL_CONTEXT = {
    "deepseek-ai/DeepSeek-V4-Flash-0731": 380_000,
    "zai-org/GLM-5.3-Flash": 390_000,
    "MiniMaxAI/MiniMax-M2.7": 180_000,
}


async def _fetch_dahl_raw() -> list[dict]:
    """Fetch Dahl models — public catalogue, no auth required."""
    async with httpx.AsyncClient(timeout=30.0) as c:
        r = await c.get(f"{DAHL_URL}/models")
        r.raise_for_status()
        return r.json().get("data", [])


async def dahl_models(repo_root: Path, ttl: int = CACHE_TTL_SECONDS,
                      free_only: bool = False) -> list[Model]:
    """Fetch Dahl's catalogue (trial/prepaid credits, paid tier).

    ``free_only=True`` returns []: Dahl is not permanent free, so it
    must never appear on a free-only surface or in Auto-Free.
    """
    cached = load_cached(repo_root, "dahl", ttl,
                         require_full=not free_only)
    if cached is not None:
        return _finalize_dahl(cached, free_only=free_only)
    try:
        rows = await _fetch_dahl_raw()
    except httpx.HTTPError:
        return []
    models = [_parse_dahl(row) for row in rows if row.get("id")]
    # Dahl's catalogue is only its three chat models; do not run the
    # generic relevance filter, which drops DeepSeek as reasoning-only.
    models = rank(models)
    save_cache(repo_root, "dahl", models)  # full list; filter on read
    return _finalize_dahl(models, free_only=free_only)


def _finalize_dahl(models: list[Model], free_only: bool) -> list[Model]:
    # Re-parse every row: caches written before the paid reclassify
    # carry $0 pricing and would still label Dahl models free.
    models = [_parse_dahl({"id": m.id, "context_length": m.context_length})
              for m in models]
    if free_only:
        models = [m for m in models if m.is_free]
    return rank(models)


def _parse_dahl(item: dict) -> Model:
    mid = str(item.get("id", ""))
    return Model(
        id=mid,
        name=mid.split("/", 1)[-1],
        provider="dahl",
        # Trial/prepaid credits, not permanent free: $0.02 per 1M
        # tokens prepaid (100M one-time signup grant allocated to
        # the key; free signup/guest keys expire after 7 days
        # without a request unless topped up).
        pricing={"prompt": "0.00000002", "completion": "0.00000002"},
        context_length=int(item.get("context_length") or _DAHL_CONTEXT.get(mid, 0)),
        modalities=["text"],
        output_modalities=["text"],
        tasks=sorted(set(_infer_or_tasks(item)) |
                     {"coding", "conversational", "reasoning"}),
        architecture="",
        benchmarks={},
        score_hint=0.0,
        raw={**item, "paid": True, "billing": "trial/prepaid credits",
             "prepaid_usd_per_1m_tokens": 0.02,
             "signup_grant_tokens": 100_000_000,
             "supported_parameters": ["tools", "tool_choice"]},
    )


# ---------------------------------------------------------------------------
# Groq (free, small limits)
# ---------------------------------------------------------------------------

GROQ_URL = "https://api.groq.com/openai/v1"
# Free-plan limits are per model and small (approx): a fast lane for
# short turns, not huge contexts. Preview models/limits may change.
GROQ_FREE_LIMITS = {"rpm": 10, "rpd": 100, "tpm": 8_000, "tpd": 200_000}
_GROQ_CATALOGUE = (
    ("openai/gpt-oss-120b", "GPT-OSS 120B", 131_072, 0.3),
    ("openai/gpt-oss-20b", "GPT-OSS 20B", 131_072, 0.2),
    ("qwen/qwen3.8-27b", "Qwen3.8 27B", 0, 0.1),
)


async def groq_models(repo_root: Path, ttl: int = CACHE_TTL_SECONDS,
                      free_only: bool = True) -> list[Model]:
    """Groq free catalogue for Atlas switching.

    Static verified list: the /models endpoint needs a key, and the
    free lane is these models under approx 10 RPM / 100 RPD / 8K TPM
    / 200K TPD per model. Small limits, not for huge contexts;
    preview models and limits may change. No key or network needed
    to list them (a key from console.groq.com/keys is needed to run).
    """
    return [Model(
        id=mid,
        name=name,
        provider="groq",
        pricing={"prompt": "0", "completion": "0"},
        context_length=ctx,
        modalities=["text"],
        output_modalities=["text"],
        tasks=["coding", "conversational", "reasoning"],
        architecture="",
        benchmarks={},
        score_hint=hint,
        raw={"id": mid, "free": True, "preview_may_change": True,
             "rate_limits": dict(GROQ_FREE_LIMITS),
             "supported_parameters": ["tools", "tool_choice"]},
    ) for mid, name, ctx, hint in _GROQ_CATALOGUE]


# ---------------------------------------------------------------------------
# Inferaft
# ---------------------------------------------------------------------------

async def inferaft_models(repo_root: Path, ttl: int = CACHE_TTL_SECONDS,
                          free_only: bool = False) -> list[Model]:
    """Inferaft catalogue for Atlas switching (credits/plan, paid).

    Credits or a plan are required: free daily text tokens ended
    2026-12-30, so usage runs on prepaid credits, a plan or a pass.
    ``free_only=True`` returns [] so Inferaft never appears on a
    free-only surface or in Auto-Free. Pricing is not published as a
    per-token catalogue price here, so it stays unknown, never $0.
    """
    if free_only:
        return []
    return [Model(
        id="deepseek-v4.1-flash",
        name="DeepSeek V4.1 Flash",
        provider="inferaft",
        pricing={},
        context_length=1_000_000,
        modalities=["text"],
        output_modalities=["text"],
        tasks=["coding", "conversational", "reasoning"],
        architecture="",
        benchmarks={},
        score_hint=0.0,
        raw={"id": "deepseek-v4.1-flash", "paid": True,
             "billing": "prepaid credits/plan/pass",
             "free_daily_text_tokens_ended": "2026-12-30",
             "supported_parameters": ["tools", "tool_choice"]},
    )]


# ---------------------------------------------------------------------------
# Paid model makers (generic OpenAI-style /models discovery)
# ---------------------------------------------------------------------------

def _paid_registry(repo_root: Path):
    import sys
    root = str(repo_root)
    if root not in sys.path:
        sys.path.insert(0, root)
    from proxy.providers import PAID_PROVIDER_NAMES, auth_headers, build_providers
    data_dir = os.environ.get("ATLAS_DATA_DIR") or str(repo_root / "data")
    return build_providers(data_dir), PAID_PROVIDER_NAMES, auth_headers


def _first_key(path: str) -> str:
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line.split("=", 1)[-1].strip() if "=" in line and not line.startswith(("sk-", "xai-")) else line
    except OSError:
        pass
    return ""


_NON_CHAT_MARKERS = ("embedding", "embed-", "whisper", "tts", "audio", "image",
                     "video", "moderation", "rerank", "transcribe", "speech")


def _parse_paid(item: dict, slug: str) -> Model | None:
    mid = str(item.get("id") or item.get("name") or "").strip()
    if mid.startswith("models/"):
        mid = mid.split("/", 1)[1]
    if not mid or any(x in mid.lower() for x in _NON_CHAT_MARKERS):
        return None
    ctx = 0
    for field in ("context_length", "context_window", "max_input_tokens",
                  "input_token_limit", "max_context_length"):
        try:
            ctx = int(item.get(field) or 0)
        except (TypeError, ValueError):
            ctx = 0
        if ctx:
            break
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    raw = dict(item)
    raw["paid"] = True
    return Model(
        id=mid, name=str(item.get("display_name") or item.get("name") or mid),
        provider=slug, pricing=pricing, context_length=ctx,
        modalities=["text", "image"] if slug in ("openai", "anthropic", "google", "xai", "moonshot", "alibaba") else ["text"],
        output_modalities=["text"],
        tasks=["coding", "conversational", "reasoning"],
        raw=raw)


async def paid_models(repo_root: Path, slug: str,
                      ttl: int = CACHE_TTL_SECONDS) -> list[Model]:
    """Paid catalogue via the maker's /models endpoint.

    Uses the first configured key for that provider only. With no key or
    on any fetch failure, returns the registry default as a single PAID
    entry so switching still works and never looks free.
    """
    if slug == "dahl":
        return await dahl_models(repo_root, ttl=ttl, free_only=False)
    if slug == "inferaft":
        return await inferaft_models(repo_root, ttl=ttl, free_only=False)
    providers, paid_names, auth_headers = _paid_registry(repo_root)
    if slug not in paid_names:
        return []
    cfg = providers[slug]
    cached = load_cached(repo_root, slug, ttl, require_full=True)
    if cached is not None:
        return rank(cached)
    models: list[Model] = []
    key = _first_key(cfg.key_file)
    if key:
        try:
            async with httpx.AsyncClient(timeout=30.0) as c:
                r = await c.get(cfg.models_url, headers=auth_headers(cfg, key))
                r.raise_for_status()
                payload = r.json()
            rows = payload.get("data") or payload.get("models") or []
            models = [m for row in rows if isinstance(row, dict)
                      for m in [_parse_paid(row, slug)] if m]
        except Exception:
            models = []
    if not models:
        models = [Model(id=cfg.default_model, name=cfg.default_model,
                        provider=slug, pricing={}, context_length=0,
                        modalities=["text"], output_modalities=["text"],
                        tasks=["coding", "conversational", "reasoning"],
                        raw={"id": cfg.default_model, "paid": True,
                             "fallback_default": True})]
    models = rank(models)
    save_cache(repo_root, slug, models)
    return models


# ---------------------------------------------------------------------------
# Local models — two sources (custom URL / Atlas-managed), plan §5.4
# ---------------------------------------------------------------------------

def _local_providers(repo_root: Path):
    """Import proxy.providers (single source of truth for local config)."""
    import sys
    root = str(repo_root)
    if root not in sys.path:
        sys.path.insert(0, root)
    from proxy import providers
    return providers


def _local_data_dir(repo_root: Path) -> str:
    import os
    return os.environ.get("ATLAS_DATA_DIR") or str(repo_root / "data")


def _warn_env_overrides(env_overrides: dict) -> None:
    """Save-time warning: env beats stored config, never rewritten."""
    if env_overrides:
        import sys
        names = ", ".join(sorted(env_overrides))
        print(f"warning: env override active ({names}) — saved local "
              "config will not take effect until the env var(s) are unset",
              file=sys.stderr)


def local_config(repo_root: Path) -> dict:
    """Full two-source config {active_source, custom, managed, resolved,
    env_overrides, ...} (plan §5.4)."""
    providers = _local_providers(repo_root)
    return providers.load_local_config(_local_data_dir(repo_root))


def local_settings(repo_root: Path) -> dict:
    """Resolved local settings {base_url, model, api_key} for the active
    source (env applied), plus active_source + env_overrides."""
    cfg = local_config(repo_root)
    return {**cfg["resolved"], "active_source": cfg["active_source"],
            "env_overrides": cfg["env_overrides"]}


def local_source_settings(repo_root: Path, source: str) -> dict:
    """Stored {base_url, model, api_key} for one slot, no env applied.
    Managed key is read from its api_key_ref file."""
    providers = _local_providers(repo_root)
    return providers.resolve_local_source(_local_data_dir(repo_root), source)


def save_local_settings(repo_root: Path, base_url: str, model: str,
                        api_key: str = "") -> dict:
    """Persist + activate the custom slot; managed slot preserved.
    Returns the flat saved custom dict."""
    providers = _local_providers(repo_root)
    saved = providers.save_local_config(_local_data_dir(repo_root),
                                        base_url, model, api_key)
    _warn_env_overrides(providers.local_env_overrides())
    return saved


def save_managed_local_settings(repo_root: Path, base_url: str, model: str,
                                api_key_ref: str = "api_keys.txt",
                                runtime_version: str = "", *,
                                activate: bool = False) -> dict:
    """Persist the managed slot; custom slot preserved. Activates only
    on explicit select (activate=True). Returns the full config."""
    providers = _local_providers(repo_root)
    cfg = providers.save_managed_local_config(
        _local_data_dir(repo_root), base_url, model, api_key_ref,
        runtime_version, activate=activate)
    _warn_env_overrides(cfg["env_overrides"])
    return cfg


def set_active_local_source(repo_root: Path, source: str) -> dict:
    """Switch active local source without touching either slot."""
    providers = _local_providers(repo_root)
    cfg = providers.set_active_local_source(_local_data_dir(repo_root), source)
    _warn_env_overrides(cfg["env_overrides"])
    return cfg


def _is_phantom_local_model(item: dict) -> bool:
    """llama-server router phantom entries (plan §4.5): the extra
    ``default`` preset with no model path. Only filter on positive
    evidence — plain OpenAI servers (Ollama etc.) list no path at all
    and must pass through."""
    if str(item.get("id") or "") == "default":
        return True
    for key in ("path", "model_path", "preset_path"):
        if key in item and not str(item.get(key) or "").strip():
            return True
    status = item.get("status")
    if isinstance(status, dict) and isinstance(status.get("args"), list):
        args = [str(a) for a in status["args"]]
        if args and not any(a in ("-m", "--model", "--model-url", "-mu")
                            or a.startswith("--model=") for a in args):
            return True
    return False


async def local_models(repo_root: Path, base_url: str | None = None,
                       api_key: str | None = None) -> list[Model]:
    """Discover models from the user's local server (GET {url}/v1/models).

    Raises on unreachable/error so callers can show "local endpoint
    unreachable at <url>" instead of a generic empty catalogue.
    """
    settings = local_settings(repo_root)
    normalize = _local_providers(repo_root).normalize_local_base_url
    base = normalize(base_url or settings["base_url"])
    key = settings["api_key"] if api_key is None else api_key
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    # trust_env=False: a local endpoint must never route via HTTP_PROXY
    async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
        resp = await client.get(f"{base}/models", headers=headers)
        resp.raise_for_status()
        payload = resp.json()
    items = payload.get("data") if isinstance(payload, dict) else []
    models = []
    for item in items or []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        if _is_phantom_local_model(item):
            continue
        mid = str(item["id"])
        ctx = 0
        for k in ("context_length", "max_model_len", "context_window"):
            try:
                ctx = int(item.get(k) or 0)
            except (TypeError, ValueError):
                ctx = 0
            if ctx:
                break
        models.append(Model(
            id=mid, name=mid.split("/")[-1], provider="local",
            pricing={"prompt": "0", "completion": "0"},
            context_length=ctx, modalities=["text"],
            output_modalities=["text"],
            tasks=["coding", "conversational", "reasoning"],
            raw=item))
    return models


# ---------------------------------------------------------------------------
# Provider menu
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderMenu:
    key: str           # registered provider slug
    label: str         # "OpenRouter"
    description: str
    requires_key: bool = True
    category: str = "free"             # free | no_api_key | paid | local
    behavior_profile: str = "openrouter"
    tier: str = "free"                 # free | no_api_key | paid | local


# Grouped for the pickers: FREE, NO API KEY, PAID (Dahl/Inferaft
# credits lanes first, then the model makers appended from registry
# specs), then LOCAL MODELS. Dahl/Inferaft/Groq follow the OpenRouter
# behavior profile, not NVIDIA's strict compat path.
PROVIDER_MENU = [
    ProviderMenu("openrouter", "OpenRouter",
                 "50 requests per day, per API key.", requires_key=True,
                 category="free", tier="free"),
    ProviderMenu("nvidia", "NVIDIA",
                 "Generous free usage and capable models, but slower "
                 "response times.", requires_key=True,
                 category="free", tier="free", behavior_profile="nvidia"),
    ProviderMenu("groq", "Groq",
                 "Free, small limits (approx 10 RPM / 100 RPD / 8K TPM "
                 "/ 200K TPD per model): not for huge contexts, preview "
                 "may change. Key: console.groq.com/keys.",
                 requires_key=True, category="free", tier="free",
                 behavior_profile="openrouter"),
    ProviderMenu("kilo", "Kilo",
                 "200 requests per hour, per IP.", requires_key=False,
                 category="no_api_key", tier="no_api_key",
                 behavior_profile="kilo"),
    ProviderMenu("dahl", "Dahl",
                 "Trial/prepaid credits, not permanent free: $0.02/1M "
                 "prepaid, 100M one-time signup grant on the key, free "
                 "signup/guest keys expire after 7 idle days unless "
                 "topped up. Decentralised operators, paid priority.",
                 requires_key=True, category="paid", tier="paid",
                 behavior_profile="openrouter"),
    ProviderMenu("inferaft", "Inferaft",
                 "Credits or plan required: free daily text tokens "
                 "ended 2026-12-30; prepaid credits/plan/pass.",
                 requires_key=True, category="paid", tier="paid",
                 behavior_profile="openrouter"),
]

# Paid makers are generated from the registry specs so menu, wizard and
# dashboard can never drift from the proxy's provider table.
try:
    from proxy.providers import PAID_PROVIDER_SPECS as _PAID_SPECS
except Exception:  # models.py imported without repo root on sys.path
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from proxy.providers import PAID_PROVIDER_SPECS as _PAID_SPECS

PROVIDER_MENU.extend(
    ProviderMenu(spec["name"], spec["display_name"], spec["description"],
                 requires_key=True, category="paid", tier="paid",
                 behavior_profile="paid")
    for spec in _PAID_SPECS)
# Every paid-tier slug: the credits lanes plus the model makers.
# Callers use this for PAID labelling and to never free-filter a
# paid catalogue; paid_models() delegates Dahl/Inferaft to their own
# catalogue functions.
CREDIT_PROVIDER_KEYS = ("dahl", "inferaft")
PAID_PROVIDER_KEYS = CREDIT_PROVIDER_KEYS + tuple(
    spec["name"] for spec in _PAID_SPECS)
PROVIDER_MENU.append(
    ProviderMenu("local", "Local model",
                 "Your own server (llama.cpp/Ollama/LM Studio/vLLM) — give Atlas its URL",
                 requires_key=False, category="local", tier="local",
                 behavior_profile="openrouter"))
