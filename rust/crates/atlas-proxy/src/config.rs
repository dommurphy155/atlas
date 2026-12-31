//! Configuration (proxy/config.py + the provider registry seam).
//!
//! Every env var Python reads is read here with the same name, default
//! and ATLAS_*-first/legacy-fallback order. `ProviderConfig` and the
//! registry map type are defined here so Lane B's `providers` module can
//! implement `build_providers(data_dir) -> BTreeMap<String, ProviderConfig>`
//! (plus `normalize_provider`, `auth_headers`, local-config load/save)
//! without a type cycle; until it lands, `builtin_providers` below is a
//! faithful port of proxy/providers.py's registry rows (local slot
//! resolution simplified to the flat/custom shape + env overrides).

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};

pub const VERSION: &str = "0.6.0";

pub fn env(key: &str, default: &str) -> String {
    std::env::var(key).unwrap_or_else(|_| default.to_string())
}
pub fn env_bool(key: &str, default: bool) -> bool {
    match std::env::var(key) {
        Ok(v) => matches!(
            v.trim().to_ascii_lowercase().as_str(),
            "1" | "true" | "yes" | "on"
        ),
        Err(_) => default,
    }
}
pub fn env_f64(key: &str, default: f64) -> f64 {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}
pub fn env_i64(key: &str, default: i64) -> i64 {
    std::env::var(key)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}
/// ATLAS_X with legacy X fallback, as Python nests _env calls.
fn env2(primary: &str, legacy: &str, default: &str) -> String {
    env(primary, &env(legacy, default))
}
fn env_i64_2(primary: &str, legacy: &str, default: i64) -> i64 {
    env_i64(primary, env_i64(legacy, default))
}
fn env_f64_2(primary: &str, legacy: &str, default: f64) -> f64 {
    env_f64(primary, env_f64(legacy, default))
}

// ---------------------------------------------------------------------------
// Provider registry types (Lane B providers.rs returns these)
// ---------------------------------------------------------------------------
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
    pub requires_key: bool,
    pub auth_mode: String, // bearer | none | anthropic | optional_bearer
    pub native_messages: bool,
    pub strict_param_compat: bool,
    pub free_tier_always: bool,
    pub category: String,
    pub behavior_profile: String,
    pub free_tier_models: Vec<String>,
    pub tier: String,
    pub display_name: String,
    pub description: String,
    pub messages_base_url: String,
    pub api_key: String, // local single key only; never logged
}

