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
from dataclasses import dataclass
from pathlib import Path

from .logger import get_logger, log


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
# Provider registry
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ProviderConfig:
    """Immutable per-provider configuration.

    Centralises base URL, key prefix, default model, and key file paths so
    that provider-specific logic lives in one place instead of scattered
    ``if PROVIDER == ...`` checks throughout the codebase.
    """
    name: str
    base_url: str
    key_prefix: str
    default_model: str
    key_file: str
    key_label: str
    chat_path: str = "/chat/completions"
    models_path: str = "/models"

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}{self.chat_path}"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}{self.models_path}"


# OpenRouter provider
OPENROUTER_BASE_URL: str = _env(
    "ATLAS_OPENROUTER_BASE_URL",
    _env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
)
OPENROUTER_CHAT: str = f"{OPENROUTER_BASE_URL}/chat/completions"
OPENROUTER_MESSAGES: str = f"{OPENROUTER_BASE_URL}/messages"
OPENROUTER_MODELS: str = f"{OPENROUTER_BASE_URL}/models"

OPENROUTER_CONFIG = ProviderConfig(
    name="openrouter",
    base_url=OPENROUTER_BASE_URL,
    key_prefix="sk-",
    default_model=_env("ATLAS_OPENROUTER_MODEL", _env("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")),
    key_file=KEY_FILE,
    key_label="OpenRouter",
)

# NVIDIA provider
NV_BASE_URL: str = _env(
    "ATLAS_NV_BASE_URL", "https://integrate.api.nvidia.com/v1"
)
NV_KEY_PREFIX: str = "nvapi-"
# Defaults derive from DATA_DIR (like KEY_FILE) so npm installs honour
# ATLAS_DATA_DIR; _env overrides above still win when set explicitly.
NV_KEY_FILE: str = _env(
    "ATLAS_NV_KEYS_FILE", str(Path(DATA_DIR) / "nvda_data" / "keys.txt")
)
NV_DEAD_KEYS_FILE: str = _env(
    "ATLAS_NV_DEAD_KEYS_FILE", str(Path(DATA_DIR) / "nvda_data" / "dead_keys.txt")
)
NV_DEFAULT_MODEL: str = _env("ATLAS_NV_MODEL", "nvidia/llama-3.3-70b-instruct")

NVIDIA_CONFIG = ProviderConfig(
    name="nvidia",
    base_url=NV_BASE_URL,
    key_prefix=NV_KEY_PREFIX,
    default_model=NV_DEFAULT_MODEL,
    key_file=NV_KEY_FILE,
    key_label="NVIDIA",
)

PROVIDERS: dict[str, ProviderConfig] = {
    "openrouter": OPENROUTER_CONFIG,
    "nvidia": NVIDIA_CONFIG,
}


# ---------------------------------------------------------------------------
# Provider selection — runtime config file written by the Atlas CLI
# ---------------------------------------------------------------------------
# atlas restart                     → OpenRouter (default)
# atlas restart --nvidia            → NVIDIA
# atlas restart --nvidia <M>        → NVIDIA (model <M>)
def _load_runtime_provider() -> str:
    """Read provider from runtime config file (written by the Atlas CLI).

    Returns ``openrouter`` or ``nvidia``.
    Falls back to ``ATLAS_PROVIDER`` env var, then ``openrouter``.
    """
    try:
        import json as _json
        from pathlib import Path as _Path
        p = _Path(RUNTIME_PROVIDER_FILE)
        if p.is_file():
            data = _json.loads(p.read_text(encoding="utf-8"))
            provider = data.get("provider", "").lower()
            if provider in ("nvidia", "nv"):
                return "nvidia"
            if provider in ("openrouter", "or"):
                return "openrouter"
    except Exception as e:
        log.warning("Failed to load runtime provider from %s: %s", RUNTIME_PROVIDER_FILE, e)
    return _env("ATLAS_PROVIDER", "openrouter")


def _load_runtime_model() -> str | None:
    """Read model override from runtime config file (any provider)."""
    try:
        import json as _json
        from pathlib import Path as _Path
        p = _Path(RUNTIME_PROVIDER_FILE)
        if p.is_file():
            data = _json.loads(p.read_text(encoding="utf-8"))
            model = data.get("model", "").strip()
            if model:
                return model
    except Exception as e:
        log.warning("Failed to load runtime model from %s: %s", RUNTIME_PROVIDER_FILE, e)
    return None


PROVIDER: str = _load_runtime_provider()
"""Active provider: ``openrouter`` (default) or ``nvidia``.

Determined at import time from the runtime config file written by the
Atlas CLI.  ``get_provider()`` / ``get_provider_config()`` are the
preferred accessors at call sites."""


# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------
def _load_or_default_model() -> str:
    """Runtime model override (from runtime_provider.json) wins over env/env-default."""
    model = _load_runtime_model()
    if model:
        return model
    return _env("ATLAS_OPENROUTER_MODEL", _env("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free"))


OPENROUTER_MODEL: str = _load_or_default_model()
"""Default OpenRouter model injected when the client omits ``model``."""

NV_MODEL: str = _load_runtime_model() or NV_DEFAULT_MODEL
"""Resolved NVIDIA model: runtime config → env → built-in default."""


