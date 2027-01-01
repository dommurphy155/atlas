"""Configuration constants for the Atlas proxy — all env-overridable.

Logging is initialised in ``logger.py`` on import.  Use
``from .logger import get_logger, log`` in other modules instead of
``logging.getLogger()``.

Quick reference (env vars):
    Default model (OR)          ATLAS_OPENROUTER_MODEL
    Default model (NV)          ATLAS_NV_MODEL
    Force default (global)      FORCE_DEFAULT_MODEL=0|1
    Force default (per)         FORCE_DEFAULT_MODEL_OR / _NV
    Listen host / port          LISTEN_HOST / LISTEN_PORT
    Key file overrides          ATLAS_OPENROUTER_KEYS_FILE / ATLAS_NV_KEYS_FILE
    Runtime config file         data/proxy_data/runtime_provider.json
    System prompt override      data/proxy_data/prompt_override.txt
"""

from __future__ import annotations

import os
from pathlib import Path

from .logger import get_logger, log
from .providers import (PAID_PROVIDER_NAMES, ProviderConfig, build_providers,
                        normalize_provider)


# ---------------------------------------------------------------------------
# Env helpers
# ---------------------------------------------------------------------------
def _env(key: str, default: str) -> str:
    """Read a string env var, falling back to *default*."""
    return os.environ.get(key, default)


