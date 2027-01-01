//! Provider registry: catalogue, base URLs, auth/attribution headers and
//! the two-source local-model config shapes.
//!
//! Rust port of `proxy/providers.py` (plus the header helpers from
//! `proxy/routes.py` and the free-tier check from `proxy/proxy.py`).
//!
//! Everything here is pure: environment lookup and local-config file IO
//! are supplied by the caller. `build_providers_with` takes an env getter
//! and an already-resolved local config, mirroring how Python's
//! `build_providers(data_dir)` reads `os.environ` and
//! `load_local_config(data_dir)["resolved"]`. The coordinator owns
//! reading `local_data/config.json` (0600, atomic replace), resolving the
//! managed key file with the path-traversal guard, and hot reload.
//!
//! Coordinator wiring: `pub mod providers;` in the crate root. Only
//! `serde_json` is required by this module.

use serde_json::{json, Map, Value};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

/// One upstream provider row. Field-for-field mirror of Python's frozen
/// `ProviderConfig` dataclass; behaviour is data, not code paths.
#[derive(Debug, Clone, PartialEq)]
pub struct ProviderConfig {
    pub name: String,
    pub base_url: String,
    pub key_prefix: String,
    pub default_model: String,
    pub key_file: String,
    pub key_label: String,
    pub chat_path: String,
    pub messages_path: String,
    pub models_path: String,
    /// False = keyless serving (Kilo anonymous, local).
    pub requires_key: bool,
    /// "bearer" | "none" | "anthropic" | "optional_bearer".
    pub auth_mode: String,
    /// True when the upstream exposes a native Anthropic /messages.
    pub native_messages: bool,
    /// True = strict NVIDIA body-folding pass applies (NVIDIA only).
    pub strict_param_compat: bool,
    /// True = every model is free-tier for concurrency purposes.
    pub free_tier_always: bool,
    /// "free" | "no_api_key" | "paid" | "local".
    pub category: String,
    /// Rule family: "openrouter" | "nvidia" | "kilo" | "paid".
    pub behavior_profile: String,
    pub free_tier_models: Vec<String>,
    /// Catalogue models force-default must not replace (Dahl sibling
    /// fallback, Groq picker choices). Not a free-tier signal.
    pub force_default_exempt_models: Vec<String>,
    pub tier: String,
    pub display_name: String,
    pub description: String,
    pub messages_base_url: String,
    /// Local provider only: optional single key, no pool.
    pub api_key: String,
}

impl ProviderConfig {
    fn new(
        name: &str,
        base_url: &str,
        key_prefix: &str,
        default_model: &str,
        key_file: String,
        key_label: &str,
    ) -> Self {
        ProviderConfig {
            name: name.to_string(),
            base_url: base_url.to_string(),
            key_prefix: key_prefix.to_string(),
            default_model: default_model.to_string(),
            key_file,
            key_label: key_label.to_string(),
            chat_path: "/chat/completions".to_string(),
            messages_path: "/messages".to_string(),
            models_path: "/models".to_string(),
            requires_key: true,
            auth_mode: "bearer".to_string(),
            native_messages: true,
            strict_param_compat: false,
            free_tier_always: false,
            category: "free".to_string(),
            behavior_profile: "openrouter".to_string(),
            free_tier_models: Vec::new(),
            force_default_exempt_models: Vec::new(),
            tier: "free".to_string(),
            display_name: String::new(),
            description: String::new(),
            messages_base_url: String::new(),
            api_key: String::new(),
        }
    }

    pub fn chat_url(&self) -> String {
        format!("{}{}", self.base_url, self.chat_path)
    }

    pub fn messages_url(&self) -> String {
        let base = if self.messages_base_url.is_empty() {
            &self.base_url
        } else {
            &self.messages_base_url
        };
        format!("{}{}", base, self.messages_path)
    }

    /// Upstream URL for an Anthropic /messages client request: native
    /// messages endpoint when the provider has one, else the chat URL
    /// (the body is translated). Mirrors `config.get_messages_url`.
    pub fn messages_client_url(&self) -> String {
        if self.native_messages {
            self.messages_url()
        } else {
            self.chat_url()
        }
    }

    pub fn models_url(&self) -> String {
        format!("{}{}", self.base_url, self.models_path)
    }

    pub fn label(&self) -> &str {
        if self.display_name.is_empty() {
            &self.key_label
        } else {
            &self.display_name
        }
    }

    /// True if this provider uses an OpenAI-format API without native
    /// /messages, so Anthropic bodies/responses must be translated.
    pub fn is_openai_compatible(&self) -> bool {
        !self.native_messages
    }

    /// Correct upstream auth headers for a provider/key pair.
    /// Mirrors `providers.auth_headers`: no key or auth_mode "none"
    /// sends nothing; "anthropic" sends x-api-key + anthropic-version;
    /// everything else (incl. local "optional_bearer") is Bearer.
    pub fn auth_headers(&self, key: Option<&str>) -> Vec<(String, String)> {
        auth_headers(self, key)
    }

    /// Free-tier test for concurrency capping. Mirrors
    /// `proxy._is_free_tier_model`: free_tier_always providers always;
    /// else explicit catalogue membership or the `:free` suffix.
    pub fn is_free_tier_model(&self, model: &str) -> bool {
        if self.category == "paid" {
            // Credits/prepaid lanes (Inferaft, Dahl) are never
            // free-tier, whatever a stale model id suffix says.
            return false;
        }
        if self.free_tier_always {
            return true;
        }
        if self.free_tier_models.iter().any(|m| m == model) {
            return true;
        }
        model.ends_with(":free")
    }

    /// JSON shape for dashboard/CLI catalogue consumers.
    pub fn to_json(&self) -> Value {
        json!({
            "name": self.name,
            "base_url": self.base_url,
            "chat_url": self.chat_url(),
            "messages_url": self.messages_url(),
            "models_url": self.models_url(),
            "key_prefix": self.key_prefix,
            "default_model": self.default_model,
            "key_file": self.key_file,
            "key_label": self.key_label,
            "label": self.label(),
            "requires_key": self.requires_key,
            "auth_mode": self.auth_mode,
            "native_messages": self.native_messages,
            "strict_param_compat": self.strict_param_compat,
            "free_tier_always": self.free_tier_always,
            "category": self.category,
            "behavior_profile": self.behavior_profile,
            "free_tier_models": self.free_tier_models,
            "force_default_exempt_models": self.force_default_exempt_models,
            "tier": self.tier,
            "display_name": self.display_name,
            "description": self.description,
        })
    }
}