# ---------------------------------------------------------------------------
# Model override flags — per-provider, with backwards-compatible global
# ---------------------------------------------------------------------------
FORCE_DEFAULT_MODEL: bool = _env_bool("FORCE_DEFAULT_MODEL", True)
"""Global override. When True (default), the client's ``model`` is replaced
with the provider's configured default. When False, the client's model
passes through — same as setting both ``FORCE_DEFAULT_MODEL_OR`` and
``FORCE_DEFAULT_MODEL_NV`` to False."""

FORCE_DEFAULT_MODEL_OR: bool = _env_bool("FORCE_DEFAULT_MODEL_OR", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with ``OPENROUTER_MODEL``.
Takes precedence over the global flag when this env var is explicitly set."""

FORCE_DEFAULT_MODEL_NV: bool = _env_bool("FORCE_DEFAULT_MODEL_NV", FORCE_DEFAULT_MODEL)
"""When True, override the client-sent model with ``NV_MODEL``.
Takes precedence over the global flag when this env var is explicitly set."""


def get_force_default_model() -> bool:
    """Return the force-override flag for the *active* provider.

    Single entry point for all override logic — resolves the correct
    per-provider flag while preserving backwards compatibility for
    deployments that only set the global ``FORCE_DEFAULT_MODEL``.
    """
    if PROVIDER == "nvidia":
        return FORCE_DEFAULT_MODEL_NV
    return FORCE_DEFAULT_MODEL_OR


def get_provider() -> str:
    """Return the active provider: ``openrouter`` or ``nvidia``."""
    return PROVIDER


def get_provider_config(name: str | None = None) -> ProviderConfig:
    """Return the ``ProviderConfig`` for *name* (defaults to active provider)."""
    if name is None:
        name = PROVIDER
    return PROVIDERS.get(name, OPENROUTER_CONFIG)


# Providers whose upstream API is OpenAI-format (need Anthropic↔OpenAI
# response translation on the /messages endpoint). OpenRouter has a native
# Anthropic-compatible /messages endpoint and does not need translation.
_OPENAI_COMPATIBLE_PROVIDERS: frozenset[str] = frozenset({"nvidia"})


def provider_is_openai_compatible(name: str | None = None) -> bool:
    """True if *name* (defaults to active provider) uses an OpenAI-format API.

    Such providers expose only ``/chat/completions`` (no native Anthropic
    /messages endpoint), so responses must be translated Anthropic↔OpenAI.
    """
    if name is None:
        name = PROVIDER
    return name in _OPENAI_COMPATIBLE_PROVIDERS


def get_chat_url() -> str:
    """Upstream chat/completions URL for the active provider."""
    if PROVIDER == "nvidia":
        return NVIDIA_CONFIG.chat_url
    return OPENROUTER_CHAT


def get_messages_url() -> str:
    """Upstream messages URL for the active provider.

    Only OpenRouter exposes a native /messages endpoint; NVIDIA is
    OpenAI-compatible, so it reuses the chat/completions URL (see get_chat_url).
    """
    if PROVIDER == "nvidia":
        return get_chat_url()
    return OPENROUTER_MESSAGES


def get_models_url() -> str:
    """Upstream models URL for the active provider."""
    if PROVIDER == "nvidia":
        return NVIDIA_CONFIG.models_url
    return OPENROUTER_MODELS


def get_default_model() -> str:
    """Default model for the active provider."""
    if PROVIDER == "nvidia":
        return NV_MODEL
    return OPENROUTER_MODEL


def get_key_file() -> str:
    """Key file path for the active provider."""
    if PROVIDER == "nvidia":
        return NV_KEY_FILE
    return KEY_FILE


def get_fallback_key_file() -> str:
    """Fallback key file path (for OpenRouter when primary is empty)."""
    return FALLBACK_KEY_FILE


def get_key_prefix() -> str:
    """Key prefix for the active provider."""
    if PROVIDER == "nvidia":
        return NV_KEY_PREFIX
    return "sk-"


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
if SYSTEM_PROMPT_OVERRIDE:
    log.info("Loaded system prompt override (%d chars)", len(SYSTEM_PROMPT_OVERRIDE))
elif not SYSTEM_PROMPT_OVERRIDE_ENABLED:
    log.info(
        "System prompt override disabled by SYSTEM_PROMPT_OVERRIDE_ENABLED=false "
        "(file exists=%s at %s)",
        Path(SYSTEM_PROMPT_OVERRIDE_FILE).is_file(), SYSTEM_PROMPT_OVERRIDE_FILE,
    )
else:
    log.info("System prompt override file not found at %s", SYSTEM_PROMPT_OVERRIDE_FILE)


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
# Empty non-streaming 200s (choices present, no usable content) are
# retried on the next key up to this many attempts before failing loudly.
EMPTY_RESPONSE_MAX_RETRIES: int = _env_int("ATLAS_EMPTY_RESPONSE_MAX_RETRIES", 2)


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
    "PROVIDER", "get_provider", "get_provider_config", "provider_is_openai_compatible",
    "OPENROUTER_BASE_URL", "OPENROUTER_CHAT", "OPENROUTER_MESSAGES",
    "OPENROUTER_MODELS",
    "OPENROUTER_MODEL", "OPENROUTER_CONFIG",
    "NV_BASE_URL", "NV_KEY_PREFIX", "NV_DEFAULT_MODEL", "NV_MODEL", "NVIDIA_CONFIG",
    # Model override
    "FORCE_DEFAULT_MODEL", "FORCE_DEFAULT_MODEL_OR",
    "FORCE_DEFAULT_MODEL_NV",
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