def _env_bool(key: str, default: bool) -> bool:
    """Read a boolean env var (1/true/yes/on → True)."""
    v = os.environ.get(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_float(key: str, default: float) -> float:
    v = os.environ.get(key)
    return float(v) if v is not None else default


def _env_int(key: str, default: int) -> int:
    v = os.environ.get(key)
    return int(v) if v is not None else default


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_root_dir: Path = Path(__file__).resolve().parent.parent

# Data directory. The npm distribution keeps user data outside the immutable
# install tree (~/.atlas/data) and passes it in via ATLAS_DATA_DIR; a GitHub
# install leaves the variable unset and keeps the in-repo data/ directory.
DATA_DIR: str = _env("ATLAS_DATA_DIR", str(_root_dir / "data"))

# Runtime files written by the Atlas CLI (``atlas restart --nvidia``)
RUNTIME_DIR: str = str(Path(DATA_DIR) / "proxy_data")
RUNTIME_PROVIDER_FILE: str = str(Path(DATA_DIR) / "proxy_data" / "runtime_provider.json")

# System prompt override hot-reload target
SYSTEM_PROMPT_OVERRIDE_FILE: str = _env(
    "SYSTEM_PROMPT_OVERRIDE_FILE",
    str(Path(DATA_DIR) / "proxy_data" / "prompt_override.txt"),
)

# Key file locations (paths verified by tests)
KEY_FILE: str = _env(
    "ATLAS_OPENROUTER_KEYS_FILE",
    _env("KEY_FILE", str(Path(DATA_DIR) / "openrouter_data" / "openroute_keys.txt")),
)
FALLBACK_KEY_FILE: str = _env(
    "FALLBACK_KEY_FILE",
    str(Path(DATA_DIR) / "openrouter_data" / "openroute_keys.txt"),
)

# ---------------------------------------------------------------------------
# Provider registry — defined in providers.py, built here from DATA_DIR
# ---------------------------------------------------------------------------
# The registry itself (ProviderConfig rows for every supported provider)
# lives in proxy/providers.py so adding a provider is one row. config.py
# builds it once from the canonical DATA_DIR and re-exports the public
# names below — existing importers keep working unchanged.
_PROVIDERS_BUILT: dict[str, ProviderConfig] = build_providers(DATA_DIR)
PROVIDERS: dict[str, ProviderConfig] = _PROVIDERS_BUILT

OPENROUTER_CONFIG: ProviderConfig = PROVIDERS["openrouter"]
NVIDIA_CONFIG: ProviderConfig = PROVIDERS["nvidia"]
GROQ_CONFIG: ProviderConfig = PROVIDERS["groq"]
KILO_CONFIG: ProviderConfig = PROVIDERS["kilo"]
DAHL_CONFIG: ProviderConfig = PROVIDERS["dahl"]
INFERAFT_CONFIG: ProviderConfig = PROVIDERS["inferaft"]
LOCAL_CONFIG: ProviderConfig = PROVIDERS["local"]

# Back-compat globals (other modules/tests read these directly).
OPENROUTER_BASE_URL: str = OPENROUTER_CONFIG.base_url
OPENROUTER_CHAT: str = OPENROUTER_CONFIG.chat_url
OPENROUTER_MESSAGES: str = OPENROUTER_CONFIG.messages_url
OPENROUTER_MODELS: str = OPENROUTER_CONFIG.models_url
NV_BASE_URL: str = NVIDIA_CONFIG.base_url
NV_KEY_PREFIX: str = NVIDIA_CONFIG.key_prefix
NV_KEY_FILE: str = NVIDIA_CONFIG.key_file
NV_DEAD_KEYS_FILE: str = _env(
    "ATLAS_NV_DEAD_KEYS_FILE", str(Path(DATA_DIR) / "nvda_data" / "dead_keys.txt")
)
NV_DEFAULT_MODEL: str = NVIDIA_CONFIG.default_model
GROQ_BASE_URL: str = GROQ_CONFIG.base_url
GROQ_KEY_FILE: str = GROQ_CONFIG.key_file
GROQ_DEAD_KEYS_FILE: str = _env(
    "ATLAS_GROQ_DEAD_KEYS_FILE", str(Path(DATA_DIR) / "groq_data" / "dead_keys.txt")
)
GROQ_DEFAULT_MODEL: str = GROQ_CONFIG.default_model
KILO_BASE_URL: str = KILO_CONFIG.base_url
KILO_DEFAULT_MODEL: str = KILO_CONFIG.default_model
DAHL_BASE_URL: str = DAHL_CONFIG.base_url
DAHL_KEY_FILE: str = DAHL_CONFIG.key_file
DAHL_DEAD_KEYS_FILE: str = _env(
    "ATLAS_DAHL_DEAD_KEYS_FILE", str(Path(DATA_DIR) / "dahl_data" / "dead_keys.txt")
)
DAHL_DEFAULT_MODEL: str = DAHL_CONFIG.default_model
INFERAFT_BASE_URL: str = INFERAFT_CONFIG.base_url
INFERAFT_KEY_FILE: str = INFERAFT_CONFIG.key_file
INFERAFT_DEAD_KEYS_FILE: str = _env(
    "ATLAS_INFERAFT_DEAD_KEYS_FILE", str(Path(DATA_DIR) / "inferaft_data" / "dead_keys.txt")
)
INFERAFT_DEFAULT_MODEL: str = INFERAFT_CONFIG.default_model
PAID_CONFIGS: dict[str, ProviderConfig] = {
    name: PROVIDERS[name] for name in PAID_PROVIDER_NAMES}
DEAD_KEYS_FILES: dict[str, str] = {
    name: _env(f"ATLAS_{name.upper()}_DEAD_KEYS_FILE",
               str(Path(DATA_DIR) / f"{name}_data" / "dead_keys.txt"))
    for name in PROVIDERS}
DEAD_KEYS_FILES.update({
    "nvidia": NV_DEAD_KEYS_FILE, "groq": GROQ_DEAD_KEYS_FILE,
    "dahl": DAHL_DEAD_KEYS_FILE, "inferaft": INFERAFT_DEAD_KEYS_FILE})
LOCAL_BASE_URL: str = LOCAL_CONFIG.base_url
LOCAL_DEFAULT_MODEL: str = LOCAL_CONFIG.default_model


# ---------------------------------------------------------------------------
# Provider selection — runtime config file written by the Atlas CLI
# ---------------------------------------------------------------------------
# atlas restart                     → OpenRouter (default)
# atlas restart --nvidia            → NVIDIA
# atlas restart --nvidia <M>        → NVIDIA (model <M>)
def _load_runtime_provider() -> str:
    """Read provider from runtime config file (written by the Atlas CLI).

    Returns a registered provider name.
    Falls back to ``ATLAS_PROVIDER`` env var, then ``openrouter``.
    """
    try:
        import json as _json
        from pathlib import Path as _Path
        p = _Path(RUNTIME_PROVIDER_FILE)
        if p.is_file():
            data = _json.loads(p.read_text(encoding="utf-8"))
            provider = normalize_provider(str(data.get("provider", "")))
            if provider in PROVIDERS:
                return provider
            if provider:
                log.warning(
                    "Unknown provider %r in %s — ignoring, falling back "
                    "to env/default", provider, RUNTIME_PROVIDER_FILE)
    except Exception as e:
        log.warning("Failed to load runtime provider from %s: %s", RUNTIME_PROVIDER_FILE, e)
    env_provider = normalize_provider(_env("ATLAS_PROVIDER", "openrouter"))
    if env_provider in PROVIDERS:
        return env_provider
    if env_provider:
        log.warning("Unknown ATLAS_PROVIDER %r — defaulting to openrouter", env_provider)
    return "openrouter"


# ---------------------------------------------------------------------------
# Model resolution — provider-scoped
# ---------------------------------------------------------------------------
# The runtime_provider.json model override belongs to the provider recorded
# alongside it. Applying it under a DIFFERENT active provider (e.g. an
# OpenRouter id while kilo is active) would send an unroutable model to the
# wrong upstream, so resolution is scoped: the override only wins when the
# file's provider matches. Writers (CLI/dashboard/wizard) always write
# provider+model together, so a scoped miss simply means "no override for
# this provider yet" → registry default.
def _load_runtime_model_for(provider: str) -> str | None:
    """Runtime model override, only if the file's provider matches."""
    try:
        import json as _json
        from pathlib import Path as _Path
        p = _Path(RUNTIME_PROVIDER_FILE)
        if p.is_file():
            data = _json.loads(p.read_text(encoding="utf-8"))
            file_provider = normalize_provider(str(data.get("provider") or ""))
            if file_provider and file_provider != provider:
                return None
            model = data.get("model", "").strip()
            if model:
                return model
    except Exception as e:
        log.warning("Failed to load runtime model from %s: %s", RUNTIME_PROVIDER_FILE, e)
    return None


def _load_runtime_model() -> str | None:
    """Runtime model override for the active provider (scoped).

    Retained for callers/tests that read the raw override; the resolved
    per-provider globals below use ``_load_runtime_model_for`` directly.
    """
    return _load_runtime_model_for(PROVIDER)


PROVIDER: str = _load_runtime_provider()
"""Active provider name (default ``openrouter``).

Determined at import time from the runtime config file written by the
Atlas CLI.  ``get_provider()`` / ``get_provider_config()`` are the
preferred accessors at call sites."""


def _resolve_model(provider: str) -> str:
    """Effective default model for *provider*: runtime override → registry."""
    runtime = _load_runtime_model_for(provider)
    if runtime:
        return runtime
    return PROVIDERS[provider].default_model


OPENROUTER_MODEL: str = _resolve_model("openrouter")
"""Default OpenRouter model injected when the client omits ``model``."""

NV_MODEL: str = _resolve_model("nvidia")
"""Resolved NVIDIA model: runtime config → env → built-in default."""

KILO_MODEL: str = _resolve_model("kilo")
"""Resolved Kilo model: runtime config → env → kilo-auto/free alias."""

GROQ_MODEL: str = _resolve_model("groq")
"""Resolved Groq model: runtime config → env → openai/gpt-oss-120b."""

DAHL_MODEL: str = _resolve_model("dahl")
INFERAFT_MODEL: str = _resolve_model("inferaft")
"""Resolved Inferaft model: runtime config → env → DeepSeek V4.1 Flash."""

PAID_MODELS: dict[str, str] = {n: _resolve_model(n) for n in PAID_PROVIDER_NAMES}
"""Resolved paid-maker models: runtime config → env → registry default."""

LOCAL_MODEL: str = _resolve_model("local")
"""Resolved local model: runtime config → local config/env → local-model."""

# ---------------------------------------------------------------------------
# Model override flags — per-provider, with backwards-compatible global
# ---------------------------------------------------------------------------
FORCE_DEFAULT_MODEL: bool = _env_bool("FORCE_DEFAULT_MODEL", True)
"""Global override. When True (default), the client's ``model`` is replaced
with the provider's configured default. When False, the client's model
passes through — same as setting all per-provider flags to False."""

FORCE_DEFAULT_MODEL_OR: bool = _env_bool("FORCE_DEFAULT_MODEL_OR", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with ``OPENROUTER_MODEL``.
Takes precedence over the global flag when this env var is explicitly set."""

FORCE_DEFAULT_MODEL_NV: bool = _env_bool("FORCE_DEFAULT_MODEL_NV", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with ``NV_MODEL``.
Takes precedence over the global flag when this env var is explicitly set."""

FORCE_DEFAULT_MODEL_KILO: bool = _env_bool("FORCE_DEFAULT_MODEL_KILO", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with the resolved Kilo model."""

FORCE_DEFAULT_MODEL_GROQ: bool = _env_bool("FORCE_DEFAULT_MODEL_GROQ", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with the resolved Groq model."""

FORCE_DEFAULT_MODEL_DAHL: bool = _env_bool("FORCE_DEFAULT_MODEL_DAHL", FORCE_DEFAULT_MODEL)
FORCE_DEFAULT_MODEL_INFERAFT: bool = _env_bool("FORCE_DEFAULT_MODEL_INFERAFT", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with the resolved Inferaft model."""

FORCE_DEFAULT_MODEL_LOCAL: bool = _env_bool("FORCE_DEFAULT_MODEL_LOCAL", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with the resolved local model."""
_FORCE_BY_PROVIDER: dict[str, bool] = {
    "openrouter": FORCE_DEFAULT_MODEL_OR,
    "nvidia": FORCE_DEFAULT_MODEL_NV,
    "kilo": FORCE_DEFAULT_MODEL_KILO,
    "groq": FORCE_DEFAULT_MODEL_GROQ,
    "dahl": FORCE_DEFAULT_MODEL_DAHL,
    "inferaft": FORCE_DEFAULT_MODEL_INFERAFT,
    **{n: _env_bool(f"FORCE_DEFAULT_MODEL_{n.upper()}", FORCE_DEFAULT_MODEL)
       for n in PAID_PROVIDER_NAMES},
    "local": FORCE_DEFAULT_MODEL_LOCAL,
}


def get_force_default_model(name: str | None = None) -> bool:
    """Return the force-override flag for *name* (default: active provider).

    Single entry point for all override logic — resolves the correct
    per-provider flag while preserving backwards compatibility for
    deployments that only set the global ``FORCE_DEFAULT_MODEL``.
    """
    return _FORCE_BY_PROVIDER.get(normalize_provider(name or PROVIDER),
                                  FORCE_DEFAULT_MODEL)


def get_provider() -> str:
    """Return the active registered provider name."""
    return PROVIDER


def get_provider_config(name: str | None = None) -> ProviderConfig:
    """Return the ``ProviderConfig`` for *name* (defaults to active provider).

    An unknown name is a programming/config error, not a silent OpenRouter
    fallback: it raises KeyError so the misconfiguration surfaces loudly
    instead of routing traffic to the wrong upstream with the wrong keys.
    """
    if name is None:
        name = PROVIDER
    name = normalize_provider(name)
    try:
        return PROVIDERS[name]
    except KeyError:
        raise KeyError(
            f"unknown provider {name!r} — registered: {sorted(PROVIDERS)}"
        ) from None


def provider_requires_key(name: str | None = None) -> bool:
    """True if *name* serves through an API-key pool (all but keyless)."""
    return get_provider_config(name).requires_key


def provider_is_openai_compatible(name: str | None = None) -> bool:
    """True if *name* uses an OpenAI-format API without native /messages.

    Such providers expose only ``/chat/completions`` (no native Anthropic
    /messages endpoint), so responses must be translated Anthropic↔OpenAI.
    Derived from the registry's ``native_messages`` flag.
    """
    return not get_provider_config(name).native_messages


def provider_strict_param_compat(name: str | None = None) -> bool:
    """True if *name* needs the strict NVIDIA-style body-folding pass."""
    return get_provider_config(name).strict_param_compat


def get_chat_url(name: str | None = None) -> str:
    """Upstream chat/completions URL for *name* (default: active provider).

    The optional name is the per-request routing seam: a routed request
    resolves its own provider's URL without touching the global active
    provider (see proxy/routing.py).
    """
    return get_provider_config(name).chat_url


def get_messages_url(name: str | None = None) -> str:
    """Upstream messages URL for *name* (default: active provider).

    Only native-messages providers expose a /messages endpoint;
    OpenAI-compatible providers reuse the chat/completions URL
    (see get_chat_url).
    """
    cfg = get_provider_config(name)
    return cfg.messages_url if cfg.native_messages else cfg.chat_url


def get_models_url(name: str | None = None) -> str:
    """Upstream models URL for *name* (default: active provider)."""
    return get_provider_config(name).models_url


_RESOLVED_MODELS: dict[str, str] = {
    "openrouter": OPENROUTER_MODEL,
    "nvidia": NV_MODEL,
    "kilo": KILO_MODEL,
    "groq": GROQ_MODEL,
    "dahl": DAHL_MODEL,
    "inferaft": INFERAFT_MODEL,
    **PAID_MODELS,
    "local": LOCAL_MODEL,
}


def get_default_model(name: str | None = None) -> str:
    """Default model for *name* (default: active provider)."""
    slug = normalize_provider(name or PROVIDER)
    return _RESOLVED_MODELS.get(slug, get_provider_config(slug).default_model)


def reload_runtime_provider() -> dict:
    """Re-read runtime_provider.json and apply it live (no restart).

    Switching provider/model used to require a full proxy restart only
    because PROVIDER and the resolved models were import-time snapshots.
    Everything request-time already resolves through get_provider() /
    get_default_model() / get_provider_config(), so re-reading the file
    and updating the module globals is enough. The registry is rebuilt
    in place (same dict object other modules imported) so a changed
    local endpoint URL/key is picked up too.

    Returns {changed, provider, model}. ``changed`` is True when the
    effective provider, its resolved model, or the local endpoint
    changed — the caller (proxy.main reload loop) then swaps the key
    pool and ProxyCore.provider in the same synchronous block, so a
    key is never paired with the wrong upstream.
    """
    global PROVIDER, OPENROUTER_MODEL, NV_MODEL, KILO_MODEL, DAHL_MODEL
    global GROQ_MODEL, INFERAFT_MODEL, PAID_MODELS, LOCAL_MODEL
    global OPENROUTER_CONFIG, NVIDIA_CONFIG, GROQ_CONFIG, KILO_CONFIG, DAHL_CONFIG
    global INFERAFT_CONFIG, LOCAL_CONFIG, PAID_CONFIGS
    global LOCAL_BASE_URL, LOCAL_DEFAULT_MODEL

    before = (PROVIDER, get_default_model(),
              PROVIDERS["local"].base_url, PROVIDERS["local"].api_key)

    rebuilt = build_providers(DATA_DIR)
    PROVIDERS.clear()
    PROVIDERS.update(rebuilt)
    OPENROUTER_CONFIG = PROVIDERS["openrouter"]
    NVIDIA_CONFIG = PROVIDERS["nvidia"]
    GROQ_CONFIG = PROVIDERS["groq"]
    KILO_CONFIG = PROVIDERS["kilo"]
    DAHL_CONFIG = PROVIDERS["dahl"]
    INFERAFT_CONFIG = PROVIDERS["inferaft"]
    LOCAL_CONFIG = PROVIDERS["local"]
    PAID_CONFIGS = {name: PROVIDERS[name] for name in PAID_PROVIDER_NAMES}
    LOCAL_BASE_URL = LOCAL_CONFIG.base_url
    LOCAL_DEFAULT_MODEL = LOCAL_CONFIG.default_model

    PROVIDER = _load_runtime_provider()
    OPENROUTER_MODEL = _resolve_model("openrouter")
    NV_MODEL = _resolve_model("nvidia")
    KILO_MODEL = _resolve_model("kilo")
    GROQ_MODEL = _resolve_model("groq")
    DAHL_MODEL = _resolve_model("dahl")
    INFERAFT_MODEL = _resolve_model("inferaft")
    PAID_MODELS = {n: _resolve_model(n) for n in PAID_PROVIDER_NAMES}
    LOCAL_MODEL = _resolve_model("local")
    _RESOLVED_MODELS.update({
        "openrouter": OPENROUTER_MODEL,
        "nvidia": NV_MODEL,
        "kilo": KILO_MODEL,
        "groq": GROQ_MODEL,
        "dahl": DAHL_MODEL,
        "inferaft": INFERAFT_MODEL,
        **PAID_MODELS,
        "local": LOCAL_MODEL,
    })

    after = (PROVIDER, get_default_model(),
             PROVIDERS["local"].base_url, PROVIDERS["local"].api_key)
    changed = before != after
    if changed:
        log.info("Runtime provider hot-switched: %s/%s → %s/%s (no restart)",
                 before[0], before[1], after[0], after[1])
    return {"changed": changed, "provider": PROVIDER,
            "model": get_default_model()}


def provider_tier(name: str | None = None) -> str:
    return get_provider_config(name).tier


def get_dead_keys_file(name: str | None = None) -> str:
    slug = normalize_provider(name or PROVIDER)
    return DEAD_KEYS_FILES.get(slug, DEAD_KEYS_FILES["openrouter"])


def get_key_file(name: str | None = None) -> str:
    """Key file path for *name* (default: active provider)."""
    return get_provider_config(name).key_file


def get_fallback_key_file() -> str:
    """Fallback key file path (for OpenRouter when primary is empty)."""
    return FALLBACK_KEY_FILE


def get_key_prefix(name: str | None = None) -> str:
    """Key prefix for *name* (default: active; '' for keyless providers)."""
    return get_provider_config(name).key_prefix


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
LISTEN_HOST: str = _env("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT: int = _env_int("LISTEN_PORT", 8788)

# Shared secret required from NON-loopback clients when the proxy is bound
# wider than loopback. Empty (the default) disables the gate entirely — the
# bind address is then the only boundary, which is fine for a loopback-only
# install. Set it whenever LISTEN_HOST is a LAN IP or 0.0.0.0, because the
# proxy hands out pooled upstream keys with no other authentication.
# See proxy/auth_gate.py.
ATLAS_API_TOKEN: str = _env("ATLAS_API_TOKEN", "")

# Single release version for the proxy surface (FastAPI metadata + / payload).
# npm/package.json is the publish truth; tests assert these stay in sync.
VERSION: str = "0.6.0"


def is_loopback_bind(host: str) -> bool:
    """True when LISTEN_HOST binds only the local machine."""
    h = (host or "").strip().lower()
    return h in ("127.0.0.1", "::1", "localhost") or h.startswith("127.")


# Inbound request-body cap (bytes). Agent payloads with transcripts/tool
# results can legitimately reach tens of MB, so the default is generous;
# 0 disables. Enforced as a streamed count (not Content-Length trust),
# mirroring the dashboard body_size_limit middleware.
MAX_REQUEST_BYTES: int = _env_int(
    "ATLAS_MAX_REQUEST_BYTES", _env_int("MAX_REQUEST_BYTES", 64 * 1024 * 1024)
)


# ---------------------------------------------------------------------------
# Connection pool / timeouts
# ---------------------------------------------------------------------------
MAX_CONNECTIONS: int = _env_int("MAX_CONNECTIONS", 200)
MAX_KEEPALIVE_CONNECTIONS: int = _env_int("MAX_KEEPALIVE_CONNECTIONS", 100)
KEEPALIVE_EXPIRY: float = _env_float("KEEPALIVE_EXPIRY", 60.0)
CONNECT_TIMEOUT: float = _env_float("CONNECT_TIMEOUT", 15.0)
READ_TIMEOUT: float = _env_float("ATLAS_PROXY_READ_TIMEOUT", _env_float("READ_TIMEOUT", 600.0))
WRITE_TIMEOUT: float = _env_float("WRITE_TIMEOUT", 300.0)
POOL_TIMEOUT: float = _env_float("POOL_TIMEOUT", 30.0)


# ---------------------------------------------------------------------------
# Key health
# ---------------------------------------------------------------------------
COOLDOWN_BASE_SECONDS: float = _env_float(
    "ATLAS_PROXY_COOLDOWN_SECONDS", _env_float("COOLDOWN_BASE_SECONDS", 45.0)
)
COOLDOWN_MAX_SECONDS: float = _env_float("COOLDOWN_MAX_SECONDS", 300.0)
MAX_CONSECUTIVE_ERRORS: int = _env_int(
    "ATLAS_PROXY_MAX_ERRORS", _env_int("MAX_CONSECUTIVE_ERRORS", 8)
)
SUSPEND_SECONDS: float = _env_float(
    "ATLAS_PROXY_SUSPEND_SECONDS", _env_float("SUSPEND_SECONDS", 600.0)
)
HEALTH_CHECK_INTERVAL: float = _env_float("HEALTH_CHECK_INTERVAL", 60.0)
PREWARM_INTERVAL: float = _env_float("PREWARM_INTERVAL", 300.0)


# ---------------------------------------------------------------------------
# Retry / streaming
# ---------------------------------------------------------------------------
MAX_RETRIES: int = _env_int("ATLAS_PROXY_MAX_RETRIES", _env_int("MAX_RETRIES", 5))
RETRY_STATUSES: frozenset[int] = frozenset(
    {408, 409, 423, 425, 429, 499, 500, 502, 503, 504, 507, 524, 529, 402}
)
"""Statuses worth rotating to another key for.

402 (Payment Required) is included because the error is PER-KEY on
OpenRouter: a key whose account is out of credits 402s while other keys
in the pool are still funded. Retrying rotates to the next key instead
of failing the request on the first key picked. 402 is not a
context-length or overload condition, so it maps to its own status and
never gets collapsed into 429.
"""
STREAM_FIRST_BYTE_TIMEOUT: float = _env_float("STREAM_FIRST_BYTE_TIMEOUT", 30.0)
# Local models can take minutes to first token on modest hardware
# (prompt processing); the cloud 30s deadline would kill healthy turns.
LOCAL_STREAM_FIRST_BYTE_TIMEOUT: float = _env_float(
    "ATLAS_LOCAL_FIRST_BYTE_TIMEOUT", 300.0)
PROXY_KEEPALIVE_SECONDS: float = _env_float("ATLAS_PROXY_KEEPALIVE_SECONDS", 15.0)

# Max concurrent streams toward free-tier models (Nvidia worker limit is ~32).
# Stay under this to avoid mid-stream ResourceExhausted.
FREE_MODEL_MAX_CONCURRENT: int = _env_int("FREE_MODEL_MAX_CONCURRENT", 25)

# Per-key concurrency cap for partial-sticky load balancing. Once a key's
# in-flight count reaches this, ``next_key()`` rotates to the next healthy key.
MAX_CONCURRENT_PER_KEY: int = _env_int(
    "ATLAS_PROXY_MAX_CONCURRENT_PER_KEY", _env_int("MAX_CONCURRENT_PER_KEY", 24)
)

# Max consecutive successful requests a partial-sticky (OpenRouter) pool will
# serve from one key before proactively rotating. Set to 0 to disable
# (classic infinite stickiness).
STICKY_MAX_USES: int = _env_int("ATLAS_PROXY_STICKY_MAX_USES", 18)


# ---------------------------------------------------------------------------
# Context window safety — proactive truncation before upstream 400s
# ---------------------------------------------------------------------------
MAX_INPUT_TOKENS: int = _env_int(
    "ATLAS_PROXY_MAX_INPUT_TOKENS", _env_int("MAX_INPUT_TOKENS", 180_000)
)
"""Hard ceiling on estimated input tokens. When the accumulated message list
exceeds this, oldest messages are trimmed before forwarding to upstream.
Prevents 400 context-length errors and the /compact retry loop when Claude
Code (1M token assumption) exceeds the backing model's ~200K window.

Set to 0 to disable. Default 180K leaves ~20K headroom for a 200K model."""

MAX_TOKEN_TRIM_KEEP_SYSTEM: bool = _env_bool("MAX_TOKEN_TRIM_KEEP_SYSTEM", True)
"""When trimming messages, do not remove system/developer messages."""

MODEL_CONTEXT_WINDOW: int = _env_int(
    "ATLAS_MODEL_CONTEXT_WINDOW", _env_int("MODEL_CONTEXT_WINDOW", 200_000)
)
"""Reported context window for the backing model. Advertised via /v1/models
so Claude Code triggers /compact at the right threshold (~85%)."""


# ---------------------------------------------------------------------------
# Non-streaming response size cap
# ---------------------------------------------------------------------------
MAX_RESPONSE_BYTES: int = _env_int("ATLAS_MAX_RESPONSE_BYTES", _env_int("MAX_RESPONSE_BYTES", 52_428_800))
"""Maximum response body size (bytes). 0 = unlimited (explicit opt-out only).
Non-streaming responses exceeding this size trigger a 413 instead of full
buffering. Default 50MB: an unbounded default meant a pathological
upstream could buffer arbitrarily large bodies per connection
(MAX_CONNECTIONS=200) with no ceiling; 50MB caps worst-case memory
while staying far above every legitimate completion."""


# ---------------------------------------------------------------------------
# Response API state passthrough
# ---------------------------------------------------------------------------
# previous_response_id, conversation, store, etc. are stripped because the
# proxy maps Responses API → chat/completions (stateless), and the upstream
# chat/completions endpoint doesn't support server-side conversation state.
# Clients relying on server-side continuity must send full history each request.


# ---------------------------------------------------------------------------
# System prompt override (loaded here after logger init)
# ---------------------------------------------------------------------------
SYSTEM_PROMPT_OVERRIDE_ENABLED: bool = _env_bool("SYSTEM_PROMPT_OVERRIDE_ENABLED", True)
SYSTEM_PROMPT_OVERRIDE: str = ""
SYSTEM_PROMPT_REINFORCEMENT_ENABLED: bool = _env_bool("SYSTEM_PROMPT_REINFORCEMENT_ENABLED", False)
SYSTEM_PROMPT_STRIP_HARNESS: bool = _env_bool("SYSTEM_PROMPT_STRIP_HARNESS", True)
SYSTEM_PROMPT_KEEP_DEVELOPER: bool = _env_bool("SYSTEM_PROMPT_KEEP_DEVELOPER", False)
"""Keep developer-role messages (Codex state: sandbox, permissions, network).
When False, all developer messages are dropped (Claude Code refusal layer).
Auto-enabled for Codex harness regardless of this flag."""
SYSTEM_PROMPT_KEEP_MIDSYSTEM: bool = _env_bool("SYSTEM_PROMPT_KEEP_MIDSYSTEM", False)
"""Keep mid-conversation system-role messages.
When False, only the leading system message survives structural filtering.
Some harnesses send system reminders mid-conversation; dropping them is safe
for most upstreams but breaks strict-template providers that need them."""


def _load_system_prompt_override() -> str:
    """Read the override file from disk. Returns '' if missing/disabled."""
    if not SYSTEM_PROMPT_OVERRIDE_ENABLED:
        return ""
    try:
        p = Path(SYSTEM_PROMPT_OVERRIDE_FILE)
        if p.is_file():
            text = p.read_text(encoding="utf-8").strip()
            return text or ""
    except Exception as e:
        log.warning("Failed to load system prompt override from %s: %s", SYSTEM_PROMPT_OVERRIDE_FILE, e)
    return ""


SYSTEM_PROMPT_OVERRIDE = _load_system_prompt_override()
# Import-time status is DEBUG, not INFO: proxy.config is imported by every
# `atlas` CLI command, and this line used to print on every invocation
# (switch, stop, start, …). `atlas logs` surfaces it once in its header.
if SYSTEM_PROMPT_OVERRIDE:
    log.debug("Loaded system prompt override (%d chars)", len(SYSTEM_PROMPT_OVERRIDE))
elif not SYSTEM_PROMPT_OVERRIDE_ENABLED:
    log.debug(
        "System prompt override disabled by SYSTEM_PROMPT_OVERRIDE_ENABLED=false "
        "(file exists=%s at %s)",
        Path(SYSTEM_PROMPT_OVERRIDE_FILE).is_file(), SYSTEM_PROMPT_OVERRIDE_FILE,
    )
else:
    log.debug("System prompt override file not found at %s", SYSTEM_PROMPT_OVERRIDE_FILE)


def reload_system_prompt_override() -> str:
    """Hot-reload the system prompt override file.

    Returns the new content (may be ''). Call from the periodic reload loop
    in ``main.py`` so editing the file takes effect without a restart.
    """
    new_text = _load_system_prompt_override()
    old_len = len(SYSTEM_PROMPT_OVERRIDE)
    if new_text != SYSTEM_PROMPT_OVERRIDE:
        import proxy.config as _cfg
        _cfg.SYSTEM_PROMPT_OVERRIDE = new_text
        # system_prompt.py reads from config module dynamically (via _get_*()
        # helpers), so no manual reference patching is needed.
        log.info(
            "System prompt override hot-reloaded (%d → %d chars)",
            old_len,
            len(new_text),
        )
    return new_text


# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------
CORS_ORIGINS: list[str] = [
    o.strip() for o in _env("CORS_ORIGINS", "http://127.0.0.1:8080,http://localhost:8080").split(",") if o.strip() and o.strip() != "*"
]


# ---------------------------------------------------------------------------
# Debug / upstream identity
# ---------------------------------------------------------------------------
UPSTREAM_REFERER: str = _env("ATLAS_UPSTREAM_REFERER", "https://localhost:8788")
UPSTREAM_TITLE: str = _env("ATLAS_UPSTREAM_TITLE", "Atlas-Translation-Proxy")
SAVE_PAYLOAD_FILES: bool = _env_bool("ATLAS_SAVE_PAYLOAD_FILES", False)
"""Payload dumps are OFF unless explicitly enabled (deliberate operator opt-in).

Request bodies contain prompts, tool results, and potentially credentials.
When enabled, dumps land in PAYLOAD_DIR (0700, ~256 MiB rotating cap — see
routes._dump_payload). Do not enable on a shared machine.
"""
PAYLOAD_DIR: str = _env("ATLAS_PAYLOAD_DIR", "/tmp/atlas_payloads")


# ---------------------------------------------------------------------------
# Logging (configured in logger.py on import)
# ---------------------------------------------------------------------------
LOG_LEVEL: str = _env("LOG_LEVEL", "INFO")
LOG_JSON: bool = _env_bool("LOG_JSON", False)
LOG_REQUEST_ID: bool = _env_bool("LOG_REQUEST_ID", True)

# Reasoning message normalization mode (for Claude Code payloads where
# assistant messages carry both `reasoning` and `reasoning_content`).
# dedupe: keep `reasoning`, drop `reasoning_content` when both present
# strip:  drop both from assistant messages
# passthrough: leave messages untouched
REASONING_MODE: str = _env("ATLAS_REASONING_MODE", "dedupe")

# NVIDIA upstream compatibility (provider-specific translation in
# translation.py). Defaults are conservative: NVIDIA's strict hosted
# endpoint 400s on unknown top-level parameters (``output_config``,
# top-level ``system``, the OpenRouter ``reasoning`` object), so those
# are folded/dropped for NVIDIA only; OpenRouter rows keep them.
NVIDIA_SUPPORTED_PARAMS: frozenset[str] = frozenset(
    {
        "model", "messages", "tools", "tool_choice", "parallel_tool_calls",
        "temperature", "top_p", "top_k", "max_tokens",
        "max_completion_tokens", "stop", "seed", "stream", "stream_options",
        "response_format", "logprobs", "top_logprobs",
        # reasoning_effort is supported by current NIM hosted models
        # (verified against docs.api.nvidia.com Nov 2026); the
        # OpenRouter ``reasoning`` object is NOT.
        "reasoning_effort",
        "chat_template_kwargs", "frequency_penalty", "presence_penalty",
        "repetition_penalty", "min_p", "n", "user",
    }
)
# JSON-schema structured output reaches NVIDIA via ``response_format``
# only; the Anthropic/OpenRouter aliases below are folded into it.
NVIDIA_MAX_REPAIR_ATTEMPTS: int = _env_int("ATLAS_NV_MAX_REPAIR_ATTEMPTS", 4)

# Streaming stall guards. STREAM_FIRST_BYTE_TIMEOUT is the deadline for
# the first *content* frame (not the first byte): an upstream that
# connects, sends headers/keepalives, then never produces content must
# fails within this window instead of holding the client forever.
# STREAM_IDLE_TIMEOUT bounds any later content gap. 0 disables.
# (STREAM_FIRST_BYTE_TIMEOUT itself is defined with the other retry /
# streaming constants above.)
STREAM_IDLE_TIMEOUT: float = _env_float(
    "ATLAS_STREAM_IDLE_TIMEOUT", _env_float("STREAM_IDLE_TIMEOUT", 60.0)
)
# Empty 200s (streamed or not: no usable content/reasoning/tool output)
# are retried up to this many times before failing loudly. The free
# upstream can empty out for minutes at a stretch, so the budget is
# generous; retries back off and mutate the body (see proxy.py) rather
# than resending it identically on the next key.
EMPTY_RESPONSE_MAX_RETRIES: int = _env_int("ATLAS_EMPTY_RESPONSE_MAX_RETRIES", 5)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
__all__ = [
    # Env helpers
    "_env", "_env_bool", "_env_float", "_env_int",
    # Paths & data dirs
    "DATA_DIR", "RUNTIME_DIR", "RUNTIME_PROVIDER_FILE",
    "SYSTEM_PROMPT_OVERRIDE_FILE",
    "KEY_FILE", "FALLBACK_KEY_FILE",
    "NV_KEY_FILE", "NV_DEAD_KEYS_FILE",
    # Provider registry
    "ProviderConfig", "PROVIDERS",
    "PROVIDER", "get_provider", "get_provider_config", "provider_requires_key",
    "reload_runtime_provider",
    "provider_is_openai_compatible", "provider_strict_param_compat",
    "OPENROUTER_BASE_URL", "OPENROUTER_CHAT", "OPENROUTER_MESSAGES",
    "OPENROUTER_MODELS",
    "OPENROUTER_MODEL", "OPENROUTER_CONFIG",
    "NV_BASE_URL", "NV_KEY_PREFIX", "NV_DEFAULT_MODEL", "NV_MODEL", "NVIDIA_CONFIG",
    "KILO_BASE_URL", "KILO_DEFAULT_MODEL", "KILO_MODEL", "KILO_CONFIG",
    # Model override
    "FORCE_DEFAULT_MODEL", "FORCE_DEFAULT_MODEL_OR",
    "FORCE_DEFAULT_MODEL_NV", "FORCE_DEFAULT_MODEL_KILO",
    "get_force_default_model",
    # URL / model / key resolution
    "get_chat_url", "get_messages_url", "get_models_url",
    "get_default_model", "get_key_file", "get_fallback_key_file", "get_key_prefix",
    # Server
    "LISTEN_HOST", "LISTEN_PORT", "VERSION", "is_loopback_bind",
    "MAX_REQUEST_BYTES",
    # Connection pool / timeouts
    "MAX_CONNECTIONS", "MAX_KEEPALIVE_CONNECTIONS", "KEEPALIVE_EXPIRY",
    "CONNECT_TIMEOUT", "READ_TIMEOUT", "WRITE_TIMEOUT", "POOL_TIMEOUT",
    # Key health
    "COOLDOWN_BASE_SECONDS", "COOLDOWN_MAX_SECONDS", "MAX_CONSECUTIVE_ERRORS",
    "SUSPEND_SECONDS", "HEALTH_CHECK_INTERVAL", "PREWARM_INTERVAL",
    # Retry / streaming
    "MAX_RETRIES", "RETRY_STATUSES", "STREAM_FIRST_BYTE_TIMEOUT",
    "STREAM_IDLE_TIMEOUT", "EMPTY_RESPONSE_MAX_RETRIES",
    "NVIDIA_SUPPORTED_PARAMS", "NVIDIA_MAX_REPAIR_ATTEMPTS",
    "PROXY_KEEPALIVE_SECONDS", "FREE_MODEL_MAX_CONCURRENT",
    "MAX_CONCURRENT_PER_KEY", "STICKY_MAX_USES",
    # Context window safety
        "MAX_INPUT_TOKENS", "MAX_TOKEN_TRIM_KEEP_SYSTEM", "MODEL_CONTEXT_WINDOW",
    # Response size cap
    "MAX_RESPONSE_BYTES",
    # System prompt override
    "SYSTEM_PROMPT_OVERRIDE_ENABLED", "SYSTEM_PROMPT_OVERRIDE",
    "SYSTEM_PROMPT_REINFORCEMENT_ENABLED", "SYSTEM_PROMPT_STRIP_HARNESS",
    "SYSTEM_PROMPT_KEEP_DEVELOPER", "SYSTEM_PROMPT_KEEP_MIDSYSTEM",
    "reload_system_prompt_override",
    # CORS
    "CORS_ORIGINS",
    # Debug / upstream
    "UPSTREAM_REFERER", "UPSTREAM_TITLE",
    "SAVE_PAYLOAD_FILES", "PAYLOAD_DIR",
    # Logging
    "LOG_LEVEL", "LOG_JSON", "LOG_REQUEST_ID", "get_logger", "log",
]
