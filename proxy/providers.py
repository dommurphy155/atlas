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
                      purposes (NVIDIA worker cap; Kilo per-IP quota).
                      OpenRouter decides per-model via the ``:free``
                      suffix instead.
  default_key         Fallback Bearer key sent when the key file is
                      empty (OpenCode anonymous tier sends "public").
                      Real keys in the key file replace it.
  extra_headers       Per-provider upstream headers merged over the
                      global defaults in ProxyCore._headers (OpenCode
                      client-identity + attribution headers).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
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
    default_key: str = ""
    extra_headers: dict[str, str] = field(default_factory=dict)
    # Emit per-request session identity headers (OpenCode Zen expects the
    # CLI's session family: x-opencode-session / x-session-affinity /
    # X-Session-Id / x-opencode-request, fresh ids per request).
    session_headers: bool = False

    @property
    def chat_url(self) -> str:
        return f"{self.base_url}{self.chat_path}"

    @property
    def messages_url(self) -> str:
        return f"{self.base_url}{self.messages_path}"

    @property
    def models_url(self) -> str:
        return f"{self.base_url}{self.models_path}"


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
        native_messages=False,
        strict_param_compat=True,
        free_tier_always=True,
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
        native_messages=False,
        requires_key=False,
        auth_mode="none",
        free_tier_always=True,
    )

    # OpenCode Zen (opencode.ai): the official opencode gateway. The
    # anonymous free tier authenticates with the literal key "public"
    # and serves only zero-cost models (catalogue rotates; ~11 of 130
    # verified $0 on 2026-12-16). Real Console keys (oc_sk_…) unlock
    # paid/Go models when present in the key file — anonymous "public"
    # is the fallback, never mixed once real keys exist.
    #
    # Default upstream is the LOCAL BUN RELAY (relay/opencode_relay.ts),
    # supervised by the proxy as a sidecar child (proxy/opencode_sidecar.py
    # — no separate service to manage; the standalone
    # atlas-opencode-relay.service unit still works for debugging),
    # not opencode.ai directly: during a
    # capture session on 2026-12-16 the identical request (headers+body)
    # returned 200 through Bun and 429 through curl/node/python from the
    # same IP — the free tier is gated tighter than headers alone, and
    # the relay re-emits every request with the real CLI's transport AND
    # full v2 identity (UA opencode/<channel>/<ver>/cli + x-opencode-*
    # session family). Direct base_url still works for paid Console
    # keys (no transport gate observed on those).
    opencode = ProviderConfig(
        name="opencode",
        base_url=_env(
            "ATLAS_OPENCODE_BASE_URL",
            "http://127.0.0.1:8790/v1",
        ),
        key_prefix="oc_sk_",
        default_model=_env("ATLAS_OPENCODE_MODEL", "deepseek-v4.1-flash-free"),
        key_file=str(base / "opencode_data" / "keys.txt"),
        key_label="OpenCode",
        native_messages=False,
        default_key="public",
        free_tier_always=True,
        session_headers=True,
        extra_headers={
            "User-Agent": _env(
                "ATLAS_OPENCODE_UA", "opencode/latest/2.5.1/cli"
            ),
            "x-opencode-client": "cli",
        },
    )

    return {"openrouter": openrouter, "nvidia": nvidia, "kilo": kilo,
            "opencode": opencode}


__all__ = ["ProviderConfig", "build_providers"]
