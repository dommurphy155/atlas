//! Per-request provider/model routing (proxy/routing.py).
//!
//! `_atlas_route: {provider, model}` is stripped from the body on every
//! path, honoured only from loopback or with a valid ATLAS_API_TOKEN
//! (fail-closed: unknown peer is NOT loopback here), and never mutates
//! the global provider/pool/runtime file. Auth is checked before
//! validation so remote callers cannot probe the provider registry.

use std::collections::BTreeMap;
use std::net::IpAddr;

use axum::http::HeaderMap;
use serde_json::Value;

use crate::auth::{is_loopback_ip, supplied_token, token_matches};
use crate::config::{normalize_provider, ProviderConfig};
use crate::errors::ProxyError;

pub const ROUTE_FIELD: &str = "_atlas_route";
const MAX_MODEL_LEN: usize = 512;

#[derive(Debug, Clone, PartialEq)]
pub struct AtlasRoute {
    pub provider: String,
    pub model: String,
}

pub fn route_authorized(peer: Option<IpAddr>, headers: &HeaderMap, token: &str) -> bool {
    if let Some(ip) = peer {
        if is_loopback_ip(ip) {
            return true;
        }
    }
    if token.is_empty() {
        return false;
    }
    token_matches(&supplied_token(headers), token)
}

/// Python repr() for a str (single quotes unless the value has one).
fn py_repr(value: &str) -> String {
    if value.contains('\'') && !value.contains('"') {
        format!("\"{}\"", value.replace('\\', "\\\\"))
    } else {
        format!("'{}'", value.replace('\\', "\\\\").replace('\'', "\\'"))
    }
}

/// Pop and validate `_atlas_route` from `body` (mutates it in all cases).
pub fn extract_route(
    peer: Option<IpAddr>,
    headers: &HeaderMap,
    token: &str,
    providers: &BTreeMap<String, ProviderConfig>,
    body: &mut Value,
) -> Result<Option<AtlasRoute>, ProxyError> {
    let obj = match body.as_object_mut() {
        Some(o) => o,
        None => return Ok(None),
    };
    let raw = match obj.remove(ROUTE_FIELD) {
        None => return Ok(None),
        Some(Value::Null) => return Ok(None),
        Some(v) => v,
    };
    if !route_authorized(peer, headers, token) {
        return Err(ProxyError::route(
            403,
            "_atlas_route is only honoured from loopback or with a valid ATLAS_API_TOKEN",
        ));
    }
    let raw_obj = raw.as_object().ok_or_else(|| {
        ProxyError::route(
            400,
            "_atlas_route must be an object {\"provider\": ..., \"model\": ...}",
        )
    })?;
    let provider_raw = raw_obj
        .get("provider")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    if provider_raw.trim().is_empty() {
        return Err(ProxyError::route(
            400,
            "_atlas_route.provider must be a non-empty string",
        ));
    }
    let provider = normalize_provider(provider_raw);
    if !providers.contains_key(&provider) {
        let registered: Vec<&str> = providers.keys().map(|s| s.as_str()).collect();
        return Err(ProxyError::route(
            400,
            format!(
                "unknown _atlas_route provider: {} (registered: {})",
                py_repr(provider_raw.trim()),
                registered.join(", ")
            ),
        ));
    }
    let model_raw = raw_obj.get("model").and_then(|v| v.as_str()).unwrap_or("");
    if model_raw.trim().is_empty() {
        return Err(ProxyError::route(
            400,
            "_atlas_route.model must be a non-empty string",
        ));
    }
    let model = model_raw.trim();
    if model.len() > MAX_MODEL_LEN
        || !model.is_ascii()
        || model
            .chars()
            .any(|c| c.is_whitespace() || (c as u32) < 0x20 || c as u32 == 0x7f)
    {
        return Err(ProxyError::route(
            400,
            "_atlas_route.model is not a valid model id",
        ));
    }
    Ok(Some(AtlasRoute {
        provider,
        model: model.to_string(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::load_providers;
    use serde_json::json;
    fn providers() -> BTreeMap<String, ProviderConfig> {
        load_providers(std::path::Path::new("/tmp/atlas-test-data"))
    }
    #[test]
    fn loopback_route_ok_and_stripped() {
        let mut body = json!({"_atlas_route": {"provider": "nv", "model": "m/1"}, "model": "x"});
        let r = extract_route(
            Some("127.0.0.1".parse().unwrap()),
            &HeaderMap::new(),
            "",
            &providers(),
            &mut body,
        )
        .unwrap()
        .unwrap();
        assert_eq!(
            r,
            AtlasRoute {
                provider: "nvidia".into(),
                model: "m/1".into()
            }
        );
        assert!(body.get("_atlas_route").is_none());
    }
    #[test]
    fn remote_without_token_403_before_validation() {
        let mut body = json!({"_atlas_route": {"provider": "nope", "model": "m"}});
        let e = extract_route(
            Some("203.0.113.1".parse().unwrap()),
            &HeaderMap::new(),
            "tok",
            &providers(),
            &mut body,
        )
        .unwrap_err();
        assert_eq!(e.status, 403);
        assert!(
            body.get("_atlas_route").is_none(),
            "stripped even on reject"
        );
    }
    #[test]
    fn unknown_provider_and_bad_model_400() {
        let local: IpAddr = "127.0.0.1".parse().unwrap();
        let mut b = json!({"_atlas_route": {"provider": "nope", "model": "m"}});
        assert_eq!(
            extract_route(Some(local), &HeaderMap::new(), "", &providers(), &mut b)
                .unwrap_err()
                .status,
            400
        );
        let mut b = json!({"_atlas_route": {"provider": "kilo", "model": "has space"}});
        assert_eq!(
            extract_route(Some(local), &HeaderMap::new(), "", &providers(), &mut b)
                .unwrap_err()
                .status,
            400
        );
        let mut b = json!({"_atlas_route": null, "model": "x"});
        assert!(
            extract_route(Some(local), &HeaderMap::new(), "", &providers(), &mut b)
                .unwrap()
                .is_none()
        );
        let mut b = json!({"model": "x"});
        assert!(
            extract_route(Some(local), &HeaderMap::new(), "", &providers(), &mut b)
                .unwrap()
                .is_none()
        );
    }
}
