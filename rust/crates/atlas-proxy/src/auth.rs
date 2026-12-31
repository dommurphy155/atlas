//! Auth gate (proxy/auth_gate.py).
//!
//! No-op unless ATLAS_API_TOKEN is set. Loopback peers always pass
//! (local tooling talks credential-free); a missing peer address also
//! passes here (the gate only guards an already-tokened wider bind —
//! routing.rs is the fail-closed one). Non-loopback clients must send
//! `Authorization: Bearer <token>` or `X-Atlas-Token: <token>`; query
//! strings are deliberately never accepted. Comparison is constant-time.

use std::net::IpAddr;

use axum::http::HeaderMap;

use crate::errors::ProxyError;

/// Python is_loopback(): "::1", "localhost", or 127.*.
#[allow(dead_code)] // parity API for Lane B / tests
pub fn is_loopback_host(host: &str) -> bool {
    host == "::1" || host == "localhost" || host.starts_with("127.")
}

pub fn is_loopback_ip(ip: IpAddr) -> bool {
    ip.is_loopback()
}

/// Candidate token from headers (auth_gate._supplied_token).
/// Authorization is checked first; a non-Bearer Authorization value is
/// returned raw, exactly like Python.
pub fn supplied_token(headers: &HeaderMap) -> String {
    if let Some(v) = headers.get("authorization").and_then(|v| v.to_str().ok()) {
        let raw = v.trim();
        if raw.len() >= 7 && raw[..7].eq_ignore_ascii_case("bearer ") {
            return raw[7..].trim().to_string();
        }
        return raw.to_string();
    }
    if let Some(v) = headers.get("x-atlas-token").and_then(|v| v.to_str().ok()) {
        return v.trim().to_string();
    }
    String::new()
}

/// hmac.compare_digest equivalent: constant time in the token length.
pub fn token_matches(supplied: &str, expected: &str) -> bool {
    if supplied.is_empty() || expected.is_empty() {
        return false;
    }
    let (a, b) = (supplied.as_bytes(), expected.as_bytes());
    let mut diff = (a.len() ^ b.len()) as u32;
    for i in 0..a.len().max(b.len()) {
        let x = a.get(i).copied().unwrap_or(0);
        let y = b.get(i).copied().unwrap_or(0);
        diff |= (x ^ y) as u32;
    }
    diff == 0
}

/// Gate decision. Ok(()) = let the request through.
pub fn authorize(peer: Option<IpAddr>, headers: &HeaderMap, token: &str) -> Result<(), ProxyError> {
    if token.is_empty() {
        return Ok(());
    }
    match peer {
        None => Ok(()), // Python: `if not client or is_loopback(client)`
        Some(ip) if is_loopback_ip(ip) => Ok(()),
        Some(_) => {
            if token_matches(&supplied_token(headers), token) {
                Ok(())
            } else {
                Err(ProxyError::unauthorized())
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn headers(pairs: &[(&str, &str)]) -> HeaderMap {
        let mut h = HeaderMap::new();
        for (k, v) in pairs {
            h.insert(
                axum::http::HeaderName::from_bytes(k.as_bytes()).unwrap(),
                v.parse().unwrap(),
            );
        }
        h
    }
    #[test]
    fn gate_semantics() {
        let remote: IpAddr = "203.0.113.9".parse().unwrap();
        let local: IpAddr = "127.0.0.1".parse().unwrap();
        // no token configured: always open
        assert!(authorize(Some(remote), &headers(&[]), "").is_ok());
        // loopback + missing peer pass even with a token set
        assert!(authorize(Some(local), &headers(&[]), "sekret").is_ok());
        assert!(authorize(None, &headers(&[]), "sekret").is_ok());
        // remote needs the token, either header form
        assert!(authorize(Some(remote), &headers(&[]), "sekret").is_err());
        assert!(authorize(
            Some(remote),
            &headers(&[("authorization", "Bearer sekret")]),
            "sekret"
        )
        .is_ok());
        assert!(authorize(
            Some(remote),
            &headers(&[("authorization", "bearer sekret")]),
            "sekret"
        )
        .is_ok());
        assert!(authorize(
            Some(remote),
            &headers(&[("x-atlas-token", "sekret")]),
            "sekret"
        )
        .is_ok());
        assert!(authorize(
            Some(remote),
            &headers(&[("authorization", "Bearer wrong")]),
            "sekret"
        )
        .is_err());
        assert_eq!(
            authorize(Some(remote), &headers(&[]), "sekret")
                .unwrap_err()
                .status,
            401
        );
    }
    #[test]
    fn loopback_host_strings() {
        assert!(is_loopback_host("127.5.0.9"));
        assert!(is_loopback_host("::1"));
        assert!(is_loopback_host("localhost"));
        assert!(!is_loopback_host("0.0.0.0"));
        assert!(!is_loopback_host("192.168.1.2"));
    }
}