impl ProviderConfig {
    fn new(
        name: &str,
        base_url: String,
        key_prefix: &str,
        default_model: String,
        key_file: String,
        key_label: &str,
    ) -> Self {
        Self {
            name: name.into(),
            base_url,
            key_prefix: key_prefix.into(),
            default_model,
            key_file,
            key_label: key_label.into(),
            chat_path: "/chat/completions".into(),
            messages_path: "/messages".into(),
            models_path: "/models".into(),
            requires_key: true,
            auth_mode: "bearer".into(),
            native_messages: true,
            strict_param_compat: false,
            free_tier_always: false,
            category: "free".into(),
            behavior_profile: "openrouter".into(),
            free_tier_models: vec![],
            tier: "free".into(),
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
        format!("{base}{}", self.messages_path)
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
}

pub const PAID_PROVIDER_NAMES: &[&str] = &[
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
];

/// providers.normalize_provider: strip/lower + alias map.
pub fn normalize_provider(name: &str) -> String {
    let slug = name.trim().to_ascii_lowercase();
    match slug.as_str() {
        "nv" => "nvidia".into(),
        "or" => "openrouter".into(),
        "gemini" => "google".into(),
        "kimi" => "moonshot".into(),
        "qwen" => "alibaba".into(),
        "grok" => "xai".into(),
        "claude" => "anthropic".into(),
        "gpt" => "openai".into(),
        _ => slug,
    }
}

/// providers.auth_headers.
pub fn auth_headers(cfg: &ProviderConfig, key: Option<&str>) -> Vec<(&'static str, String)> {
    match key {
        None | Some("") => vec![],
        Some(_) if cfg.auth_mode == "none" => vec![],
        Some(k) if cfg.auth_mode == "anthropic" => vec![
            ("x-api-key", k.to_string()),
            ("anthropic-version", "2023-06-01".to_string()),
        ],
        Some(k) => vec![("authorization", format!("Bearer {k}"))],
    }
}

fn normalize_local_base_url(url: &str) -> String {
    let mut u = url.trim().trim_end_matches('/').to_string();
    if u.is_empty() {
        return "http://127.0.0.1:8000/v1".into();
    }
    if !u.contains("://") {
        u = format!("http://{u}");
    }
    if !u.ends_with("/v1") {
        u.push_str("/v1");
    }
    u
}

/// Local slot resolution (simplified): env overrides, else
/// <data>/local_data/config.json active slot (custom flat or v2 slots).
fn local_resolved(data_dir: &Path) -> (String, String, String) {
    let (mut base, mut model, mut key) = (
        "http://127.0.0.1:8000/v1".to_string(),
        "local-model".to_string(),
        String::new(),
    );
    if let Ok(text) = std::fs::read_to_string(data_dir.join("local_data/config.json")) {
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(&text) {
            let slot = match v.get("active_source").and_then(|s| s.as_str()) {
                Some(src @ ("custom" | "managed")) => v.get(src).cloned().unwrap_or_default(),
                _ => v.clone(),
            };
            if let Some(b) = slot.get("base_url").and_then(|s| s.as_str()) {
                if !b.trim().is_empty() {
                    base = normalize_local_base_url(b);
                }
            }
            if let Some(m) = slot.get("model").and_then(|s| s.as_str()) {
                if !m.trim().is_empty() {
                    model = m.trim().to_string();
                }
            }
            if let Some(k) = slot.get("api_key").and_then(|s| s.as_str()) {
                key = k.trim().to_string();
            }
        }
    }
    if let Ok(b) = std::env::var("ATLAS_LOCAL_BASE_URL") {
        base = normalize_local_base_url(&b);
    }
    if let Ok(m) = std::env::var("ATLAS_LOCAL_MODEL") {
        model = m;
    }
    if let Ok(k) = std::env::var("ATLAS_LOCAL_API_KEY") {
        key = k;
    }
    (base, model, key)
}

/// Port of providers.build_providers (registry rows + env overrides).
/// Lane B replaces this with providers::build_providers; signature is
/// the contract.
pub fn builtin_providers(data_dir: &Path) -> BTreeMap<String, ProviderConfig> {
    let base = data_dir;
    let kf = |parts: &[&str]| -> String {
        let mut p = base.to_path_buf();
        for part in parts {
            p.push(part);
        }
        p.to_string_lossy().into_owned()
    };
    let mut m: BTreeMap<String, ProviderConfig> = BTreeMap::new();

    let mut or = ProviderConfig::new(
        "openrouter",
        env2(
            "ATLAS_OPENROUTER_BASE_URL",
            "OPENROUTER_BASE_URL",
            "https://openrouter.ai/api/v1",
        ),
        "sk-",
        env2(
            "ATLAS_OPENROUTER_MODEL",
            "OPENROUTER_MODEL",
            "nvidia/nemotron-3-ultra-550b-a55b:free",
        ),
        env2(
            "ATLAS_OPENROUTER_KEYS_FILE",
            "KEY_FILE",
            &kf(&["openrouter_data", "openroute_keys.txt"]),
        ),
        "OpenRouter",
    );
    or.native_messages = true;
    m.insert("openrouter".into(), or);

    let mut nv = ProviderConfig::new(
        "nvidia",
        env("ATLAS_NV_BASE_URL", "https://integrate.api.nvidia.com/v1"),
        "nvapi-",
        env("ATLAS_NV_MODEL", "nvidia/llama-3.3-70b-instruct"),
        env("ATLAS_NV_KEYS_FILE", &kf(&["nvda_data", "keys.txt"])),
        "NVIDIA",
    );
    nv.behavior_profile = "nvidia".into();
    nv.native_messages = false;
    nv.strict_param_compat = true;
    nv.free_tier_always = true;
    m.insert("nvidia".into(), nv);

    let mut kilo = ProviderConfig::new(
        "kilo",
        env("ATLAS_KILO_BASE_URL", "https://ai-gateway.kilo.ai/api/v1"),
        "",
        env("ATLAS_KILO_MODEL", "kilo-auto/free"),
        kf(&["kilo_data", "keys.txt"]),
        "Kilo",
    );
    kilo.category = "no_api_key".into();
    kilo.tier = "no_api_key".into();
    kilo.behavior_profile = "kilo".into();
    kilo.native_messages = false;
    kilo.requires_key = false;
    kilo.auth_mode = "none".into();
    kilo.free_tier_always = true;
    m.insert("kilo".into(), kilo);

    let mut dahl = ProviderConfig::new(
        "dahl",
        env("ATLAS_DAHL_BASE_URL", "https://inference.dahl.global/v1"),
        "dahl_",
        env("ATLAS_DAHL_MODEL", "deepseek-ai/DeepSeek-V4-Flash-0731"),
        env("ATLAS_DAHL_KEYS_FILE", &kf(&["dahl_data", "keys.txt"])),
        "Dahl",
    );
    dahl.native_messages = false;
    dahl.free_tier_models = vec![
        "deepseek-ai/DeepSeek-V4-Flash-0731".into(),
        "zai-org/GLM-5.3-Flash".into(),
        "MiniMaxAI/MiniMax-M2.7".into(),
    ];
    m.insert("dahl".into(), dahl);

    let mut inferaft = ProviderConfig::new(
        "inferaft",
        env("ATLAS_INFERAFT_BASE_URL", "https://inferaft.com/v1"),
        "rl_",
        env("ATLAS_INFERAFT_MODEL", "deepseek-v4.1-flash"),
        env(
            "ATLAS_INFERAFT_KEYS_FILE",
            &kf(&["inferaft_data", "keys.txt"]),
        ),
        "Inferaft",
    );
    inferaft.native_messages = true;
    inferaft.free_tier_models = vec!["deepseek-v4.1-flash".into()];
    m.insert("inferaft".into(), inferaft);

    // Paid maker rows: (name, display, base, model, prefix, native, auth, msg_base, msg_path)
    let paid: &[(&str, &str, &str, &str, &str, bool, &str, &str, &str)] = &[
        (
            "openai",
            "OpenAI",
            "https://api.openai.com/v1",
            "gpt-6.2-sol",
            "sk-",
            false,
            "bearer",
            "",
            "/messages",
        ),
        (
            "anthropic",
            "Anthropic",
            "https://api.anthropic.com/v1",
            "claude-sonnet-5-6",
            "sk-ant-",
            true,
            "anthropic",
            "",
            "/messages",
        ),
        (
            "google",
            "Google",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-3.8-flash",
            "",
            false,
            "bearer",
            "",
            "/messages",
        ),
        (
            "xai",
            "xAI",
            "https://api.x.ai/v1",
            "grok-4.7",
            "xai-",
            false,
            "bearer",
            "",
            "/messages",
        ),
        (
            "deepseek",
            "DeepSeek",
            "https://api.deepseek.com",
            "deepseek-flash",
            "sk-",
            true,
            "bearer",
            "https://api.deepseek.com/anthropic",
            "/v1/messages",
        ),
        (
            "zai",
            "Z.ai",
            "https://api.z.ai/api/paas/v4",
            "glm-5.3",
            "",
            true,
            "bearer",
            "https://api.z.ai/api/anthropic",
            "/v1/messages",
        ),
        (
            "moonshot",
            "Moonshot",
            "https://api.moonshot.ai/v1",
            "kimi-k3.1-pro",
            "sk-",
            true,
            "bearer",
            "https://api.moonshot.ai/anthropic",
            "/v1/messages",
        ),
        (
            "minimax",
            "MiniMax",
            "https://api.minimax.io/v1",
            "MiniMax-M4",
            "",
            true,
            "bearer",
            "https://api.minimax.io/anthropic",
            "/v1/messages",
        ),
        (
            "alibaba",
            "Alibaba",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "qwen3.8-max",
            "sk-",
            true,
            "bearer",
            "https://dashscope-intl.aliyuncs.com/apps/anthropic",
            "/v1/messages",
        ),
        (
            "mistral",
            "Mistral",
            "https://api.mistral.ai/v1",
            "mistral-large-latest",
            "",
            false,
            "bearer",
            "",
            "/messages",
        ),
        (
            "cohere",
            "Cohere",
            "https://api.cohere.ai/compatibility/v1",
            "command-a-plus-05-2026",
            "",
            false,
            "bearer",
            "",
            "/messages",
        ),
    ];
    for (name, display, url, model, prefix, native, auth, msg_base, msg_path) in paid {
        let up = name.to_ascii_uppercase();
        let mut p = ProviderConfig::new(
            name,
            env(&format!("ATLAS_{up}_BASE_URL"), url),
            prefix,
            env(&format!("ATLAS_{up}_MODEL"), model),
            env(
                &format!("ATLAS_{up}_KEYS_FILE"),
                &kf(&[&format!("{name}_data"), "keys.txt"]),
            ),
            display,
        );
        p.display_name = display.to_string();
        p.category = "paid".into();
        p.tier = "paid".into();
        p.behavior_profile = "paid".into();
        p.native_messages = *native;
        p.auth_mode = auth.to_string();
        p.messages_base_url = env(&format!("ATLAS_{up}_MESSAGES_BASE_URL"), msg_base);
        p.messages_path = msg_path.to_string();
        m.insert(name.to_string(), p);
    }

    let (lbase, lmodel, lkey) = local_resolved(base);
    let mut local = ProviderConfig::new(
        "local",
        lbase,
        "",
        lmodel,
        kf(&["local_data", "keys.txt"]),
        "Local model",
    );
    local.display_name = "Local model".into();
    local.description = "Your own server — give Atlas its URL.".into();
    local.category = "local".into();
    local.tier = "local".into();
    local.native_messages = false;
    local.requires_key = false;
    local.auth_mode = "optional_bearer".into();
    local.api_key = lkey;
    m.insert("local".into(), local);
    m
}

// ---------------------------------------------------------------------------
// Whole-proxy config
// ---------------------------------------------------------------------------
#[derive(Debug, Clone)]
pub struct Config {
    pub data_dir: PathBuf,
    pub runtime_provider_file: PathBuf,
    pub system_prompt_override_file: String,
    pub fallback_key_file: String,
    pub providers: BTreeMap<String, ProviderConfig>,
    pub provider: String,
    resolved_models: BTreeMap<String, String>,
    force_by_provider: BTreeMap<String, bool>,
    pub force_default_model: bool,
    pub listen_host: String,
    pub listen_port: u16,
    pub api_token: String,
    pub max_request_bytes: i64,
    pub max_connections: i64,
    pub max_keepalive_connections: i64,
    pub keepalive_expiry: f64,
    pub connect_timeout: f64,
    pub read_timeout: f64,
    pub write_timeout: f64,
    pub pool_timeout: f64,
    pub cooldown_base_seconds: f64,
    pub cooldown_max_seconds: f64,
    pub max_consecutive_errors: i64,
    pub suspend_seconds: f64,
    pub health_check_interval: f64,
    pub prewarm_interval: f64,
    pub max_retries: i64,
    pub retry_statuses: HashSet<u16>,
    pub stream_first_byte_timeout: f64,
    pub local_stream_first_byte_timeout: f64,
    pub proxy_keepalive_seconds: f64,
    pub free_model_max_concurrent: i64,
    pub max_concurrent_per_key: i64,
    pub sticky_max_uses: i64,
    pub max_input_tokens: i64,
    pub max_token_trim_keep_system: bool,
    pub model_context_window: i64,
    pub max_response_bytes: i64,
    pub system_prompt_override_enabled: bool,
    pub system_prompt_override: String,
    pub system_prompt_reinforcement_enabled: bool,
    pub system_prompt_strip_harness: bool,
    pub system_prompt_keep_developer: bool,
    pub system_prompt_keep_midsystem: bool,
    pub cors_origins: Vec<String>,
    pub upstream_referer: String,
    pub upstream_title: String,
    pub save_payload_files: bool,
    pub payload_dir: String,
    pub log_level: String,
    pub log_json: bool,
    pub log_request_id: bool,
    pub reasoning_mode: String,
    pub nvidia_max_repair_attempts: i64,
    pub stream_idle_timeout: f64,
    pub empty_response_max_retries: i64,
}

pub fn is_loopback_bind(host: &str) -> bool {
    let h = host.trim().to_ascii_lowercase();
    h == "127.0.0.1" || h == "::1" || h == "localhost" || h.starts_with("127.")
}

impl Config {
    pub fn from_env() -> Self {
        // Python: ATLAS_DATA_DIR or <repo>/data. Rust binary lives in
        // rust/bin; coordinator cutover should set ATLAS_DATA_DIR or run
        // from the repo root (./data). No home path is hard-coded.
        let data_dir = PathBuf::from(env("ATLAS_DATA_DIR", "data"));
        Self::load(data_dir)
    }

    pub fn load(data_dir: PathBuf) -> Self {
        let providers = builtin_providers(&data_dir);
        let runtime_provider_file = data_dir.join("proxy_data/runtime_provider.json");
        let provider = load_runtime_provider(&runtime_provider_file, &providers);
        let force = env_bool("FORCE_DEFAULT_MODEL", true);
        let mut force_by_provider: BTreeMap<String, bool> = BTreeMap::new();
        for (name, var) in [
            ("openrouter", "FORCE_DEFAULT_MODEL_OR"),
            ("nvidia", "FORCE_DEFAULT_MODEL_NV"),
            ("kilo", "FORCE_DEFAULT_MODEL_KILO"),
            ("dahl", "FORCE_DEFAULT_MODEL_DAHL"),
            ("inferaft", "FORCE_DEFAULT_MODEL_INFERAFT"),
            ("local", "FORCE_DEFAULT_MODEL_LOCAL"),
        ] {
            force_by_provider.insert(name.into(), env_bool(var, force));
        }
        for name in PAID_PROVIDER_NAMES {
            force_by_provider.insert(
                name.to_string(),
                env_bool(
                    &format!("FORCE_DEFAULT_MODEL_{}", name.to_ascii_uppercase()),
                    force,
                ),
            );
        }
        let override_file = env(
            "SYSTEM_PROMPT_OVERRIDE_FILE",
            &data_dir
                .join("proxy_data/prompt_override.txt")
                .to_string_lossy(),
        );
        let override_enabled = env_bool("SYSTEM_PROMPT_OVERRIDE_ENABLED", true);
        let mut cfg = Self {
            fallback_key_file: env(
                "FALLBACK_KEY_FILE",
                &data_dir
                    .join("openrouter_data/openroute_keys.txt")
                    .to_string_lossy(),
            ),
            system_prompt_override: load_prompt_override(&override_file, override_enabled),
            system_prompt_override_file: override_file,
            system_prompt_override_enabled: override_enabled,
            data_dir,
            runtime_provider_file,
            providers,
            provider,
            resolved_models: BTreeMap::new(),
            force_by_provider,
            force_default_model: force,
            listen_host: env("LISTEN_HOST", "127.0.0.1"),
            listen_port: env_i64("LISTEN_PORT", 8788) as u16,
            api_token: env("ATLAS_API_TOKEN", ""),
            max_request_bytes: env_i64_2(
                "ATLAS_MAX_REQUEST_BYTES",
                "MAX_REQUEST_BYTES",
                64 * 1024 * 1024,
            ),
            max_connections: env_i64("MAX_CONNECTIONS", 200),
            max_keepalive_connections: env_i64("MAX_KEEPALIVE_CONNECTIONS", 100),
            keepalive_expiry: env_f64("KEEPALIVE_EXPIRY", 60.0),
            connect_timeout: env_f64("CONNECT_TIMEOUT", 15.0),
            read_timeout: env_f64_2("ATLAS_PROXY_READ_TIMEOUT", "READ_TIMEOUT", 600.0),
            write_timeout: env_f64("WRITE_TIMEOUT", 300.0),
            pool_timeout: env_f64("POOL_TIMEOUT", 30.0),
            cooldown_base_seconds: env_f64_2(
                "ATLAS_PROXY_COOLDOWN_SECONDS",
                "COOLDOWN_BASE_SECONDS",
                45.0,
            ),
            cooldown_max_seconds: env_f64("COOLDOWN_MAX_SECONDS", 300.0),
            max_consecutive_errors: env_i64_2(
                "ATLAS_PROXY_MAX_ERRORS",
                "MAX_CONSECUTIVE_ERRORS",
                8,
            ),
            suspend_seconds: env_f64_2("ATLAS_PROXY_SUSPEND_SECONDS", "SUSPEND_SECONDS", 600.0),
            health_check_interval: env_f64("HEALTH_CHECK_INTERVAL", 60.0),
            prewarm_interval: env_f64("PREWARM_INTERVAL", 300.0),
            max_retries: env_i64_2("ATLAS_PROXY_MAX_RETRIES", "MAX_RETRIES", 5),
            retry_statuses: [
                408, 409, 423, 425, 429, 499, 500, 502, 503, 504, 507, 524, 529, 402,
            ]
            .into_iter()
            .collect(),
            stream_first_byte_timeout: env_f64("STREAM_FIRST_BYTE_TIMEOUT", 30.0),
            local_stream_first_byte_timeout: env_f64("ATLAS_LOCAL_FIRST_BYTE_TIMEOUT", 300.0),
            proxy_keepalive_seconds: env_f64("ATLAS_PROXY_KEEPALIVE_SECONDS", 15.0),
            free_model_max_concurrent: env_i64("FREE_MODEL_MAX_CONCURRENT", 25),
            max_concurrent_per_key: env_i64_2(
                "ATLAS_PROXY_MAX_CONCURRENT_PER_KEY",
                "MAX_CONCURRENT_PER_KEY",
                24,
            ),
            sticky_max_uses: env_i64("ATLAS_PROXY_STICKY_MAX_USES", 18),
            max_input_tokens: env_i64_2(
                "ATLAS_PROXY_MAX_INPUT_TOKENS",
                "MAX_INPUT_TOKENS",
                180_000,
            ),
            max_token_trim_keep_system: env_bool("MAX_TOKEN_TRIM_KEEP_SYSTEM", true),
            model_context_window: env_i64_2(
                "ATLAS_MODEL_CONTEXT_WINDOW",
                "MODEL_CONTEXT_WINDOW",
                200_000,
            ),
            max_response_bytes: env_i64_2(
                "ATLAS_MAX_RESPONSE_BYTES",
                "MAX_RESPONSE_BYTES",
                52_428_800,
            ),
            system_prompt_reinforcement_enabled: env_bool(
                "SYSTEM_PROMPT_REINFORCEMENT_ENABLED",
                false,
            ),
            system_prompt_strip_harness: env_bool("SYSTEM_PROMPT_STRIP_HARNESS", true),
            system_prompt_keep_developer: env_bool("SYSTEM_PROMPT_KEEP_DEVELOPER", false),
            system_prompt_keep_midsystem: env_bool("SYSTEM_PROMPT_KEEP_MIDSYSTEM", false),
            cors_origins: env(
                "CORS_ORIGINS",
                "http://127.0.0.1:8080,http://localhost:8080",
            )
            .split(',')
            .map(|o| o.trim().to_string())
            .filter(|o| !o.is_empty() && o != "*")
            .collect(),
            upstream_referer: env("ATLAS_UPSTREAM_REFERER", "https://localhost:8788"),
            upstream_title: env("ATLAS_UPSTREAM_TITLE", "Atlas-Translation-Proxy"),
            save_payload_files: env_bool("ATLAS_SAVE_PAYLOAD_FILES", false),
            payload_dir: env("ATLAS_PAYLOAD_DIR", "/tmp/atlas_payloads"),
            log_level: env("LOG_LEVEL", "INFO"),
            log_json: env_bool("LOG_JSON", false),
            log_request_id: env_bool("LOG_REQUEST_ID", true),
            reasoning_mode: env("ATLAS_REASONING_MODE", "dedupe"),
            nvidia_max_repair_attempts: env_i64("ATLAS_NV_MAX_REPAIR_ATTEMPTS", 4),
            stream_idle_timeout: env_f64_2(
                "ATLAS_STREAM_IDLE_TIMEOUT",
                "STREAM_IDLE_TIMEOUT",
                60.0,
            ),
            empty_response_max_retries: env_i64("ATLAS_EMPTY_RESPONSE_MAX_RETRIES", 5),
        };
        cfg.refresh_resolved_models();
        cfg
    }

    fn refresh_resolved_models(&mut self) {
        self.resolved_models = self
            .providers
            .iter()
            .map(|(name, p)| {
                let model = load_runtime_model_for(&self.runtime_provider_file, name)
                    .unwrap_or_else(|| p.default_model.clone());
                (name.clone(), model)
            })
            .collect();
    }

    pub fn provider_config(&self, name: Option<&str>) -> Result<&ProviderConfig, String> {
        let slug = normalize_provider(name.unwrap_or(&self.provider));
        self.providers.get(&slug).ok_or_else(|| {
            format!(
                "unknown provider {slug:?} — registered: {:?}",
                self.providers.keys().collect::<Vec<_>>()
            )
        })
    }
    pub fn default_model(&self, name: Option<&str>) -> String {
        let slug = normalize_provider(name.unwrap_or(&self.provider));
        self.resolved_models.get(&slug).cloned().unwrap_or_else(|| {
            self.providers
                .get(&slug)
                .map(|p| p.default_model.clone())
                .unwrap_or_default()
        })
    }
    pub fn force_default(&self, name: Option<&str>) -> bool {
        let slug = normalize_provider(name.unwrap_or(&self.provider));
        self.force_by_provider
            .get(&slug)
            .copied()
            .unwrap_or(self.force_default_model)
    }
    pub fn chat_url(&self, name: Option<&str>) -> String {
        self.provider_config(name)
            .map(|p| p.chat_url())
            .unwrap_or_default()
    }
    pub fn messages_url(&self, name: Option<&str>) -> String {
        // OpenAI-compatible providers reuse chat/completions (config.py).
        self.provider_config(name)
            .map(|p| {
                if p.native_messages {
                    p.messages_url()
                } else {
                    p.chat_url()
                }
            })
            .unwrap_or_default()
    }
    pub fn dead_keys_file(&self, name: Option<&str>) -> String {
        let slug = normalize_provider(name.unwrap_or(&self.provider));
        let default = match slug.as_str() {
            "nvidia" => self.data_dir.join("nvda_data/dead_keys.txt"),
            _ => self.data_dir.join(format!("{slug}_data/dead_keys.txt")),
        };
        env(
            &format!("ATLAS_{}_DEAD_KEYS_FILE", slug.to_ascii_uppercase()),
            &default.to_string_lossy(),
        )
    }

    /// reload_runtime_provider(): re-read runtime_provider.json, rebuild
    /// registry, report whether provider/model/local endpoint changed.
    /// Caller swaps the key pool in the same critical section.
    pub fn reload_runtime_provider(&mut self) -> ReloadOutcome {
        let before = (
            self.provider.clone(),
            self.default_model(None),
            self.providers
                .get("local")
                .map(|p| p.base_url.clone())
                .unwrap_or_default(),
            self.providers
                .get("local")
                .map(|p| p.api_key.clone())
                .unwrap_or_default(),
        );
        self.providers = builtin_providers(&self.data_dir);
        self.provider = load_runtime_provider(&self.runtime_provider_file, &self.providers);
        self.refresh_resolved_models();
        let after = (
            self.provider.clone(),
            self.default_model(None),
            self.providers
                .get("local")
                .map(|p| p.base_url.clone())
                .unwrap_or_default(),
            self.providers
                .get("local")
                .map(|p| p.api_key.clone())
                .unwrap_or_default(),
        );
        ReloadOutcome {
            changed: before != after,
            provider: after.0,
            model: after.1,
        }
    }

    pub fn reload_system_prompt_override(&mut self) -> String {
        let new = load_prompt_override(
            &self.system_prompt_override_file,
            self.system_prompt_override_enabled,
        );
        self.system_prompt_override = new.clone();
        new
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ReloadOutcome {
    pub changed: bool,
    pub provider: String,
    pub model: String,
}

fn load_prompt_override(file: &str, enabled: bool) -> String {
    if !enabled {
        return String::new();
    }
    std::fs::read_to_string(file)
        .map(|t| t.trim().to_string())
        .unwrap_or_default()
}

fn read_runtime_file(file: &Path) -> Option<serde_json::Value> {
    let text = std::fs::read_to_string(file).ok()?;
    serde_json::from_str(&text).ok()
}

fn load_runtime_provider(file: &Path, providers: &BTreeMap<String, ProviderConfig>) -> String {
    if let Some(data) = read_runtime_file(file) {
        let provider =
            normalize_provider(data.get("provider").and_then(|v| v.as_str()).unwrap_or(""));
        if providers.contains_key(&provider) {
            return provider;
        }
    }
    let env_provider = normalize_provider(&env("ATLAS_PROVIDER", "openrouter"));
    if providers.contains_key(&env_provider) {
        env_provider
    } else {
        "openrouter".into()
    }
}

fn load_runtime_model_for(file: &Path, provider: &str) -> Option<String> {
    let data = read_runtime_file(file)?;
    let file_provider =
        normalize_provider(data.get("provider").and_then(|v| v.as_str()).unwrap_or(""));
    if !file_provider.is_empty() && file_provider != provider {
        return None;
    }
    let model = data
        .get("model")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .trim();
    if model.is_empty() {
        None
    } else {
        Some(model.to_string())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn registry_has_all_python_providers() {
        let dir = std::env::temp_dir().join("atlas-proxy-cfg-test");
        let cfg = Config::load(dir);
        for name in ["openrouter", "nvidia", "kilo", "dahl", "inferaft", "local"] {
            assert!(cfg.providers.contains_key(name), "missing {name}");
        }
        for name in PAID_PROVIDER_NAMES {
            assert!(cfg.providers.contains_key(*name), "missing paid {name}");
        }
        assert_eq!(cfg.providers.len(), 17);
        assert!(!cfg.providers["kilo"].requires_key);
        assert_eq!(cfg.providers["kilo"].auth_mode, "none");
        assert!(cfg.providers["openrouter"].native_messages);
        assert!(!cfg.providers["nvidia"].native_messages);
        assert!(cfg.providers["nvidia"].strict_param_compat);
        assert_eq!(cfg.providers["anthropic"].auth_mode, "anthropic");
        assert_eq!(
            cfg.chat_url(Some("nv")),
            "https://integrate.api.nvidia.com/v1/chat/completions"
        );
        // openai-compatible: messages URL falls back to chat URL
        assert_eq!(
            cfg.messages_url(Some("nvidia")),
            cfg.chat_url(Some("nvidia"))
        );
        assert_eq!(cfg.listen_port, 8788);
        assert!(cfg.retry_statuses.contains(&402));
        assert!(cfg.force_default(None));
    }
    #[test]
    fn runtime_provider_scoped_model_and_reload() {
        let dir = std::env::temp_dir().join(format!("atlas-proxy-rt-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("proxy_data")).unwrap();
        std::fs::write(
            dir.join("proxy_data/runtime_provider.json"),
            r#"{"provider":"nv","model":"some/model"}"#,
        )
        .unwrap();
        let mut cfg = Config::load(dir.clone());
        assert_eq!(cfg.provider, "nvidia");
        assert_eq!(cfg.default_model(None), "some/model");
        // scoped: override does not leak to another provider
        assert_ne!(cfg.default_model(Some("kilo")), "some/model");
        std::fs::write(
            dir.join("proxy_data/runtime_provider.json"),
            r#"{"provider":"kilo","model":"kilo-auto/free"}"#,
        )
        .unwrap();
        let out = cfg.reload_runtime_provider();
        assert!(out.changed);
        assert_eq!(out.provider, "kilo");
        assert!(!cfg.reload_runtime_provider().changed);
        std::fs::remove_dir_all(&dir).ok();
    }
    #[test]
    fn loopback_bind() {
        assert!(is_loopback_bind("127.0.0.1"));
        assert!(is_loopback_bind("localhost"));
        assert!(!is_loopback_bind("0.0.0.0"));
    }
}
