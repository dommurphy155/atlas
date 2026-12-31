//! Logging + request telemetry (proxy/logger.py + prettylog trace seam).
//!
//! Python: root logger to stdout, `HH:MM:SS [LEVEL] message`, or one JSON
//! object per line when LOG_JSON is set (`{ts, level, msg, logger, ...}`).
//! Level from LOG_LEVEL (default INFO). Request ids come from
//! `x-request-id` / `x-client-request-id`, else 16 hex chars
//! (proxy/utils.py `request_id`).

use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    Debug = 10,
    Info = 20,
    Warn = 30,
    Error = 40,
}

impl Level {
    pub fn name(self) -> &'static str {
        match self {
            Level::Debug => "DEBUG",
            Level::Info => "INFO",
            Level::Warn => "WARNING",
            Level::Error => "ERROR",
        }
    }
    pub fn parse(s: &str) -> Level {
        match s.trim().to_ascii_uppercase().as_str() {
            "DEBUG" => Level::Debug,
            "WARN" | "WARNING" => Level::Warn,
            "ERROR" | "CRITICAL" => Level::Error,
            _ => Level::Info,
        }
    }
}

#[derive(Debug)]
pub struct Telemetry {
    pub min_level: Level,
    pub json: bool,
    pub requests: AtomicU64,
    pub errors: AtomicU64,
    pub upstream_retries: AtomicU64,
}

impl Default for Telemetry {
    fn default() -> Self {
        Self::from_env()
    }
}

impl Telemetry {
    pub fn from_env() -> Self {
        let level = std::env::var("LOG_LEVEL").unwrap_or_else(|_| "INFO".into());
        let json = matches!(
            std::env::var("LOG_JSON")
                .unwrap_or_default()
                .trim()
                .to_ascii_lowercase()
                .as_str(),
            "1" | "true" | "yes" | "on"
        );
        Self {
            min_level: Level::parse(&level),
            json,
            requests: AtomicU64::new(0),
            errors: AtomicU64::new(0),
            upstream_retries: AtomicU64::new(0),
        }
    }

    pub fn log(&self, level: Level, logger: &str, msg: &str) {
        if level < self.min_level {
            return;
        }
        let ts = hms_now();
        if self.json {
            println!(
                "{}",
                serde_json::json!({"ts": ts, "level": level.name(), "msg": msg, "logger": logger})
            );
        } else {
            println!("{ts} [{}] {msg}", level.name());
        }
    }
    pub fn info(&self, msg: &str) {
        self.log(Level::Info, "atlas-proxy", msg);
    }
    pub fn warn(&self, msg: &str) {
        self.log(Level::Warn, "atlas-proxy", msg);
    }
    pub fn error(&self, msg: &str) {
        self.log(Level::Error, "atlas-proxy", msg);
    }
    pub fn debug(&self, msg: &str) {
        self.log(Level::Debug, "atlas-proxy", msg);
    }

    pub fn snapshot(&self) -> serde_json::Value {
        serde_json::json!({
            "requests": self.requests.load(Ordering::Relaxed),
            "errors": self.errors.load(Ordering::Relaxed),
            "upstream_retries": self.upstream_retries.load(Ordering::Relaxed),
        })
    }
}

/// HH:MM:SS. Python uses local time; this is UTC (no tz crate in the
/// locked set). Log timestamps are cosmetic; noted as a parity gap.
pub fn hms_now() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let s = secs % 86_400;
    format!("{:02}:{:02}:{:02}", s / 3600, (s % 3600) / 60, s % 60)
}

static RID_COUNTER: AtomicU64 = AtomicU64::new(0);

/// proxy/utils.py request_id(): client header wins, else uuid4 hex[:16].
pub fn request_id(headers: &axum::http::HeaderMap) -> String {
    for name in ["x-request-id", "x-client-request-id"] {
        if let Some(v) = headers.get(name).and_then(|v| v.to_str().ok()) {
            if !v.is_empty() {
                return v.to_string();
            }
        }
    }
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let n = RID_COUNTER.fetch_add(1, Ordering::Relaxed);
    // splitmix64 over time+counter+pid: unique-enough 16 hex chars.
    let mut z =
        nanos ^ (n.wrapping_mul(0x9E37_79B9_7F4A_7C15)) ^ ((std::process::id() as u64) << 32);
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    format!("{:016x}", z ^ (z >> 31))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn level_parse_and_filter() {
        assert_eq!(Level::parse("warning"), Level::Warn);
        assert_eq!(Level::parse("bogus"), Level::Info);
        assert!(Level::Debug < Level::Info);
    }
    #[test]
    fn request_id_header_wins_and_generated_is_16_hex() {
        let mut h = axum::http::HeaderMap::new();
        h.insert("x-client-request-id", "abc123".parse().unwrap());
        assert_eq!(request_id(&h), "abc123");
        let gen = request_id(&axum::http::HeaderMap::new());
        assert_eq!(gen.len(), 16);
        assert!(gen.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(gen, request_id(&axum::http::HeaderMap::new()));
    }
}