pub fn auth_headers(cfg: &ProviderConfig, key: Option<&str>) -> Vec<(String, String)> {
    let key = match key {
        Some(k) if !k.is_empty() => k,
        _ => return Vec::new(),
    };
    if cfg.auth_mode == "none" {
        return Vec::new();
    }
    if cfg.auth_mode == "anthropic" {
        return vec![
            ("x-api-key".to_string(), key.to_string()),
            ("anthropic-version".to_string(), "2023-06-01".to_string()),
        ];
    }
    vec![("Authorization".to_string(), format!("Bearer {}", key))]
}

/// Recognized agentic-harness referer injected when the client sends no
/// OpenRouter attribution of its own (routes.py).
pub const RECOGNIZED_HARNESS_REFERER: &str = "https://hermes-agent.nousresearch.com";

/// Forward genuine client OpenRouter attribution; inject the recognized
/// harness referer when the client sent none. `client_headers` keys are
/// matched case-insensitively. Only call this when OpenRouter is the
/// upstream (see `attribution_headers`).
pub fn openrouter_attribution_headers(
    client_headers: &[(String, String)],
) -> Vec<(String, String)> {
    let allowed = [
        ("http-referer", "HTTP-Referer"),
        ("x-title", "X-Title"),
        ("x-openrouter-categories", "X-OpenRouter-Categories"),
    ];
    let mut out: Vec<(String, String)> = Vec::new();
    for (incoming, outgoing) in allowed {
        if let Some((_, v)) = client_headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(incoming))
        {
            out.push((outgoing.to_string(), v.clone()));
        }
    }
    if out.is_empty() {
        out.push((
            "HTTP-Referer".to_string(),
            RECOGNIZED_HARNESS_REFERER.to_string(),
        ));
    }
    out
}

/// OpenRouter attribution only when OpenRouter is the upstream. A routed
/// request to another provider must not present the harness referer.
/// `routed_provider` is None for the unrouted (active provider) path,
/// which keeps the historical behaviour.
pub fn attribution_headers(
    client_headers: &[(String, String)],
    routed_provider: Option<&str>,
) -> Vec<(String, String)> {
    if let Some(p) = routed_provider {
        if normalize_provider(p) != "openrouter" {
            return Vec::new();
        }
    }
    openrouter_attribution_headers(client_headers)
}

/// Anthropic headers for a native /messages upstream: forward the
/// client's anthropic-version/beta, defaulting version to 2023-06-01.
pub fn anthropic_headers(client_headers: &[(String, String)]) -> Vec<(String, String)> {
    let get = |name: &str| {
        client_headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.clone())
    };
    let mut out = vec![(
        "anthropic-version".to_string(),
        get("anthropic-version").unwrap_or_else(|| "2023-06-01".to_string()),
    )];
    if let Some(beta) = get("anthropic-beta") {
        out.push(("anthropic-beta".to_string(), beta));
    }
    out
}

/// SSE response headers for a streamed upstream reply (streaming.py):
/// strip hop-by-hop/content headers from the upstream set, then pin the
/// event-stream content type, no-cache, no buffering, request id.
pub fn stream_response_headers(
    upstream_headers: &[(String, String)],
    request_id: &str,
) -> Vec<(String, String)> {
    let drop = [
        "transfer-encoding",
        "content-encoding",
        "content-length",
        "connection",
        "content-type",
        "cache-control",
        "x-accel-buffering",
        "x-request-id",
    ];
    let mut out: Vec<(String, String)> = upstream_headers
        .iter()
        .filter(|(k, _)| !drop.iter().any(|d| k.eq_ignore_ascii_case(d)))
        .cloned()
        .collect();
    out.push((
        "content-type".to_string(),
        "text/event-stream; charset=utf-8".to_string(),
    ));
    out.push((
        "cache-control".to_string(),
        "no-cache, no-transform".to_string(),
    ));
    out.push(("x-accel-buffering".to_string(), "no".to_string()));
    out.push(("connection".to_string(), "keep-alive".to_string()));
    out.push(("x-request-id".to_string(), request_id.to_string()));
    out
}

// ---------------------------------------------------------------------------
// Local model provider: two sources, one active, never clobbering.
// Pure shapes/transforms only; file IO stays with the coordinator.
// ---------------------------------------------------------------------------

pub const LOCAL_DEFAULT_BASE_URL: &str = "http://127.0.0.1:8000/v1";
pub const LOCAL_DEFAULT_MODEL: &str = "local-model";
pub const LOCAL_SOURCES: [&str; 2] = ["custom", "managed"];
pub const LOCAL_ENV_VARS: [&str; 3] = [
    "ATLAS_LOCAL_BASE_URL",
    "ATLAS_LOCAL_MODEL",
    "ATLAS_LOCAL_API_KEY",
];

/// Normalise a user-typed local URL to an OpenAI-style base:
/// accepts host:port, missing scheme, trailing slashes, optional /v1.
pub fn normalize_local_base_url(url: &str) -> String {
    let mut u = url.trim().trim_end_matches('/').to_string();
    if u.is_empty() {
        return LOCAL_DEFAULT_BASE_URL.to_string();
    }
    if !u.contains("://") {
        u = format!("http://{}", u);
    }
    if !u.ends_with("/v1") {
        u.push_str("/v1");
    }
    u
}

pub fn local_config_file(data_dir: &Path) -> PathBuf {
    data_dir.join("local_data").join("config.json")
}

