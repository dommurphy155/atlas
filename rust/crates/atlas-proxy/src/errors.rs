//! Client-facing error shapes, byte-for-byte the Python proxy's.
//!
//! Python emits `{"error": {"message": ..., "type": ...[, "code": N]}}`
//! everywhere except FastAPI's HTTPException (the not-ready 503), which
//! is `{"detail": ...}`. Both are preserved here so harnesses that parse
//! either shape keep working after cutover.

use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::json;

#[derive(Debug, Clone)]
pub struct ProxyError {
    pub status: u16,
    pub message: String,
    pub error_type: &'static str,
    /// `code` field; Python includes it on some errors, not others.
    pub code: Option<u16>,
    /// FastAPI HTTPException shape (`{"detail": ...}`) instead of error{}.
    pub detail_shape: bool,
}

impl ProxyError {
    pub fn new(status: u16, message: impl Into<String>, error_type: &'static str) -> Self {
        Self {
            status,
            message: message.into(),
            error_type,
            code: None,
            detail_shape: false,
        }
    }
    pub fn with_code(mut self) -> Self {
        self.code = Some(self.status);
        self
    }
    pub fn body_json(&self) -> serde_json::Value {
        if self.detail_shape {
            return json!({ "detail": self.message });
        }
        let mut err = json!({ "message": self.message, "type": self.error_type });
        if let Some(code) = self.code {
            err["code"] = json!(code);
        }
        json!({ "error": err })
    }

    // --- Exact Python shapes (proxy/routes.py, proxy/proxy.py, main.py) ---
    pub fn invalid_json() -> Self {
        Self::new(400, "invalid json", "invalid_request_error")
    }
    pub fn body_must_be_object() -> Self {
        Self::new(400, "body must be object", "invalid_request_error")
    }
    pub fn body_too_large() -> Self {
        Self::new(413, "request body too large", "invalid_request_error").with_code()
    }
    pub fn response_too_large(max_bytes: usize) -> Self {
        Self::new(
            413,
            format!("Response exceeded max size of {max_bytes} bytes. Use stream=True for large responses."),
            "length",
        )
    }
    pub fn unauthorized() -> Self {
        Self::new(
            401,
            "Unauthorized: this proxy hands out pooled API keys; \
             non-loopback access requires the configured ATLAS_API_TOKEN.",
            "auth_error",
        )
    }
    pub fn route(status: u16, message: impl Into<String>) -> Self {
        let t = if status == 403 {
            "auth_error"
        } else {
            "invalid_request_error"
        };
        Self::new(status, message, t).with_code()
    }
    pub fn no_keys(provider: &str, keyless: bool) -> Self {
        let msg = if keyless {
            format!("{provider} is temporarily cooling down (rate limit). Try again shortly.")
        } else {
            format!("No upstream API keys are configured for provider '{provider}'. Add a key and retry.")
        };
        Self::new(503, msg, "proxy_error").with_code()
    }
    pub fn all_keys_unhealthy(keyless: bool) -> Self {
        let msg = if keyless {
            "Upstream is temporarily rate-limited (cooldown). Try again shortly."
        } else {
            "All upstream API keys are temporarily unavailable (cooldown/suspended). Try again shortly."
        };
        Self::new(503, msg, "proxy_error").with_code()
    }
    pub fn empty_upstream() -> Self {
        Self::new(
            502,
            "Upstream returned an empty response; retry the turn",
            "proxy_error",
        )
        .with_code()
    }
    pub fn upstream_transport(detail: &str) -> Self {
        Self::new(
            502,
            format!("upstream request failed: {detail}"),
            "proxy_error",
        )
        .with_code()
    }
    #[allow(dead_code)] // parity shape, used when core-not-ready path returns
    pub fn not_ready() -> Self {
        let mut e = Self::new(503, "proxy core is not ready (starting up)", "proxy_error");
        e.detail_shape = true;
        e
    }
    pub fn not_implemented(what: &str) -> Self {
        Self::new(
            501,
            format!("{what} is not yet implemented in the Rust proxy"),
            "proxy_error",
        )
        .with_code()
    }
}

impl IntoResponse for ProxyError {
    fn into_response(self) -> Response {
        let status = StatusCode::from_u16(self.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
        (status, Json(self.body_json())).into_response()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shapes_match_python() {
        assert_eq!(
            ProxyError::invalid_json().body_json(),
            json!({"error":{"message":"invalid json","type":"invalid_request_error"}})
        );
        assert_eq!(
            ProxyError::body_too_large().body_json(),
            json!({"error":{"message":"request body too large","type":"invalid_request_error","code":413}})
        );
        assert_eq!(
            ProxyError::not_ready().body_json(),
            json!({"detail":"proxy core is not ready (starting up)"})
        );
        assert_eq!(
            ProxyError::route(403, "x").body_json(),
            json!({"error":{"message":"x","type":"auth_error","code":403}})
        );
        assert_eq!(
            ProxyError::route(400, "x").error_type,
            "invalid_request_error"
        );
        // auth gate error has no code field in Python
        assert!(ProxyError::unauthorized().body_json()["error"]
            .get("code")
            .is_none());
    }
}
