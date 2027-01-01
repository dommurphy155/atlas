"""Provider registry — single source of truth for upstream behaviour.

Each provider is a ``ProviderConfig`` row: base URL, key file/prefix,
default model, auth mode, and the behavioural flags the generic proxy
branches on. Adding a provider means adding one row here (plus discovery
in ``atlas/bin/models.py`` and any provider-specific compat pass) — no new
``if PROVIDER == ...`` branches anywhere else.

This module deliberately does NOT import ``proxy.config`` (config builds
its globals from here, never the other way round — no import cycle).
Env overrides are read directly via ``os.environ`` with the same
``ATLAS_*``-first, legacy-fallback rule config.py uses.

Behaviour flags (data, not code paths):
  requires_key        False → keyless serving (no KeyPool entry, no
                      Authorization header). Kilo anonymous free tier.
  auth_mode           "bearer" → send ``Authorization: Bearer <key>``;
                      "none" → send no Authorization header at all.
  native_messages     True when the upstream exposes a native Anthropic
                      /messages endpoint (OpenRouter). False → OpenAI-
                      compatible: /messages bodies are translated to
                      chat/completions (NVIDIA, Kilo).
  strict_param_compat True → the strict NVIDIA body-folding pass
                      (_apply_nvidia_compat) applies. Only NVIDIA today;
                      Kilo is OpenAI-compatible but tolerant, so it must
                      NOT inherit NVIDIA's param stripping.
  free_tier_always    True → every model is free-tier for concurrency
                      purposes (NVIDIA worker cap; Kilo per-IP quota;
                      Groq free-plan rate limits). OpenRouter decides
                      per-model via the ``:free`` suffix.
  category/tier       ``free`` (OpenRouter/NVIDIA/Groq),
                      ``no_api_key`` (Kilo), ``paid`` (Dahl and
                      Inferaft credits/plan lanes, plus the model
                      makers), or ``local`` (user-supplied endpoint).
  behavior_profile    Rule family: Dahl, Inferaft and Groq deliberately
                      follow ``openrouter``, not NVIDIA's strict path.
  fallback_models     Provider-reported capacity-fallback whitelist
                      (Dahl sibling models). Not a free-tier claim:
                      Dahl spends prepaid/trial credits.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class ProviderConfig:
    """Immutable per-provider configuration (see module docstring)."""
    name: str
    base_url: str
    key_prefix: str
    default_model: str
    key_file: str
    key_label: str
    chat_path: str = "/chat/completions"
    messages_path: str = "/messages"
    models_path: str = "/models"
    requires_key: bool = True
    auth_mode: str = "bearer"
    native_messages: bool = True
    strict_param_compat: bool = False
    free_tier_always: bool = False
    category: str = "free"
    behavior_profile: str = "openrouter"
    free_tier_models: tuple[str, ...] = ()
    fallback_models: tuple[str, ...] = ()
    tier: str = "free"
    display_name: str = ""
    description: str = ""
    messages_base_url: str = ""
    api_key: str = ""  # local provider only: optional single key, no pool

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}{self.chat_path}"

    @property
    def messages_url(self) -> str:
        return f"{self.messages_base_url or self.base_url}{self.messages_path}"

    @property
    def label(self) -> str:
        return self.display_name or self.key_label

    @property
    def models_url(self) -> str:
        return f"{self.base_url}{self.models_path}"

# ---------------------------------------------------------------------------
# Local model provider — two sources, one active, never clobbering
# (plan §5.4). Settings live in <data>/local_data/config.json:
#   {"schema_version": 2, "active_source": "custom|managed",
#    "custom":  {"base_url", "model", "api_key"},
#    "managed": {"base_url", "model", "api_key_ref", "runtime_version"}}
# "custom" is the user's own OpenAI-compatible server (llama.cpp /
# Ollama / LM Studio / vLLM, URL + optional key in the file). "managed"
# is the Atlas-managed llama-server; its key lives in api_keys.txt
# (0600, --api-key-file) and the config only stores the reference.
# A legacy flat {"base_url", "model", "api_key"} file migrates to the
# custom slot on read (write-back only on the next save).
# Env (ATLAS_LOCAL_BASE_URL / _MODEL / _API_KEY) overrides the resolved
# values; load_local_config surfaces which vars are set in
# "env_overrides" so UI/CLI can warn instead of overriding silently.
# ---------------------------------------------------------------------------
LOCAL_DEFAULT_BASE_URL = "http://127.0.0.1:8000/v1"
LOCAL_DEFAULT_MODEL = "local-model"
LOCAL_SOURCES = ("custom", "managed")
LOCAL_ENV_VARS = ("ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL",
                  "ATLAS_LOCAL_API_KEY")


def normalize_local_base_url(url: str) -> str:
    """Normalise a user-typed local URL to an OpenAI-style base.

    Accepts ``http://127.0.0.1:8000``, ``.../v1``, trailing slashes, and
    a bare ``host:port``. Returns ``scheme://host[:port][/path]/v1``.
    """
    u = (url or "").strip().rstrip("/")
    if not u:
        return LOCAL_DEFAULT_BASE_URL
    if "://" not in u:
        u = "http://" + u
    if not u.endswith("/v1"):
        u += "/v1"
    return u


def local_config_file(data_dir: str) -> Path:
    return Path(data_dir) / "local_data" / "config.json"


def _empty_managed() -> dict:
    return {"base_url": "", "model": "", "api_key_ref": "api_keys.txt",
            "runtime_version": ""}


def _normalise_slots(raw: dict) -> dict:
    """Raw file dict → schema-v2 slots (flat file migrates to custom)."""
    custom_raw = raw.get("custom") if isinstance(raw.get("custom"), dict) else None
    managed_raw = raw.get("managed") if isinstance(raw.get("managed"), dict) else None
    if custom_raw is None and managed_raw is None:
        # Legacy flat {base_url, model, api_key} (or empty/missing file).
        custom_raw = raw
        active = "custom"
    else:
        active = str(raw.get("active_source") or "custom").strip().lower()
        if active not in LOCAL_SOURCES:
            active = "custom"
    custom_raw = custom_raw or {}
    managed_raw = managed_raw or {}
    custom = {
        "base_url": normalize_local_base_url(str(custom_raw.get("base_url") or "")),
        "model": str(custom_raw.get("model") or "").strip() or LOCAL_DEFAULT_MODEL,
        "api_key": str(custom_raw.get("api_key") or "").strip(),
    }
    managed_url = str(managed_raw.get("base_url") or "").strip()
    managed = {
        "base_url": normalize_local_base_url(managed_url) if managed_url else "",
        "model": str(managed_raw.get("model") or "").strip(),
        "api_key_ref": str(managed_raw.get("api_key_ref") or "api_keys.txt").strip()
                       or "api_keys.txt",
        "runtime_version": str(managed_raw.get("runtime_version") or "").strip(),
    }
    return {"schema_version": 2, "active_source": active,
            "custom": custom, "managed": managed}


def _read_local_slots(data_dir: str) -> dict:
    """Stored slots only — no env, no write-back (migration is in-memory)."""
    try:
        raw = json.loads(local_config_file(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    return _normalise_slots(raw if isinstance(raw, dict) else {})


def _managed_api_key(data_dir: str, api_key_ref: str) -> str:
    """First non-empty line of the managed key file (ref may be absolute
    or relative to <data>/local_data/). Missing file → ''."""
    ref = Path(api_key_ref or "api_keys.txt")
    local_dir = (Path(data_dir) / "local_data").resolve()
    path = (ref if ref.is_absolute() else local_dir / ref).resolve()
    # A tampered config must not turn the key reader into an arbitrary
    # file read whose first line is then sent as a Bearer token.
    if local_dir not in path.parents and path.parent != local_dir:
        return ""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                return line.strip()
    except OSError:
        pass
    return ""


def resolve_local_source(data_dir: str, source: str,
                         slots: dict | None = None) -> dict:
    """Stored {base_url, model, api_key} for one slot (no env applied).

    Managed key is read from its api_key_ref file; an unconfigured
    managed slot resolves to the same defaults as custom.
    """
    if source not in LOCAL_SOURCES:
        raise ValueError(f"unknown local source: {source!r}")
    slots = slots if slots is not None else _read_local_slots(data_dir)
    slot = slots[source]
    if source == "managed":
        return {
            "base_url": slot["base_url"] or LOCAL_DEFAULT_BASE_URL,
            "model": slot["model"] or LOCAL_DEFAULT_MODEL,
            "api_key": _managed_api_key(data_dir, slot["api_key_ref"]),
        }
    return dict(slot)


def local_env_overrides() -> dict:
    """Which ATLAS_LOCAL_* vars are set. Values included except the key,
    which is masked — callers name the vars, never echo the secret."""
    out: dict = {}
    for name in LOCAL_ENV_VARS:
        value = os.environ.get(name)
        if value:
            out[name] = "********" if name == "ATLAS_LOCAL_API_KEY" else value
    return out


def load_local_config(data_dir: str) -> dict:
    """Two-source local config with the active slot resolved.

    Returns {schema_version, active_source, custom, managed,
    resolved{base_url, model, api_key}, env_overrides{...}} plus the
    resolved values mirrored at top level (base_url/model/api_key) for
    backward-compatible callers. Env overrides beat stored config in
    "resolved" only; the slots always show what is stored.
    """
    slots = _read_local_slots(data_dir)
    resolved = resolve_local_source(data_dir, slots["active_source"], slots)
    if _env("ATLAS_LOCAL_BASE_URL"):
        resolved["base_url"] = normalize_local_base_url(
            _env("ATLAS_LOCAL_BASE_URL"))
    if _env("ATLAS_LOCAL_MODEL"):
        resolved["model"] = _env("ATLAS_LOCAL_MODEL")
    if _env("ATLAS_LOCAL_API_KEY"):
        resolved["api_key"] = _env("ATLAS_LOCAL_API_KEY")
    return {**slots, "resolved": resolved,
            "env_overrides": local_env_overrides(), **resolved}


def _write_local_slots(data_dir: str, slots: dict) -> None:
    """Persist slots (0600 — custom slot may hold a key), atomically."""
    path = local_config_file(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(slots, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_custom_local_config(data_dir: str, base_url: str, model: str,
                             api_key: str = "", *,
                             activate: bool = True) -> dict:
    """Save the custom slot only — managed slot untouched.

    Activates custom by default (an explicit custom save means "use
    this"); pass activate=False to store without switching. Returns
    load_local_config() — check "env_overrides": while env vars are
    set the saved values will not take effect until they are unset.
    """
    slots = _read_local_slots(data_dir)
    slots["custom"] = {
        "base_url": normalize_local_base_url(base_url),
        "model": (model or "").strip() or LOCAL_DEFAULT_MODEL,
        "api_key": (api_key or "").strip(),
    }
    if activate:
        slots["active_source"] = "custom"
    _write_local_slots(data_dir, slots)
    return load_local_config(data_dir)


def save_managed_local_config(data_dir: str, base_url: str,
                              model: str = "",
                              api_key_ref: str = "api_keys.txt",
                              runtime_version: str = "", *,
                              activate: bool = False) -> dict:
    """Save the managed slot only — custom slot untouched.

    Does NOT activate by default: registration happens on explicit
    user select (plan §5.4), via activate=True or
    set_active_local_source(). Empty api_key_ref/runtime_version keep
    the previously stored values. Returns load_local_config().

    Also accepts a single payload dict as ``base_url``
    ({base_url, model, api_key_ref, runtime_version}) — the shape
    localmodels.runtime_manager.register_managed passes.
    """
    if isinstance(base_url, dict):
        payload = base_url
        base_url = str(payload.get("base_url") or "")
        model = str(payload.get("model") or model or "")
        api_key_ref = str(payload.get("api_key_ref") or api_key_ref)
        runtime_version = str(payload.get("runtime_version")
                              or runtime_version or "")
    slots = _read_local_slots(data_dir)
    prev = slots["managed"]
    slots["managed"] = {
        "base_url": normalize_local_base_url(base_url) if (base_url or "").strip() else "",
        "model": (model or "").strip(),
        "api_key_ref": (api_key_ref or "").strip() or prev["api_key_ref"],
        "runtime_version": (runtime_version or "").strip() or prev["runtime_version"],
    }
    if activate:
        slots["active_source"] = "managed"
    _write_local_slots(data_dir, slots)
    return load_local_config(data_dir)


def set_active_local_source(data_dir: str, source: str) -> dict:
    """Switch active_source without touching either slot."""
    if source not in LOCAL_SOURCES:
        raise ValueError(f"unknown local source: {source!r}")
    slots = _read_local_slots(data_dir)
    slots["active_source"] = source
    _write_local_slots(data_dir, slots)
    return load_local_config(data_dir)


def save_local_config(data_dir: str, base_url: str, model: str,
                      api_key: str = "") -> dict:
    """Backward-compat wrapper: save + activate the custom slot.

    Returns the flat saved {base_url, model, api_key} as before; the
    managed slot is preserved.
    """
    cfg = save_custom_local_config(data_dir, base_url, model, api_key)
    return dict(cfg["custom"])


PAID_PROVIDER_SPECS: tuple[dict, ...] = (
    dict(name="openai", display_name="OpenAI", description="GPT models — PAID, billed to your OpenAI account.",
         base_url="https://api.openai.com/v1", default_model="gpt-6.2-sol", key_prefix="sk-", native_messages=False),
    dict(name="anthropic", display_name="Anthropic", description="Claude models — PAID, billed to your Anthropic account.",
         base_url="https://api.anthropic.com/v1", default_model="claude-sonnet-5-6", key_prefix="sk-ant-",
         native_messages=True, auth_mode="anthropic"),
    dict(name="google", display_name="Google", description="Gemini models — PAID beyond any Google free quota.",
         base_url="https://generativelanguage.googleapis.com/v1beta/openai", default_model="gemini-3.8-flash",
         key_prefix="", native_messages=False),
    dict(name="xai", display_name="xAI", description="Grok models — PAID, billed to your xAI account.",
         base_url="https://api.x.ai/v1", default_model="grok-4.7", key_prefix="xai-", native_messages=False),
    dict(name="deepseek", display_name="DeepSeek", description="DeepSeek models — PAID, billed to your DeepSeek account.",
         base_url="https://api.deepseek.com", default_model="deepseek-flash", key_prefix="sk-",
         native_messages=True, messages_base_url="https://api.deepseek.com/anthropic", messages_path="/v1/messages"),
    dict(name="zai", display_name="Z.ai", description="GLM models — PAID / Coding Plan, billed to your Z.ai account.",
         base_url="https://api.z.ai/api/paas/v4", default_model="glm-5.3", key_prefix="",
         native_messages=True, messages_base_url="https://api.z.ai/api/anthropic", messages_path="/v1/messages"),
    dict(name="moonshot", display_name="Moonshot", description="Kimi models — PAID, billed to your Moonshot account.",
         base_url="https://api.moonshot.ai/v1", default_model="kimi-k3.1-pro", key_prefix="sk-",
         native_messages=True, messages_base_url="https://api.moonshot.ai/anthropic", messages_path="/v1/messages"),
    dict(name="minimax", display_name="MiniMax", description="MiniMax models — PAID, billed to your MiniMax account.",
         base_url="https://api.minimax.io/v1", default_model="MiniMax-M4", key_prefix="",
         native_messages=True, messages_base_url="https://api.minimax.io/anthropic", messages_path="/v1/messages"),
    dict(name="alibaba", display_name="Alibaba", description="Qwen models — PAID, billed to Alibaba Cloud Model Studio.",
         base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1", default_model="qwen3.8-max", key_prefix="sk-",
         native_messages=True, messages_base_url="https://dashscope-intl.aliyuncs.com/apps/anthropic",
         messages_path="/v1/messages"),
    dict(name="mistral", display_name="Mistral", description="Mistral models — PAID, billed to your Mistral account.",
         base_url="https://api.mistral.ai/v1", default_model="mistral-large-latest", key_prefix="", native_messages=False),
    dict(name="cohere", display_name="Cohere", description="Command models — PAID beyond any trial limits.",
         base_url="https://api.cohere.ai/compatibility/v1", default_model="command-a-plus-05-2026",
         key_prefix="", native_messages=False),
)
PAID_PROVIDER_NAMES: tuple[str, ...] = tuple(s["name"] for s in PAID_PROVIDER_SPECS)
PROVIDER_ALIASES = {"nv": "nvidia", "or": "openrouter", "gemini": "google",
                    "kimi": "moonshot", "qwen": "alibaba", "grok": "xai",
                    "claude": "anthropic", "gpt": "openai"}


def normalize_provider(name: str) -> str:
    slug = (name or "").strip().lower()
    return PROVIDER_ALIASES.get(slug, slug)


def auth_headers(cfg: ProviderConfig, key: str | None) -> dict[str, str]:
    """Correct upstream auth headers for a provider/key pair."""
    if not key or cfg.auth_mode == "none":
        return {}
    if cfg.auth_mode == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01"}
    return {"Authorization": f"Bearer {key}"}


def build_providers(data_dir: str) -> dict[str, ProviderConfig]:
    """Build the provider registry for *data_dir* (canonical user-data dir).

    ``data_dir`` is the one canonical location (``ATLAS_DATA_DIR`` or
    ``<repo>/data``) — every provider path derives from it, so npm and
    GitHub installs agree and no home-directory path is ever hard-coded.
    Env overrides mirror the historical config.py names exactly.
    """
    base = Path(data_dir)

    openrouter_base = _env(
        "ATLAS_OPENROUTER_BASE_URL",
        _env("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
    )
    openrouter = ProviderConfig(
        name="openrouter",
        base_url=openrouter_base,
        key_prefix="sk-",
        default_model=_env(
            "ATLAS_OPENROUTER_MODEL",
            _env("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free"),
        ),
        key_file=_env(
            "ATLAS_OPENROUTER_KEYS_FILE",
            _env("KEY_FILE", str(base / "openrouter_data" / "openroute_keys.txt")),
        ),
        key_label="OpenRouter",
        native_messages=True,
    )

    nvidia = ProviderConfig(
        name="nvidia",
        base_url=_env("ATLAS_NV_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        key_prefix="nvapi-",
        default_model=_env("ATLAS_NV_MODEL", "nvidia/llama-3.3-70b-instruct"),
        key_file=_env("ATLAS_NV_KEYS_FILE", str(base / "nvda_data" / "keys.txt")),
        key_label="NVIDIA",
        behavior_profile="nvidia",
        native_messages=False,
        strict_param_compat=True,
        free_tier_always=True,
    )

    # Groq: OpenAI-compatible hosted inference with a genuine free
    # plan, but small per-model limits (approx 10 RPM / 100 RPD /
    # 8K TPM / 200K TPD). That makes it a fast small-context lane,
    # never a huge-context lane; preview models and limits may
    # change. Keys come from console.groq.com/keys. No native
    # Anthropic /messages endpoint, so Atlas translates Anthropic
    # bodies to chat/completions (tool calls and streaming included).
    groq = ProviderConfig(
        name="groq",
        base_url=_env("ATLAS_GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
        key_prefix="gsk_",
        default_model=_env("ATLAS_GROQ_MODEL", "openai/gpt-oss-120b"),
        key_file=_env(
            "ATLAS_GROQ_KEYS_FILE", str(base / "groq_data" / "keys.txt")),
        key_label="Groq",
        display_name="Groq",
        description=(
            "Free tier with small limits (approx 10 RPM / 100 RPD / "
            "8K TPM / 200K TPD per model): not for huge contexts, and "
            "preview models/limits may change. "
            "Key: console.groq.com/keys."),
        category="free", tier="free",
        behavior_profile="openrouter",
        native_messages=False,
        strict_param_compat=False,
        free_tier_always=True,
        free_tier_models=(
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "qwen/qwen3.8-27b",
        ),
    )

    # Kilo: official documented gateway. Anonymous access is supported for
    # free models (ids ending in ":free" plus the kilo-auto/* routers);
    # no API key exists to configure, and no Authorization header is sent.
    # The default model is the free-tier auto-router alias — the setup
    # wizard / `atlas switch` let the user pin a specific :free model via
    # runtime_provider.json, which overrides this at config resolution.
    kilo = ProviderConfig(
        name="kilo",
        base_url=_env("ATLAS_KILO_BASE_URL", "https://ai-gateway.kilo.ai/api/v1"),
        key_prefix="",
        default_model=_env("ATLAS_KILO_MODEL", "kilo-auto/free"),
        key_file=str(base / "kilo_data" / "keys.txt"),
        key_label="Kilo",
        category="no_api_key", tier="no_api_key",
        behavior_profile="kilo",
        native_messages=False,
        requires_key=False,
        auth_mode="none",
        free_tier_always=True,
    )

    # Dahl Inference: OpenRouter-style API-key gateway to the Gonka
    # network. Trial credits/prepaid, NOT permanent free: $0.02 per
    # 1M tokens prepaid, a 100M one-time signup grant allocated to
    # the key, and free signup/guest keys expire after 7 days
    # without a request unless topped up. Requests may be served by
    # decentralised operators and paid traffic gets priority, so
    # capacity 429s are expected. It follows OpenRouter's tolerant
    # body handling, never NVIDIA's strict param-stripping. Dahl has
    # no native Anthropic /messages endpoint (verified 404), so
    # Atlas translates Anthropic bodies to chat/completions.
    dahl = ProviderConfig(
        name="dahl",
        base_url=_env("ATLAS_DAHL_BASE_URL", "https://inference.dahl.global/v1"),
        key_prefix="dahl_",
        default_model=_env(
            "ATLAS_DAHL_MODEL", "deepseek-ai/DeepSeek-V4-Flash-0731"),
        key_file=_env(
            "ATLAS_DAHL_KEYS_FILE", str(base / "dahl_data" / "keys.txt")),
        key_label="Dahl",
        display_name="Dahl",
        description=(
            "Trial credits/prepaid, not permanent free: $0.02 per 1M "
            "tokens prepaid; 100M one-time signup grant allocated to "
            "the key; free signup/guest keys expire after 7 days "
            "without a request unless topped up. Decentralised "
            "operators; paid traffic gets priority (expect 429s)."),
        category="paid", tier="paid",
        behavior_profile="openrouter",
        native_messages=False,
        strict_param_compat=False,
        free_tier_always=False,
        free_tier_models=(),
        fallback_models=(
            "deepseek-ai/DeepSeek-V4-Flash-0731",
            "zai-org/GLM-5.3-Flash",
            "MiniMaxAI/MiniMax-M2.7",
        ),
    )

    # Inferaft: OpenRouter-style API-key gateway built for coding
    # harnesses. Native Anthropic /v1/messages verified live.
    # Credits or a plan are required: the free daily text tokens
    # ended 2026-12-30, so usage runs on prepaid credits, a plan or
    # a pass. Never an Auto-Free/free-only candidate.
    inferaft = ProviderConfig(
        name="inferaft",
        base_url=_env("ATLAS_INFERAFT_BASE_URL", "https://inferaft.com/v1"),
        key_prefix="rl_",
        default_model=_env("ATLAS_INFERAFT_MODEL", "deepseek-v4.1-flash"),
        key_file=_env(
            "ATLAS_INFERAFT_KEYS_FILE", str(base / "inferaft_data" / "keys.txt")),
        key_label="Inferaft",
        display_name="Inferaft",
        description=(
            "Credits or plan required: free daily text tokens ended "
            "2026-12-30; use prepaid credits, a plan or a pass."),
        category="paid", tier="paid",
        behavior_profile="openrouter",
        native_messages=True,
        strict_param_compat=False,
        free_tier_always=False,
        free_tier_models=(),
    )

    providers = {"openrouter": openrouter, "nvidia": nvidia, "groq": groq,
                 "kilo": kilo, "dahl": dahl, "inferaft": inferaft}
    for spec in PAID_PROVIDER_SPECS:
        slug = spec["name"]
        env = slug.upper()
        providers[slug] = ProviderConfig(
            name=slug,
            base_url=_env(f"ATLAS_{env}_BASE_URL", spec["base_url"]),
            key_prefix=spec["key_prefix"],
            default_model=_env(f"ATLAS_{env}_MODEL", spec["default_model"]),
            key_file=_env(f"ATLAS_{env}_KEYS_FILE",
                          str(base / f"{slug}_data" / "keys.txt")),
            key_label=spec["display_name"],
            display_name=spec["display_name"],
            description=spec["description"],
            category="paid", tier="paid", behavior_profile="paid",
            native_messages=spec["native_messages"],
            auth_mode=spec.get("auth_mode", "bearer"),
            messages_base_url=_env(
                f"ATLAS_{env}_MESSAGES_BASE_URL",
                spec.get("messages_base_url", "")),
            messages_path=spec.get("messages_path", "/messages"),
            strict_param_compat=False, free_tier_always=False,
            free_tier_models=(),
        )


    # Local models: active slot of the two-source config (custom URL
    # server or Atlas-managed llama-server), env overrides applied.
    # OpenRouter-style tolerant translation, no native /messages, no key
    # pool/rotation/cooldown — one endpoint, optional single key.
    local_cfg = load_local_config(data_dir)["resolved"]
    local = ProviderConfig(
        name="local",
        base_url=local_cfg["base_url"],
        key_prefix="",
        default_model=local_cfg["model"],
        key_file=str(base / "local_data" / "keys.txt"),
        key_label="Local model",
        display_name="Local model",
        description="Your own server — give Atlas its URL.",
        category="local", tier="local",
        behavior_profile="openrouter",
        native_messages=False,
        strict_param_compat=False,
        free_tier_always=False,
        requires_key=False,
        auth_mode="optional_bearer",
        api_key=local_cfg["api_key"],
    )

    providers["local"] = local
    return providers


__all__ = ["ProviderConfig", "build_providers", "PAID_PROVIDER_SPECS",
           "PAID_PROVIDER_NAMES", "PROVIDER_ALIASES", "normalize_provider",
           "auth_headers", "normalize_local_base_url",
           "load_local_config", "save_local_config", "local_config_file",
           "save_custom_local_config", "save_managed_local_config",
           "set_active_local_source", "resolve_local_source",
           "local_env_overrides", "LOCAL_SOURCES", "LOCAL_ENV_VARS",
           "LOCAL_DEFAULT_BASE_URL", "LOCAL_DEFAULT_MODEL"]