#[derive(Debug, Clone, PartialEq)]
pub struct LocalCustomSlot {
    pub base_url: String,
    pub model: String,
    pub api_key: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct LocalManagedSlot {
    pub base_url: String,
    pub model: String,
    pub api_key_ref: String,
    pub runtime_version: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct LocalSlots {
    pub active_source: String,
    pub custom: LocalCustomSlot,
    pub managed: LocalManagedSlot,
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct LocalResolved {
    pub base_url: String,
    pub model: String,
    pub api_key: String,
}

fn str_field(obj: Option<&Map<String, Value>>, key: &str) -> String {
    obj.and_then(|o| o.get(key))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string()
}

/// Raw config-file JSON to schema-v2 slots. A legacy flat
/// {base_url, model, api_key} file migrates to the custom slot.
pub fn normalise_local_slots(raw: &Value) -> LocalSlots {
    let root = raw.as_object();
    let custom_raw = root
        .and_then(|o| o.get("custom"))
        .and_then(|v| v.as_object());
    let managed_raw = root
        .and_then(|o| o.get("managed"))
        .and_then(|v| v.as_object());
    let (custom_src, active) = if custom_raw.is_none() && managed_raw.is_none() {
        (root, "custom".to_string())
    } else {
        let mut a = str_field(root, "active_source").trim().to_lowercase();
        if !LOCAL_SOURCES.contains(&a.as_str()) {
            a = "custom".to_string();
        }
        (custom_raw, a)
    };
    let model = str_field(custom_src, "model").trim().to_string();
    let custom = LocalCustomSlot {
        base_url: normalize_local_base_url(&str_field(custom_src, "base_url")),
        model: if model.is_empty() {
            LOCAL_DEFAULT_MODEL.to_string()
        } else {
            model
        },
        api_key: str_field(custom_src, "api_key").trim().to_string(),
    };
    let managed_url = str_field(managed_raw, "base_url").trim().to_string();
    let api_key_ref = str_field(managed_raw, "api_key_ref").trim().to_string();
    let managed = LocalManagedSlot {
        base_url: if managed_url.is_empty() {
            String::new()
        } else {
            normalize_local_base_url(&managed_url)
        },
        model: str_field(managed_raw, "model").trim().to_string(),
        api_key_ref: if api_key_ref.is_empty() {
            "api_keys.txt".to_string()
        } else {
            api_key_ref
        },
        runtime_version: str_field(managed_raw, "runtime_version").trim().to_string(),
    };
    LocalSlots {
        active_source: active,
        custom,
        managed,
    }
}

impl LocalSlots {
    /// Schema-v2 JSON for persistence (coordinator writes it 0600).
    pub fn to_json(&self) -> Value {
        json!({
            "schema_version": 2,
            "active_source": self.active_source,
            "custom": {
                "base_url": self.custom.base_url,
                "model": self.custom.model,
                "api_key": self.custom.api_key,
            },
            "managed": {
                "base_url": self.managed.base_url,
                "model": self.managed.model,
                "api_key_ref": self.managed.api_key_ref,
                "runtime_version": self.managed.runtime_version,
            },
        })
    }

    /// Stored {base_url, model, api_key} for one slot, no env applied.
    /// `managed_api_key` is the first line of the managed key file as
    /// read by the coordinator (with its path guard); ignored for
    /// custom. An unconfigured managed slot resolves to custom defaults.
    pub fn resolve_source(
        &self,
        source: &str,
        managed_api_key: &str,
    ) -> Result<LocalResolved, String> {
        match source {
            "custom" => Ok(LocalResolved {
                base_url: self.custom.base_url.clone(),
                model: self.custom.model.clone(),
                api_key: self.custom.api_key.clone(),
            }),
            "managed" => Ok(LocalResolved {
                base_url: if self.managed.base_url.is_empty() {
                    LOCAL_DEFAULT_BASE_URL.to_string()
                } else {
                    self.managed.base_url.clone()
                },
                model: if self.managed.model.is_empty() {
                    LOCAL_DEFAULT_MODEL.to_string()
                } else {
                    self.managed.model.clone()
                },
                api_key: managed_api_key.to_string(),
            }),
            other => Err(format!("unknown local source: {:?}", other)),
        }
    }

    pub fn save_custom(&mut self, base_url: &str, model: &str, api_key: &str, activate: bool) {
        self.custom = LocalCustomSlot {
            base_url: normalize_local_base_url(base_url),
            model: {
                let m = model.trim();
                if m.is_empty() {
                    LOCAL_DEFAULT_MODEL.to_string()
                } else {
                    m.to_string()
                }
            },
            api_key: api_key.trim().to_string(),
        };
        if activate {
            self.active_source = "custom".to_string();
        }
    }

    /// Save the managed slot only. Does not activate unless asked.
    /// Empty api_key_ref/runtime_version keep previously stored values.
    pub fn save_managed(
        &mut self,
        base_url: &str,
        model: &str,
        api_key_ref: &str,
        runtime_version: &str,
        activate: bool,
    ) {
        let prev_ref = self.managed.api_key_ref.clone();
        let prev_ver = self.managed.runtime_version.clone();
        self.managed = LocalManagedSlot {
            base_url: if base_url.trim().is_empty() {
                String::new()
            } else {
                normalize_local_base_url(base_url)
            },
            model: model.trim().to_string(),
            api_key_ref: {
                let r = api_key_ref.trim();
                if r.is_empty() {
                    prev_ref
                } else {
                    r.to_string()
                }
            },
            runtime_version: {
                let v = runtime_version.trim();
                if v.is_empty() {
                    prev_ver
                } else {
                    v.to_string()
                }
            },
        };
        if activate {
            self.active_source = "managed".to_string();
        }
    }

    pub fn set_active_source(&mut self, source: &str) -> Result<(), String> {
        if !LOCAL_SOURCES.contains(&source) {
            return Err(format!("unknown local source: {:?}", source));
        }
        self.active_source = source.to_string();
        Ok(())
    }
}

/// Which ATLAS_LOCAL_* vars are set. The key value is masked; callers
/// name the vars, never echo the secret.
pub fn local_env_overrides(env: &dyn Fn(&str) -> Option<String>) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    for name in LOCAL_ENV_VARS {
        if let Some(v) = env(name) {
            if !v.is_empty() {
                out.insert(
                    name.to_string(),
                    if name == "ATLAS_LOCAL_API_KEY" {
                        "********".to_string()
                    } else {
                        v
                    },
                );
            }
        }
    }
    out
}

/// Active slot resolved with env overrides applied (env beats stored).
pub fn resolve_local_config(
    slots: &LocalSlots,
    managed_api_key: &str,
    env: &dyn Fn(&str) -> Option<String>,
) -> LocalResolved {
    let mut resolved = slots
        .resolve_source(&slots.active_source, managed_api_key)
        .unwrap_or_default();
    if let Some(u) = env("ATLAS_LOCAL_BASE_URL").filter(|v| !v.is_empty()) {
        resolved.base_url = normalize_local_base_url(&u);
    }
    if let Some(m) = env("ATLAS_LOCAL_MODEL").filter(|v| !v.is_empty()) {
        resolved.model = m;
    }
    if let Some(k) = env("ATLAS_LOCAL_API_KEY").filter(|v| !v.is_empty()) {
        resolved.api_key = k;
    }
    resolved
}

/// Full load_local_config JSON shape: slots + resolved + env_overrides,
/// with resolved mirrored at top level for backward-compatible callers.
pub fn local_config_json(
    slots: &LocalSlots,
    managed_api_key: &str,
    env: &dyn Fn(&str) -> Option<String>,
) -> Value {
    let resolved = resolve_local_config(slots, managed_api_key, env);
    let mut out = slots.to_json();
    let obj = out.as_object_mut().expect("slots json is object");
    obj.insert(
        "resolved".to_string(),
        json!({
            "base_url": resolved.base_url,
            "model": resolved.model,
            "api_key": resolved.api_key,
        }),
    );
    obj.insert("env_overrides".to_string(), json!(local_env_overrides(env)));
    obj.insert("base_url".to_string(), json!(resolved.base_url));
    obj.insert("model".to_string(), json!(resolved.model));
    obj.insert("api_key".to_string(), json!(resolved.api_key));
    out
}

// ---------------------------------------------------------------------------
// Paid provider catalogue (providers.PAID_PROVIDER_SPECS, verbatim).
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct PaidProviderSpec {
    pub name: &'static str,
    pub display_name: &'static str,
    pub description: &'static str,
    pub base_url: &'static str,
    pub default_model: &'static str,
    pub key_prefix: &'static str,
    pub native_messages: bool,
    pub auth_mode: &'static str,
    pub messages_base_url: &'static str,
    pub messages_path: &'static str,
}

const fn paid(
    name: &'static str,
    display_name: &'static str,
    description: &'static str,
    base_url: &'static str,
    default_model: &'static str,
    key_prefix: &'static str,
    native_messages: bool,
) -> PaidProviderSpec {
    PaidProviderSpec {
        name,
        display_name,
        description,
        base_url,
        default_model,
        key_prefix,
        native_messages,
        auth_mode: "bearer",
        messages_base_url: "",
        messages_path: "/messages",
    }
}

const fn paid_native(
    name: &'static str,
    display_name: &'static str,
    description: &'static str,
    base_url: &'static str,
    default_model: &'static str,
    key_prefix: &'static str,
    messages_base_url: &'static str,
) -> PaidProviderSpec {
    PaidProviderSpec {
        name,
        display_name,
        description,
        base_url,
        default_model,
        key_prefix,
        native_messages: true,
        auth_mode: "bearer",
        messages_base_url,
        messages_path: "/v1/messages",
    }
}

pub const PAID_PROVIDER_SPECS: &[PaidProviderSpec] = &[
    paid(
        "openai",
        "OpenAI",
        "GPT models — PAID, billed to your OpenAI account.",
        "https://api.openai.com/v1",
        "gpt-6.2-sol",
        "sk-",
        false,
    ),
    PaidProviderSpec {
        name: "anthropic",
        display_name: "Anthropic",
        description: "Claude models — PAID, billed to your Anthropic account.",
        base_url: "https://api.anthropic.com/v1",
        default_model: "claude-sonnet-5-6",
        key_prefix: "sk-ant-",
        native_messages: true,
        auth_mode: "anthropic",
        messages_base_url: "",
        messages_path: "/messages",
    },
    paid(
        "google",
        "Google",
        "Gemini models — PAID beyond any Google free quota.",
        "https://generativelanguage.googleapis.com/v1beta/openai",
        "gemini-3.8-flash",
        "",
        false,
    ),
    paid(
        "xai",
        "xAI",
        "Grok models — PAID, billed to your xAI account.",
        "https://api.x.ai/v1",
        "grok-4.7",
        "xai-",
        false,
    ),
    paid_native(
        "deepseek",
        "DeepSeek",
        "DeepSeek models — PAID, billed to your DeepSeek account.",
        "https://api.deepseek.com",
        "deepseek-flash",
        "sk-",
        "https://api.deepseek.com/anthropic",
    ),
    paid_native(
        "zai",
        "Z.ai",
        "GLM models — PAID / Coding Plan, billed to your Z.ai account.",
        "https://api.z.ai/api/paas/v4",
        "glm-5.3",
        "",
        "https://api.z.ai/api/anthropic",
    ),
    paid_native(
        "moonshot",
        "Moonshot",
        "Kimi models — PAID, billed to your Moonshot account.",
        "https://api.moonshot.ai/v1",
        "kimi-k3.1-pro",
        "sk-",
        "https://api.moonshot.ai/anthropic",
    ),
    paid_native(
        "minimax",
        "MiniMax",
        "MiniMax models — PAID, billed to your MiniMax account.",
        "https://api.minimax.io/v1",
        "MiniMax-M4",
        "",
        "https://api.minimax.io/anthropic",
    ),
    paid_native(
        "alibaba",
        "Alibaba",
        "Qwen models — PAID, billed to Alibaba Cloud Model Studio.",
        "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "qwen3.8-max",
        "sk-",
        "https://dashscope-intl.aliyuncs.com/apps/anthropic",
    ),
    paid(
        "mistral",
        "Mistral",
        "Mistral models — PAID, billed to your Mistral account.",
        "https://api.mistral.ai/v1",
        "mistral-large-latest",
        "",
        false,
    ),
    paid(
        "cohere",
        "Cohere",
        "Command models — PAID beyond any trial limits.",
        "https://api.cohere.ai/compatibility/v1",
        "command-a-plus-05-2026",
        "",
        false,
    ),
];

pub fn paid_provider_names() -> Vec<&'static str> {
    PAID_PROVIDER_SPECS.iter().map(|s| s.name).collect()
}

pub const PROVIDER_ALIASES: &[(&str, &str)] = &[
    ("nv", "nvidia"),
    ("or", "openrouter"),
    ("gemini", "google"),
    ("kimi", "moonshot"),
    ("qwen", "alibaba"),
    ("grok", "xai"),
    ("claude", "anthropic"),
    ("gpt", "openai"),
];

pub fn normalize_provider(name: &str) -> String {
    let slug = name.trim().to_lowercase();
    for (alias, canonical) in PROVIDER_ALIASES {
        if slug == *alias {
            return canonical.to_string();
        }
    }
    slug
}

/// Registry keyed by canonical name, insertion-ordered by group
/// (free: openrouter, nvidia, groq; keyless: kilo; paid/credits:
/// inferaft, dahl, paid specs...; local).
pub type ProviderRegistry = Vec<(String, ProviderConfig)>;

pub fn registry_get<'a>(registry: &'a ProviderRegistry, name: &str) -> Option<&'a ProviderConfig> {
    let slug = normalize_provider(name);
    registry.iter().find(|(k, _)| *k == slug).map(|(_, v)| v)
}

