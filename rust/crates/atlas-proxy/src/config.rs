//! Configuration (proxy/config.py) + provider registry wiring.
//!
//! Every env var Python reads is read here with the same name, default
//! and ATLAS_*-first/legacy-fallback order. The registry rows, aliases,
//! auth/attribution headers and local-slot shapes are Lane B's
//! `providers` module (proxy/providers.py); this module owns the file
//! IO Python did in providers.py/config.py: reading
//! `local_data/config.json`, the managed key file behind its
//! path-traversal guard, runtime_provider.json and the prompt
//! override, then assembling the registry map.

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
fn env_i64_2(primary: &str, legacy: &str, default: i64) -> i64 {
    env_i64(primary, env_i64(legacy, default))
}
fn env_f64_2(primary: &str, legacy: &str, default: f64) -> f64 {
    env_f64(primary, env_f64(legacy, default))
}

// ---------------------------------------------------------------------------
// Provider registry (Lane B providers.rs) + local-config file IO
// ---------------------------------------------------------------------------
pub use crate::providers::ProviderConfig;

/// providers.normalize_provider: strip/lower + alias map.
pub fn normalize_provider(name: &str) -> String {
    crate::providers::normalize_provider(name)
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

/// providers._read_local_slots: stored slots only, no env, no
/// write-back (legacy flat file migrates in memory). Missing or
/// malformed file reads as empty.
fn read_local_slots(data_dir: &Path) -> crate::providers::LocalSlots {
    let raw = std::fs::read_to_string(crate::providers::local_config_file(data_dir))
        .ok()
        .and_then(|t| serde_json::from_str::<serde_json::Value>(&t).ok())
        .filter(|v| v.is_object())
        .unwrap_or_else(|| serde_json::json!({}));
    crate::providers::normalise_local_slots(&raw)
}

/// providers._managed_api_key: first non-empty line of the managed key
/// file (ref absolute or relative to <data>/local_data/). A tampered
/// config must not turn this into an arbitrary file read whose first
/// line is then sent as a Bearer token: the resolved path must stay
/// inside local_data/.
fn managed_api_key(data_dir: &Path, api_key_ref: &str) -> String {
    let local_dir = data_dir.join("local_data");
    let local_dir = match std::fs::canonicalize(&local_dir) {
        Ok(p) => p,
        Err(_) => return String::new(),
    };
    let reference = if api_key_ref.is_empty() {
        "api_keys.txt"
    } else {
        api_key_ref
    };
    let candidate = if Path::new(reference).is_absolute() {
        PathBuf::from(reference)
    } else {
        local_dir.join(reference)
    };
    let path = match std::fs::canonicalize(&candidate) {
        Ok(p) => p,
        Err(_) => return String::new(),
    };
    if !path.starts_with(&local_dir) {
        return String::new();
    }
    match std::fs::read_to_string(&path) {
        Ok(text) => text
            .lines()
            .map(|l| l.trim())
            .find(|l| !l.is_empty())
            .unwrap_or("")
            .to_string(),
        Err(_) => String::new(),
    }
}

/// providers.build_providers(data_dir): registry rows + env overrides
/// + resolved local config (slots, managed key, ATLAS_LOCAL_* env).
/// The proxy only reads local config; dashboard/CLI write it.
pub fn load_providers(data_dir: &Path) -> BTreeMap<String, ProviderConfig> {
    let slots = read_local_slots(data_dir);
    let managed_key = managed_api_key(data_dir, &slots.managed.api_key_ref);
    let local = crate::providers::resolve_local_config(&slots, &managed_key, &|name| {
        std::env::var(name).ok()
    });
    crate::providers::build_providers(data_dir, &local)
        .into_iter()
        .collect()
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
    pub empty_retry_backoff_base_seconds: f64,
    pub payload_max_bytes: i64,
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
        let providers = load_providers(&data_dir);
        let runtime_provider_file = data_dir.join("proxy_data/runtime_provider.json");
        let provider = load_runtime_provider(&runtime_provider_file, &providers);
        let force = env_bool("FORCE_DEFAULT_MODEL", true);
        let mut force_by_provider: BTreeMap<String, bool> = BTreeMap::new();
        for (name, var) in [
            ("openrouter", "FORCE_DEFAULT_MODEL_OR"),
            ("nvidia", "FORCE_DEFAULT_MODEL_NV"),
            ("kilo", "FORCE_DEFAULT_MODEL_KILO"),
            ("groq", "FORCE_DEFAULT_MODEL_GROQ"),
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
            // proxy.py parses this at import; a bad value falls back to 1.
            empty_retry_backoff_base_seconds: std::env::var(
                "ATLAS_EMPTY_RETRY_BACKOFF_BASE_SECONDS",
            )
            .ok()
            .and_then(|v| v.parse().ok())
            .unwrap_or(1.0),
            payload_max_bytes: env_i64("ATLAS_PAYLOAD_MAX_BYTES", 256 * 1024 * 1024),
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
        self.providers = load_providers(&self.data_dir);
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
        for name in ["openrouter", "nvidia", "groq", "kilo", "dahl", "inferaft", "local"] {
            assert!(cfg.providers.contains_key(name), "missing {name}");
        }
        for name in PAID_PROVIDER_NAMES {
            assert!(cfg.providers.contains_key(*name), "missing paid {name}");
        }
        assert_eq!(cfg.providers.len(), 18);
        assert_eq!(cfg.providers["groq"].category, "free");
        assert_eq!(cfg.providers["inferaft"].category, "paid");
        assert_eq!(cfg.providers["dahl"].category, "paid");
        assert!(cfg.force_by_provider.contains_key("groq"));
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