/// Like `config.get_provider_config`: unknown name is a loud error
/// naming the registered providers, never a silent fallback.
pub fn registry_get_required<'a>(
    registry: &'a ProviderRegistry,
    name: &str,
) -> Result<&'a ProviderConfig, String> {
    registry_get(registry, name).ok_or_else(|| {
        let mut names: Vec<&str> = registry.iter().map(|(k, _)| k.as_str()).collect();
        names.sort();
        format!(
            "unknown provider {:?} — registered: {:?}",
            normalize_provider(name),
            names
        )
    })
}

fn env_or(env: &dyn Fn(&str) -> Option<String>, name: &str, default: &str) -> String {
    env(name).unwrap_or_else(|| default.to_string())
}

fn key_path(data_dir: &Path, sub: &str, file: &str) -> String {
    data_dir.join(sub).join(file).to_string_lossy().into_owned()
}

/// Build the provider registry for `data_dir`. Env overrides mirror the
/// historical config.py names exactly (ATLAS_* first, legacy fallback
/// where Python has one). `local` is the resolved local config
/// (see `resolve_local_config`).
pub fn build_providers_with(
    data_dir: &Path,
    env: &dyn Fn(&str) -> Option<String>,
    local: &LocalResolved,
) -> ProviderRegistry {
    let mut providers: ProviderRegistry = Vec::new();

    let openrouter_base = env("ATLAS_OPENROUTER_BASE_URL")
        .or_else(|| env("OPENROUTER_BASE_URL"))
        .unwrap_or_else(|| "https://openrouter.ai/api/v1".to_string());
    let mut openrouter = ProviderConfig::new(
        "openrouter",
        &openrouter_base,
        "sk-",
        &env("ATLAS_OPENROUTER_MODEL")
            .or_else(|| env("OPENROUTER_MODEL"))
            .unwrap_or_else(|| "nvidia/nemotron-3-ultra-550b-a55b:free".to_string()),
        env("ATLAS_OPENROUTER_KEYS_FILE")
            .or_else(|| env("KEY_FILE"))
            .unwrap_or_else(|| key_path(data_dir, "openrouter_data", "openroute_keys.txt")),
        "OpenRouter",
    );
    openrouter.native_messages = true;
    providers.push(("openrouter".to_string(), openrouter));

    let mut nvidia = ProviderConfig::new(
        "nvidia",
        &env_or(
            env,
            "ATLAS_NV_BASE_URL",
            "https://integrate.api.nvidia.com/v1",
        ),
        "nvapi-",
        &env_or(env, "ATLAS_NV_MODEL", "nvidia/llama-3.3-70b-instruct"),
        env_or(
            env,
            "ATLAS_NV_KEYS_FILE",
            &key_path(data_dir, "nvda_data", "keys.txt"),
        ),
        "NVIDIA",
    );
    nvidia.behavior_profile = "nvidia".to_string();
    nvidia.native_messages = false;
    nvidia.strict_param_compat = true;
    nvidia.free_tier_always = true;
    providers.push(("nvidia".to_string(), nvidia));

    // Groq: free tier, OpenAI-compatible (no native /messages, so
    // Anthropic bodies/tool calls translate to chat completions and
    // stream back). Small free limits, roughly 10 RPM / 100 RPD /
    // 8K TPM / 200K TPD per model; preview models may change.
    let mut groq = ProviderConfig::new(
        "groq",
        &env_or(env, "ATLAS_GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
        "gsk_",
        &env_or(env, "ATLAS_GROQ_MODEL", "openai/gpt-oss-120b"),
        env_or(
            env,
            "ATLAS_GROQ_KEYS_FILE",
            &key_path(data_dir, "groq_data", "keys.txt"),
        ),
        "Groq",
    );
    groq.display_name = "Groq".to_string();
    groq.description = "Free tier, small limits: GPT-OSS 120B/20B and Qwen3.8 27B, roughly 10 RPM, 100 RPD, 8K TPM and 200K TPD per model. Not for huge contexts; preview models and limits may change. Free key from console.groq.com/keys.".to_string();
    groq.native_messages = false;
    groq.free_tier_models = vec![
        "openai/gpt-oss-120b".to_string(),
        "openai/gpt-oss-20b".to_string(),
        "qwen/qwen3.8-27b".to_string(),
    ];
    groq.force_default_exempt_models = groq.free_tier_models.clone();
    providers.push(("groq".to_string(), groq));

    // Kilo: anonymous free tier, no key, no Authorization header.
    let mut kilo = ProviderConfig::new(
        "kilo",
        &env_or(
            env,
            "ATLAS_KILO_BASE_URL",
            "https://ai-gateway.kilo.ai/api/v1",
        ),
        "",
        &env_or(env, "ATLAS_KILO_MODEL", "kilo-auto/free"),
        key_path(data_dir, "kilo_data", "keys.txt"),
        "Kilo",
    );
    kilo.category = "no_api_key".to_string();
    kilo.tier = "no_api_key".to_string();
    kilo.behavior_profile = "kilo".to_string();
    kilo.native_messages = false;
    kilo.requires_key = false;
    kilo.auth_mode = "none".to_string();
    kilo.free_tier_always = true;
    providers.push(("kilo".to_string(), kilo));

    // Inferaft: native Anthropic /v1/messages verified live. Paid
    // credits/plan lane since free daily text tokens ended
    // 2026-12-30; id, rl_ keys and default model unchanged.
    let mut inferaft = ProviderConfig::new(
        "inferaft",
        &env_or(env, "ATLAS_INFERAFT_BASE_URL", "https://inferaft.com/v1"),
        "rl_",
        &env_or(env, "ATLAS_INFERAFT_MODEL", "deepseek-v4.1-flash"),
        env_or(
            env,
            "ATLAS_INFERAFT_KEYS_FILE",
            &key_path(data_dir, "inferaft_data", "keys.txt"),
        ),
        "Inferaft",
    );
    inferaft.display_name = "Inferaft".to_string();
    inferaft.description = "Credits / plan required: DeepSeek V4.1 Flash. Free daily text tokens ended 2026-12-30; prepaid credits, a plan or a pass is required.".to_string();
    inferaft.category = "paid".to_string();
    inferaft.tier = "paid".to_string();
    inferaft.behavior_profile = "paid".to_string();
    inferaft.native_messages = true;
    providers.push(("inferaft".to_string(), inferaft));

    // Dahl: OpenRouter-style tolerant gateway, no native /messages.
    // Trial credits / prepaid lane, not permanent free: $0.02/1M
    // prepaid, 100M one-time signup grant, guest keys expire after
    // 7 idle days unless topped up, paid priority at capacity.
    let mut dahl = ProviderConfig::new(
        "dahl",
        &env_or(
            env,
            "ATLAS_DAHL_BASE_URL",
            "https://inference.dahl.global/v1",
        ),
        "dahl_",
        &env_or(
            env,
            "ATLAS_DAHL_MODEL",
            "deepseek-ai/DeepSeek-V4-Flash-0731",
        ),
        env_or(
            env,
            "ATLAS_DAHL_KEYS_FILE",
            &key_path(data_dir, "dahl_data", "keys.txt"),
        ),
        "Dahl",
    );
    dahl.display_name = "Dahl".to_string();
    dahl.description = "Trial credits / prepaid: DeepSeek, GLM and MiniMax. $0.02 per 1M tokens prepaid; 100M one-time signup grant allocated to your key. Free signup/guest keys expire after 7 days without a request unless topped up. Decentralised operators; paid traffic gets priority, so expect 429s at capacity.".to_string();
    dahl.category = "paid".to_string();
    dahl.tier = "paid".to_string();
    dahl.behavior_profile = "paid".to_string();
    dahl.native_messages = false;
    // Sibling models stay selectable/fallback-eligible under
    // force-default, without counting as free-tier.
    dahl.force_default_exempt_models = vec![
        "deepseek-ai/DeepSeek-V4-Flash-0731".to_string(),
        "zai-org/GLM-5.3-Flash".to_string(),
        "MiniMaxAI/MiniMax-M2.7".to_string(),
    ];
    providers.push(("dahl".to_string(), dahl));

    for spec in PAID_PROVIDER_SPECS {
        let env_name = spec.name.to_uppercase();
        let mut cfg = ProviderConfig::new(
            spec.name,
            &env_or(env, &format!("ATLAS_{}_BASE_URL", env_name), spec.base_url),
            spec.key_prefix,
            &env_or(
                env,
                &format!("ATLAS_{}_MODEL", env_name),
                spec.default_model,
            ),
            env_or(
                env,
                &format!("ATLAS_{}_KEYS_FILE", env_name),
                &key_path(data_dir, &format!("{}_data", spec.name), "keys.txt"),
            ),
            spec.display_name,
        );
        cfg.display_name = spec.display_name.to_string();
        cfg.description = spec.description.to_string();
        cfg.category = "paid".to_string();
        cfg.tier = "paid".to_string();
        cfg.behavior_profile = "paid".to_string();
        cfg.native_messages = spec.native_messages;
        cfg.auth_mode = spec.auth_mode.to_string();
        cfg.messages_base_url = env_or(
            env,
            &format!("ATLAS_{}_MESSAGES_BASE_URL", env_name),
            spec.messages_base_url,
        );
        cfg.messages_path = spec.messages_path.to_string();
        providers.push((spec.name.to_string(), cfg));
    }

    let mut local_cfg = ProviderConfig::new(
        "local",
        &local.base_url,
        "",
        &local.model,
        key_path(data_dir, "local_data", "keys.txt"),
        "Local model",
    );
    local_cfg.display_name = "Local model".to_string();
    local_cfg.description = "Your own server — give Atlas its URL.".to_string();
    local_cfg.category = "local".to_string();
    local_cfg.tier = "local".to_string();
    local_cfg.native_messages = false;
    local_cfg.requires_key = false;
    local_cfg.auth_mode = "optional_bearer".to_string();
    local_cfg.api_key = local.api_key.clone();
    providers.push(("local".to_string(), local_cfg));

    providers
}

/// Convenience wrapper reading the real process environment. The local
/// config still comes from the caller (file IO is not this module's).
pub fn build_providers(data_dir: &Path, local: &LocalResolved) -> ProviderRegistry {
    build_providers_with(data_dir, &|name| std::env::var(name).ok(), local)
}

/// Default local resolved config (no file, no env).
pub fn default_local_resolved() -> LocalResolved {
    LocalResolved {
        base_url: LOCAL_DEFAULT_BASE_URL.to_string(),
        model: LOCAL_DEFAULT_MODEL.to_string(),
        api_key: String::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn no_env(_: &str) -> Option<String> {
        None
    }

    fn registry() -> ProviderRegistry {
        build_providers_with(Path::new("/data"), &no_env, &default_local_resolved())
    }

    #[test]
    fn registry_order_and_membership() {
        let reg = registry();
        let names: Vec<&str> = reg.iter().map(|(k, _)| k.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "openrouter",
                "nvidia",
                "groq",
                "kilo",
                "inferaft",
                "dahl",
                "openai",
                "anthropic",
                "google",
                "xai",
                "deepseek",
                "zai",
                "moonshot",
                "minimax",
                "alibaba",
                "mistral",
                "cohere",
                "local"
            ]
        );
        assert_eq!(paid_provider_names().len(), 11);
    }

    #[test]
    fn free_and_keyless_provider_flags() {
        let reg = registry();
        let or = registry_get(&reg, "openrouter").unwrap();
        assert_eq!(
            or.chat_url(),
            "https://openrouter.ai/api/v1/chat/completions"
        );
        assert_eq!(or.messages_url(), "https://openrouter.ai/api/v1/messages");
        assert!(or.native_messages && or.requires_key && !or.strict_param_compat);
        assert_eq!(or.default_model, "nvidia/nemotron-3-ultra-550b-a55b:free");
        assert_eq!(or.key_file, "/data/openrouter_data/openroute_keys.txt");

        let nv = registry_get(&reg, "nv").unwrap();
        assert_eq!(nv.name, "nvidia");
        assert!(nv.strict_param_compat && nv.free_tier_always && !nv.native_messages);
        assert_eq!(nv.messages_client_url(), nv.chat_url());
        assert_eq!(nv.key_file, "/data/nvda_data/keys.txt");

        let kilo = registry_get(&reg, "kilo").unwrap();
        assert!(!kilo.requires_key);
        assert_eq!(kilo.auth_mode, "none");
        assert_eq!(kilo.category, "no_api_key");
        assert!(kilo.auth_headers(Some("anything")).is_empty());
        assert!(kilo.is_free_tier_model("whatever"));

        // Groq free lane: OpenAI-compatible, translated messages,
        // bearer gsk_ keys, curated free models only.
        let groq = registry_get(&reg, "groq").unwrap();
        assert_eq!((groq.category.as_str(), groq.tier.as_str()), ("free", "free"));
        assert_eq!(groq.chat_url(), "https://api.groq.com/openai/v1/chat/completions");
        assert_eq!(groq.messages_client_url(), groq.chat_url());
        assert!(!groq.native_messages && groq.is_openai_compatible());
        assert_eq!(groq.key_prefix, "gsk_");
        assert_eq!(groq.key_file, "/data/groq_data/keys.txt");
        assert_eq!(groq.default_model, "openai/gpt-oss-120b");
        assert!(groq.description.contains("console.groq.com/keys"));
        assert!(groq.description.contains("8K TPM"));
        for m in ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"] {
            assert!(groq.is_free_tier_model(m), "{m}");
            assert!(groq.force_default_exempt_models.iter().any(|x| x == m), "{m}");
        }
        assert!(!groq.is_free_tier_model("some/paid-model"));

        // Dahl/Inferaft: paid credits lanes, never free-tier, ids,
        // key files and defaults preserved.
        let dahl = registry_get(&reg, "dahl").unwrap();
        assert_eq!((dahl.category.as_str(), dahl.tier.as_str()), ("paid", "paid"));
        assert!(!dahl.native_messages && !dahl.strict_param_compat);
        assert!(!dahl.is_free_tier_model("zai-org/GLM-5.3-Flash"));
        assert!(!dahl.is_free_tier_model("some/model:free"));
        assert!(dahl.free_tier_models.is_empty());
        assert_eq!(dahl.force_default_exempt_models.len(), 3);
        assert_eq!(dahl.key_file, "/data/dahl_data/keys.txt");
        assert!(dahl.description.contains("Trial credits / prepaid"));

        let inf = registry_get(&reg, "inferaft").unwrap();
        assert_eq!((inf.category.as_str(), inf.tier.as_str()), ("paid", "paid"));
        assert!(inf.native_messages);
        assert!(!inf.is_free_tier_model("deepseek-v4.1-flash"));
        assert!(!inf.is_free_tier_model("deepseek-v4.1-flash:free"));
        assert!(inf.free_tier_models.is_empty());
        assert_eq!(inf.key_prefix, "rl_");
        assert_eq!(inf.key_file, "/data/inferaft_data/keys.txt");
        assert_eq!(inf.base_url, "https://inferaft.com/v1");
        assert_eq!(inf.default_model, "deepseek-v4.1-flash");
        assert!(inf.description.contains("Credits / plan required"));
    }

    #[test]
    fn paid_provider_urls_and_auth() {
        let reg = registry();
        let anthropic = registry_get(&reg, "claude").unwrap();
        assert_eq!(anthropic.name, "anthropic");
        assert_eq!(
            anthropic.messages_url(),
            "https://api.anthropic.com/v1/messages"
        );
        assert_eq!(
            anthropic.auth_headers(Some("sk-ant-x")),
            vec![
                ("x-api-key".to_string(), "sk-ant-x".to_string()),
                ("anthropic-version".to_string(), "2023-06-01".to_string())
            ]
        );
        let deepseek = registry_get(&reg, "deepseek").unwrap();
        assert_eq!(
            deepseek.chat_url(),
            "https://api.deepseek.com/chat/completions"
        );
        assert_eq!(
            deepseek.messages_url(),
            "https://api.deepseek.com/anthropic/v1/messages"
        );
        let openai = registry_get(&reg, "gpt").unwrap();
        assert!(!openai.native_messages);
        assert_eq!(
            openai.auth_headers(Some("sk-1")),
            vec![("Authorization".to_string(), "Bearer sk-1".to_string())]
        );
        assert!(openai.auth_headers(None).is_empty());
        assert!(openai.auth_headers(Some("")).is_empty());
        for name in paid_provider_names() {
            let cfg = registry_get(&reg, name).unwrap();
            assert_eq!(cfg.category, "paid", "{}", name);
            assert_eq!(cfg.tier, "paid", "{}", name);
            assert!(!cfg.description.is_empty(), "{}", name);
            assert_eq!(cfg.label(), cfg.display_name.as_str());
        }
    }

    #[test]
    fn env_overrides_and_legacy_fallback() {
        let env = |name: &str| match name {
            "OPENROUTER_BASE_URL" => Some("https://legacy.example/v1".to_string()),
            "ATLAS_NV_MODEL" => Some("nvidia/custom".to_string()),
            "ATLAS_OPENAI_BASE_URL" => Some("https://oai.example/v9".to_string()),
            _ => None,
        };
        let reg = build_providers_with(Path::new("/d"), &env, &default_local_resolved());
        assert_eq!(
            registry_get(&reg, "openrouter").unwrap().base_url,
            "https://legacy.example/v1"
        );
        assert_eq!(
            registry_get(&reg, "nvidia").unwrap().default_model,
            "nvidia/custom"
        );
        assert_eq!(
            registry_get(&reg, "openai").unwrap().chat_url(),
            "https://oai.example/v9/chat/completions"
        );
        // ATLAS_* beats legacy when both set.
        let env2 = |name: &str| match name {
            "ATLAS_OPENROUTER_BASE_URL" => Some("https://atlas.example/v1".to_string()),
            "OPENROUTER_BASE_URL" => Some("https://legacy.example/v1".to_string()),
            _ => None,
        };
        let reg2 = build_providers_with(Path::new("/d"), &env2, &default_local_resolved());
        assert_eq!(
            registry_get(&reg2, "openrouter").unwrap().base_url,
            "https://atlas.example/v1"
        );
    }

    #[test]
    fn unknown_provider_is_loud() {
        let reg = registry();
        let err = registry_get_required(&reg, "nope").unwrap_err();
        assert!(err.contains("unknown provider"));
        assert!(err.contains("openrouter"));
        assert_eq!(normalize_provider("  NV "), "nvidia");
        assert_eq!(normalize_provider("Gemini"), "google");
        assert_eq!(normalize_provider("custom-thing"), "custom-thing");
    }

    #[test]
    fn attribution_headers_rules() {
        let none: Vec<(String, String)> = Vec::new();
        assert_eq!(
            openrouter_attribution_headers(&none),
            vec![(
                "HTTP-Referer".to_string(),
                RECOGNIZED_HARNESS_REFERER.to_string()
            )]
        );
        let client = vec![
            ("x-title".to_string(), "My App".to_string()),
            ("authorization".to_string(), "Bearer secret".to_string()),
        ];
        assert_eq!(
            openrouter_attribution_headers(&client),
            vec![("X-Title".to_string(), "My App".to_string())]
        );
        // Routed elsewhere: no harness referer leaks upstream.
        assert!(attribution_headers(&none, Some("nvidia")).is_empty());
        assert!(!attribution_headers(&none, Some("or")).is_empty());
        assert!(!attribution_headers(&none, None).is_empty());
    }

    #[test]
    fn anthropic_and_stream_headers() {
        assert_eq!(
            anthropic_headers(&[]),
            vec![("anthropic-version".to_string(), "2023-06-01".to_string())]
        );
        let h = anthropic_headers(&[
            ("Anthropic-Version".to_string(), "2024-01-01".to_string()),
            ("anthropic-beta".to_string(), "tools-1".to_string()),
        ]);
        assert_eq!(h.len(), 2);
        assert_eq!(h[0].1, "2024-01-01");

        let upstream = vec![
            ("content-length".to_string(), "123".to_string()),
            ("x-upstream".to_string(), "yes".to_string()),
            ("Connection".to_string(), "close".to_string()),
        ];
        let out = stream_response_headers(&upstream, "rid1");
        assert!(out.iter().any(|(k, v)| k == "x-upstream" && v == "yes"));
        assert!(!out.iter().any(|(k, _)| k == "content-length"));
        assert!(out
            .iter()
            .any(|(k, v)| k == "content-type" && v.starts_with("text/event-stream")));
        assert!(out.iter().any(|(k, v)| k == "x-request-id" && v == "rid1"));
    }

    #[test]
    fn local_url_normalisation() {
        assert_eq!(normalize_local_base_url(""), LOCAL_DEFAULT_BASE_URL);
        assert_eq!(
            normalize_local_base_url("127.0.0.1:8000"),
            "http://127.0.0.1:8000/v1"
        );
        assert_eq!(
            normalize_local_base_url("http://host:1234/v1/"),
            "http://host:1234/v1"
        );
        assert_eq!(
            normalize_local_base_url("https://host/api"),
            "https://host/api/v1"
        );
    }

    #[test]
    fn local_slots_legacy_migration_and_resolve() {
        let slots = normalise_local_slots(&json!({
            "base_url": "localhost:11434", "model": "llama", "api_key": " k "
        }));
        assert_eq!(slots.active_source, "custom");
        assert_eq!(slots.custom.base_url, "http://localhost:11434/v1");
        assert_eq!(slots.custom.api_key, "k");
        assert_eq!(slots.managed.api_key_ref, "api_keys.txt");

        let mut slots = normalise_local_slots(&json!({
            "schema_version": 2,
            "active_source": "managed",
            "custom": {"base_url": "http://a:1", "model": "cm", "api_key": ""},
            "managed": {"base_url": "http://b:2", "model": "mm",
                        "api_key_ref": "keys2.txt", "runtime_version": "1.2"}
        }));
        let resolved = resolve_local_config(&slots, "managed-key", &no_env);
        assert_eq!(resolved.base_url, "http://b:2/v1");
        assert_eq!(resolved.model, "mm");
        assert_eq!(resolved.api_key, "managed-key");

        // Saving custom does not clobber managed, and vice versa.
        slots.save_custom("http://c:3", "", "ck", true);
        assert_eq!(slots.active_source, "custom");
        assert_eq!(slots.managed.model, "mm");
        assert_eq!(slots.custom.model, LOCAL_DEFAULT_MODEL);
        slots.save_managed("", "", "", "", false);
        assert_eq!(slots.managed.base_url, "");
        assert_eq!(slots.managed.api_key_ref, "keys2.txt");
        assert_eq!(slots.managed.runtime_version, "1.2");
        assert_eq!(slots.active_source, "custom");
        assert!(slots.set_active_source("bogus").is_err());
        assert!(slots.resolve_source("bogus", "").is_err());

        let json = slots.to_json();
        assert_eq!(json["schema_version"], 2);
        assert_eq!(json["custom"]["base_url"], "http://c:3/v1");
    }

    #[test]
    fn local_env_overrides_mask_key() {
        let env = |name: &str| match name {
            "ATLAS_LOCAL_BASE_URL" => Some("myhost:9999".to_string()),
            "ATLAS_LOCAL_API_KEY" => Some("supersecret".to_string()),
            _ => None,
        };
        let overrides = local_env_overrides(&env);
        assert_eq!(overrides["ATLAS_LOCAL_API_KEY"], "********");
        assert_eq!(overrides["ATLAS_LOCAL_BASE_URL"], "myhost:9999");
        let slots = normalise_local_slots(&json!({}));
        let resolved = resolve_local_config(&slots, "", &env);
        assert_eq!(resolved.base_url, "http://myhost:9999/v1");
        assert_eq!(resolved.api_key, "supersecret");
        let full = local_config_json(&slots, "", &env);
        assert_eq!(full["env_overrides"]["ATLAS_LOCAL_API_KEY"], "********");
        assert_eq!(full["resolved"]["base_url"], "http://myhost:9999/v1");
        assert_eq!(full["base_url"], "http://myhost:9999/v1");
    }

    #[test]
    fn local_provider_row() {
        let local = LocalResolved {
            base_url: "http://127.0.0.1:8000/v1".to_string(),
            model: "m".to_string(),
            api_key: "lk".to_string(),
        };
        let reg = build_providers_with(Path::new("/data"), &no_env, &local);
        let cfg = registry_get(&reg, "local").unwrap();
        assert!(!cfg.requires_key && !cfg.native_messages);
        assert_eq!(cfg.auth_mode, "optional_bearer");
        assert_eq!(
            cfg.auth_headers(Some(&cfg.api_key.clone())),
            vec![("Authorization".to_string(), "Bearer lk".to_string())]
        );
        assert_eq!(cfg.key_file, "/data/local_data/keys.txt");
    }
}
