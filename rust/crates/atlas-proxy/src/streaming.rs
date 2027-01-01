//! SSE framing, stream classification, empty-response recovery and
//! streaming translators (OpenAI <-> Anthropic, passthrough).
//!
//! Rust port of `proxy/streaming.py`, `proxy/classify.py`,
//! `proxy/utils.py` (done-frame check) and the pure helpers in
//! `proxy/proxy.py` / `proxy/routes.py` (empty-retry mutation,
//! probe classification, terminal tails, `_stream_openai_to_anthropic`
//! scaffolding). All state machines are pure: the coordinator owns
//! sockets, timers, key-pool accounting and semaphore release, and
//! feeds bytes in / writes frames out. Side effects Python performed
//! inline (mark_error etc.) surface as [`StreamAction`]s.
//!
//! Coordinator wiring: `pub mod streaming;`. Requires `serde_json`
//! and `crate::translation`.

use crate::translation::{
    anthropic_stop_reason, get, get_str, py_str, split_unclosed_think_final, stringify_args,
    truthy, truthy_opt,
};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashSet};

pub const KEEPALIVE_FRAME: &[u8] = b": keepalive\n\n";
/// config defaults: PROXY_KEEPALIVE_SECONDS / STREAM_FIRST_BYTE_TIMEOUT
/// / STREAM_IDLE_TIMEOUT (seconds; 0 disables the timeouts).
pub const DEFAULT_KEEPALIVE_SECONDS: f64 = 15.0;
pub const DEFAULT_STREAM_IDLE_TIMEOUT: f64 = 60.0;
/// config.EMPTY_RESPONSE_MAX_RETRIES default.
pub const DEFAULT_EMPTY_RESPONSE_MAX_RETRIES: i64 = 5;
/// config.NVIDIA_MAX_REPAIR_ATTEMPTS default.
pub const DEFAULT_NVIDIA_MAX_REPAIR_ATTEMPTS: usize = 4;
/// Pre-content probe buffer cap (proxy._probe_empty_openai_stream).
pub const PROBE_CAP_BYTES: usize = 4 * 1024 * 1024;

// ---------------------------------------------------------------------------
// SSE framing
// ---------------------------------------------------------------------------

/// Split complete SSE frames out of `buffer`; returns (frames,
/// remainder). Frames exclude their terminator. Algorithm ported
/// faithfully from Python, including its preference for `\n\n` over an
/// earlier `\r\n\r\n` when both appear in one buffer.
pub fn split_sse_frames(buffer: &[u8]) -> (Vec<Vec<u8>>, Vec<u8>) {
    let mut frames: Vec<Vec<u8>> = Vec::new();
    let mut buf: &[u8] = buffer;
    loop {
        let (sep, width) = match find_subslice(buf, b"\n\n") {
            Some(i) => (i, 2),
            None => match find_subslice(buf, b"\r\n\r\n") {
                Some(i) => (i, 4),
                None => break,
            },
        };
        frames.push(buf[..sep].to_vec());
        buf = &buf[sep + width..];
    }
    (frames, buf.to_vec())
}

pub(crate) fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || haystack.len() < needle.len() {
        return None;
    }
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// One parsed SSE frame.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SseFrame {
    pub event: Option<String>,
    /// Concatenated `data:` payload (Python joins pieces directly in
    /// classify; the spec joins with \n — `data_lines` keeps both).
    pub data: Option<Vec<u8>>,
    pub data_lines: Vec<Vec<u8>>,
    pub id: Option<String>,
    pub retry: Option<String>,
    pub comments: Vec<String>,
}

impl SseFrame {
    pub fn data_str(&self) -> Option<String> {
        self.data
            .as_ref()
            .map(|d| String::from_utf8_lossy(d).into_owned())
    }

    pub fn is_done(&self) -> bool {
        self.data
            .as_ref()
            .map(|d| d.trim_ascii() == b"[DONE]")
            .unwrap_or(false)
    }

    pub fn json(&self) -> Option<Value> {
        let data = self.data.as_ref()?;
        if data.trim_ascii() == b"[DONE]" {
            return None;
        }
        serde_json::from_slice::<Value>(data).ok()
    }
}

/// Parse one frame (without terminator) into event/data/id/retry.
pub fn parse_sse_frame(frame: &[u8]) -> SseFrame {
    let mut out = SseFrame::default();
    for raw_line in frame.split(|b| *b == b'\n') {
        let line = strip_cr(raw_line);
        if line.is_empty() {
            continue;
        }
        if let Some(comment) = line.strip_prefix(b":") {
            out.comments
                .push(String::from_utf8_lossy(comment).trim().to_string());
            continue;
        }
        let (field, value): (&[u8], &[u8]) = match line.iter().position(|b| *b == b':') {
            Some(i) => {
                let mut v = &line[i + 1..];
                if v.first() == Some(&b' ') {
                    v = &v[1..];
                }
                (&line[..i], v)
            }
            None => (line, b""),
        };
        match field {
            b"event" => out.event = Some(String::from_utf8_lossy(value).trim().to_string()),
            b"data" => {
                let piece = value.trim_ascii().to_vec();
                out.data = Some(match out.data.take() {
                    None => piece.clone(),
                    Some(mut prev) => {
                        prev.extend_from_slice(&piece);
                        prev
                    }
                });
                out.data_lines.push(piece);
            }
            b"id" => out.id = Some(String::from_utf8_lossy(value).to_string()),
            b"retry" => out.retry = Some(String::from_utf8_lossy(value).to_string()),
            _ => {}
        }
    }
    out
}

fn strip_cr(line: &[u8]) -> &[u8] {
    let mut l = line;
    while l.last() == Some(&b'\r') {
        l = &l[..l.len() - 1];
    }
    while l.first() == Some(&b'\r') {
        l = &l[1..];
    }
    l
}

/// `event: X\ndata: {json}\n\n` (routes._sse_event).
pub fn sse_event(event: &str, data: &Value) -> Vec<u8> {
    format!("event: {}\ndata: {}\n\n", event, data).into_bytes()
}

/// `data: {json}\n\n`.
pub fn sse_data(data: &Value) -> Vec<u8> {
    format!("data: {}\n\n", data).into_bytes()
}

pub const DONE_FRAME: &[u8] = b"data: [DONE]\n\n";

/// True for OpenAI-style end markers (utils.is_openai_done_frame).
/// Note: an empty/whitespace frame also returns true (Python parity).
pub fn is_openai_done_frame(frame: &[u8]) -> bool {
    let text: Vec<u8> = {
        let mut v = Vec::with_capacity(frame.len());
        let mut i = 0;
        while i < frame.len() {
            if frame[i] == b'\r' && i + 1 < frame.len() && frame[i + 1] == b'\n' {
                v.push(b'\n');
                i += 2;
            } else {
                v.push(frame[i]);
                i += 1;
            }
        }
        v
    };
    let text = text.trim_ascii();
    if text.is_empty() {
        return true;
    }
    for line in text.split(|b| *b == b'\n') {
        let line = line.trim_ascii();
        if let Some(payload) = line.strip_prefix(b"data:") {
            if payload.trim_ascii() == b"[DONE]" {
                return true;
            }
        }
        if line == b"event: data" && find_subslice(text, b"[DONE]").is_some() {
            return true;
        }
    }
    false
}

// ---------------------------------------------------------------------------
// SSE frame classification (classify.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
pub struct SseError {
    pub kind: String,
    pub raw_type: Option<String>,
    pub message: String,
    pub code: Value,
}

impl SseError {
    /// HTTP status for key-pool bookkeeping (classify._KIND_TO_STATUS).
    pub fn status(&self) -> u16 {
        kind_to_status(&self.kind)
    }

    /// Prompt/request fault: deterministic for this body; do not
    /// penalise the key, do not retry on another key.
    pub fn is_prompt_fault(&self) -> bool {
        NON_RETRYABLE_PROMPT_KINDS.contains(&self.kind.as_str())
    }
}

pub const NON_RETRYABLE_PROMPT_KINDS: [&str; 2] = ["content_filtered", "context_length"];

pub fn kind_to_status(kind: &str) -> u16 {
    match kind {
        "rate_limit" | "concurrency" => 429,
        "idle_timeout" => 408,
        "overloaded" => 503,
        "context_length" | "content_filtered" => 400,
        _ => 502,
    }
}

/// Structurally classify one SSE frame as a provider error event, or
/// ordinary content (None). Never substring-matches raw frame text;
/// only the event name and well-known error-shape JSON keys.
pub fn classify_sse_frame(frame: &[u8]) -> Option<SseError> {
    let mut event_name: Option<String> = None;
    let mut data_raw: Option<Vec<u8>> = None;
    for raw_line in frame.split(|b| *b == b'\n') {
        let line = strip_cr(raw_line);
        if let Some(rest) = line.strip_prefix(b"event:") {
            event_name = Some(String::from_utf8_lossy(rest).trim().to_string());
        } else if let Some(rest) = line.strip_prefix(b"data:") {
            let piece = rest.trim_ascii().to_vec();
            data_raw = Some(match data_raw.take() {
                None => piece,
                Some(mut prev) => {
                    prev.extend_from_slice(&piece);
                    prev
                }
            });
        }
    }
    let is_named_error = event_name.as_deref() == Some("error");
    let obj: Option<Value> = match &data_raw {
        Some(d) if !d.is_empty() && d.trim_ascii() != b"[DONE]" => {
            serde_json::from_slice::<Value>(d).ok()
        }
        _ => None,
    };
    let obj = match obj {
        Some(o) if o.is_object() => o,
        _ => {
            if is_named_error {
                return Some(SseError {
                    kind: "generic_error".to_string(),
                    raw_type: None,
                    message: String::new(),
                    code: Value::Null,
                });
            }
            return None;
        }
    };
    let top_type = get_str(&obj, "type").map(|s| s.to_string());
    let err_obj = get(&obj, "error").filter(|e| e.is_object()).cloned();
    if !is_named_error && top_type.as_deref() != Some("error") && err_obj.is_none() {
        return None;
    }
    let (err_type, err_message, err_code) = if let Some(err) = &err_obj {
        (
            get_str(err, "type").unwrap_or("").to_lowercase(),
            get(err, "message")
                .map(|m| {
                    if m.is_null() {
                        String::new()
                    } else {
                        py_str(m)
                    }
                })
                .unwrap_or_default(),
            get(err, "code").cloned().unwrap_or(Value::Null),
        )
    } else {
        (
            String::new(),
            get(&obj, "message")
                .map(|m| {
                    if m.is_null() {
                        String::new()
                    } else {
                        py_str(m)
                    }
                })
                .unwrap_or_default(),
            Value::Null,
        )
    };
    let hay = format!("{} {}", err_type, err_message).to_lowercase();
    let has = |words: &[&str]| words.iter().any(|w| hay.contains(w));
    let filter_words = [
        "filtered due to the prompt",
        "content management policy",
        "content policy",
        "content filtered",
        "policy_violation",
        "policy violation",
    ];
    let kind = if has(&filter_words)
        || err_type == "invalid_request_error"
        || err_type == "content_policy_violation"
    {
        // invalid_request_error alone is broad, but in this structural
        // gate Python still maps it to content_filtered.
        "content_filtered"
    } else if has(&[
        "context_length",
        "context length",
        "too many tokens",
        "maximum context",
        "prompt is too long",
        "input length",
        "token limit",
        "context_length_exceeded",
    ]) {
        "context_length"
    } else if has(&[
        "rate_limit",
        "rate limit",
        "tpm",
        "rpm",
        "too many requests",
    ]) {
        "rate_limit"
    } else if has(&["concurrent", "concurrency", "max_concurrent"]) {
        "concurrency"
    } else if has(&["idle timeout", "upstream idle", "idle_timeout"]) {
        "idle_timeout"
    } else if has(&[
        "overloaded",
        "resourceexhausted",
        "resource_exhausted",
        "capacity",
        "unavailable",
        "server_error",
    ]) {
        "overloaded"
    } else {
        "generic_error"
    };
    Some(SseError {
        kind: kind.to_string(),
        raw_type: if err_type.is_empty() {
            top_type
        } else {
            Some(err_type)
        },
        message: err_message,
        code: err_code,
    })
}

/// True when a frame carries visible assistant content (Anthropic or
/// OpenAI shape). Bare finish_reason is NOT content.
pub fn is_content_sse_frame(frame: &[u8]) -> bool {
    if find_subslice(frame, b"data:").is_none() {
        return false;
    }
    let mut data_raw: Option<Vec<u8>> = None;
    for raw_line in frame.split(|b| *b == b'\n') {
        let line = strip_cr(raw_line);
        if let Some(rest) = line.strip_prefix(b"data:") {
            data_raw = Some(rest.trim_ascii().to_vec());
            break;
        }
    }
    let data_raw = match data_raw {
        Some(d) if !d.is_empty() && d.trim_ascii() != b"[DONE]" => d,
        _ => return false,
    };
    let obj: Value = match serde_json::from_slice::<Value>(&data_raw) {
        Ok(v) if v.is_object() => v,
        _ => return false,
    };
    match get_str(&obj, "type").unwrap_or("") {
        "content_block_delta" => {
            let delta = get(&obj, "delta").cloned().unwrap_or_else(|| json!({}));
            matches!(
                get_str(&delta, "type"),
                Some("text_delta") | Some("input_json_delta") | Some("thinking_delta")
            )
        }
        "content_block_start" => {
            let block = get(&obj, "content_block")
                .cloned()
                .unwrap_or_else(|| json!({}));
            matches!(
                get_str(&block, "type"),
                Some("text") | Some("tool_use") | Some("thinking")
            )
        }
        "message_start" => true,
        _ => {
            if let Some(choices) = get(&obj, "choices").and_then(|c| c.as_array()) {
                for ch in choices {
                    if !ch.is_object() {
                        continue;
                    }
                    let delta = get(ch, "delta").cloned().unwrap_or_else(|| json!({}));
                    if truthy_opt(get(&delta, "content"))
                        || truthy_opt(get(&delta, "tool_calls"))
                        || truthy_opt(get(&delta, "reasoning_content"))
                        || truthy_opt(get(&delta, "reasoning"))
                        || truthy_opt(get(&delta, "reasoning_details"))
                    {
                        return true;
                    }
                }
            }
            false
        }
    }
}

/// True when a non-streaming 200 body carries no usable output.
/// Reasoning-only and tool-call-only are valid output.
pub fn is_empty_response_body(data: &[u8]) -> bool {
    if data.is_empty() {
        return true;
    }
    let obj: Value = match serde_json::from_slice::<Value>(data) {
        Ok(v) => v,
        Err(_) => return true,
    };
    if !obj.is_object() {
        return true;
    }
    let choices = get(&obj, "choices").filter(|c| truthy(c));
    let choices = match choices.and_then(|c| c.as_array()) {
        Some(c) => c.clone(),
        None => {
            if get_str(&obj, "type") == Some("message") || get(&obj, "output").is_some() {
                return false;
            }
            return true;
        }
    };
    for ch in &choices {
        if !ch.is_object() {
            continue;
        }
        let msg = get(ch, "message").cloned().unwrap_or_else(|| json!({}));
        if truthy_opt(get(&msg, "tool_calls")) {
            return false;
        }
        match get(&msg, "content") {
            Some(Value::String(s)) if !s.trim().is_empty() => return false,
            Some(Value::Array(a)) if !a.is_empty() => return false,
            _ => {}
        }
        for rk in ["reasoning_content", "reasoning", "thinking"] {
            if let Some(s) = get_str(&msg, rk) {
                if !s.trim().is_empty() {
                    return false;
                }
            }
        }
        if truthy_opt(get(ch, "text")) {
            return false;
        }
    }
    true
}

// ---------------------------------------------------------------------------
// 403 classification (classify._classify_403)
// ---------------------------------------------------------------------------

pub const AUTH_CODE_TOKENS: [&str; 11] = [
    "invalid_api_key",
    "invalid-api-key",
    "authentication_error",
    "unauthenticated",
    "invalid_credentials",
    "bad_credentials",
    "expired_api_key",
    "revoked_api_key",
    "api_key_revoked",
    "invalid_access_token",
    "access_token_expired",
];

pub const PERMISSION_CODE_TOKENS: [&str; 8] = [
    "permission_denied",
    "permission-denied",
    "forbidden",
    "model_not_entitled",
    "not_entitled",
    "insufficient_permissions",
    "access_denied",
    "quota_exceeded",
];

pub const AUTH_EXACT_PHRASES: [&str; 9] = [
    "invalid api key",
    "invalid_api_key",
    "invalid-api-key",
    "invalid credentials",
    "bad credentials",
    "invalid authorization",
    "authorization failed",
    "api key revoked",
    "expired api key",
];

const MAX_SCAN_DEPTH: usize = 12;
const MAX_CLASSIFY_BODY_BYTES: usize = 64 * 1024;
const MAX_FIELD_CHARS: usize = 512;
const MAX_FIELD_TOKENS: usize = 64;
const MAX_SUFFIX_SEGMENTS: usize = 8;

/// NFKC-ish fold + Cf strip + lower. Full NFKC needs a unicode table
/// (flagged: `unicode-normalization` crate would close the gap);
/// full-width ASCII and format chars, the observed mangling vectors,
/// are handled here.
pub fn normalize_classifier_field(value: &Value) -> String {
    let s = match value {
        Value::Null => return String::new(),
        Value::Bool(_) => return String::new(),
        Value::Number(n) => match n.as_f64() {
            Some(f) if f.fract() == 0.0 => format!("{}", f as i64),
            _ => n.to_string(),
        },
        Value::String(s) => s.clone(),
        _ => return String::new(),
    };
    let mut out = String::with_capacity(s.len());
    for ch in s.chars() {
        let cp = ch as u32;
        if (0x200b..=0x200f).contains(&cp)
            || (0x202a..=0x202e).contains(&cp)
            || (0x2060..=0x2064).contains(&cp)
            || cp == 0xfeff
        {
            continue;
        }
        if (0xff01..=0xff5e).contains(&cp) {
            out.push(char::from_u32(cp - 0xfee0).unwrap_or(ch));
        } else if cp == 0x3000 {
            out.push(' ');
        } else {
            out.push(ch);
        }
    }
    out.trim().to_lowercase()
}

fn boundary_search(haystack: &str, token: &str) -> bool {
    if token.is_empty() {
        return false;
    }
    let bytes = haystack.as_bytes();
    let mut start = 0;
    while let Some(pos) = haystack[start..].find(token) {
        let i = start + pos;
        let before_ok = i == 0 || {
            let c = bytes[i - 1] as char;
            !(c.is_ascii_alphanumeric() || c == '_' || c == '-')
        };
        let end = i + token.len();
        let after_ok = end >= bytes.len() || {
            let c = bytes[end] as char;
            !(c.is_ascii_alphanumeric() || c == '_' || c == '-')
        };
        if before_ok && after_ok {
            return true;
        }
        start = i + 1;
        if start > haystack.len() {
            break;
        }
    }
    false
}

pub fn classifier_tokens(value: &Value) -> HashSet<String> {
    let s = normalize_classifier_field(value);
    if s.is_empty() || s.chars().count() > MAX_FIELD_CHARS {
        return HashSet::new();
    }
    let parts: HashSet<String> = s
        .split(|c: char| !(c.is_ascii_alphanumeric() || c == '_' || c == '-'))
        .filter(|t| !t.is_empty())
        .map(|t| t.to_string())
        .collect();
    if parts.len() > MAX_FIELD_TOKENS {
        return HashSet::new();
    }
    let mut extra: HashSet<String> = HashSet::new();
    for part in &parts {
        if part.len() > 128 {
            continue;
        }
        let segs: Vec<&str> = part
            .split(['_', '-'])
            .filter(|seg| !seg.is_empty())
            .collect();
        if segs.len() > MAX_SUFFIX_SEGMENTS {
            continue;
        }
        for i in 0..segs.len() {
            let joined_u = segs[i..].join("_");
            let joined_h = segs[i..].join("-");
            if i == 0 {
                extra.insert(joined_u);
                extra.insert(joined_h);
                continue;
            }
            if boundary_search(&s, &joined_u) {
                extra.insert(joined_u);
            }
            if boundary_search(&s, &joined_h) {
                extra.insert(joined_h);
            }
        }
    }
    for tok in AUTH_CODE_TOKENS.iter().chain(PERMISSION_CODE_TOKENS.iter()) {
        if s.contains(tok) && boundary_search(&s, tok) {
            extra.insert(tok.to_string());
        }
    }
    parts.union(&extra).cloned().collect()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ForbiddenClass {
    /// Credential-specific code/type token.
    Auth,
    /// Exact whole-field credential phrase (weakest signal).
    AuthExact,
    /// Everything else, incl. explicit permission tokens.
    Permission,
}

impl ForbiddenClass {
    pub fn as_str(&self) -> &'static str {
        match self {
            ForbiddenClass::Auth => "auth",
            ForbiddenClass::AuthExact => "auth-exact",
            ForbiddenClass::Permission => "permission",
        }
    }
}

/// Structured 403 classification: permission tokens win, then auth
/// tokens, then exact-phrase fallback. Fail-closed on hostile bodies.
pub fn classify_403(body: &[u8]) -> ForbiddenClass {
    if body.len() > MAX_CLASSIFY_BODY_BYTES {
        return ForbiddenClass::Permission;
    }
    let obj: Value = match serde_json::from_slice::<Value>(body) {
        Ok(v) if v.is_object() => v,
        _ => return ForbiddenClass::Permission,
    };
    let mut auth_found = false;
    let mut perm_found = false;
    let mut exact_found = false;

    fn scan_codeish(value: Option<&Value>, auth: &mut bool, perm: &mut bool) {
        let Some(value) = value else { return };
        let exact = normalize_classifier_field(value);
        if AUTH_CODE_TOKENS.contains(&exact.as_str()) {
            *auth = true;
        }
        if PERMISSION_CODE_TOKENS.contains(&exact.as_str()) {
            *perm = true;
        }
        for tok in classifier_tokens(value) {
            if AUTH_CODE_TOKENS.contains(&tok.as_str()) {
                *auth = true;
            }
            if PERMISSION_CODE_TOKENS.contains(&tok.as_str()) {
                *perm = true;
            }
        }
    }

    fn scan_container(container: Option<&Value>, depth: usize, auth: &mut bool, perm: &mut bool) {
        if depth > MAX_SCAN_DEPTH {
            return;
        }
        match container {
            Some(Value::Object(o)) => {
                for key in ["code", "type", "error_code", "error_type"] {
                    scan_codeish(o.get(key), auth, perm);
                }
                for nested in o.values() {
                    if nested.is_object() || nested.is_array() {
                        scan_container(Some(nested), depth + 1, auth, perm);
                    }
                }
            }
            Some(Value::Array(items)) => {
                for item in items {
                    scan_container(Some(item), depth + 1, auth, perm);
                }
            }
            _ => {}
        }
    }

    scan_container(get(&obj, "error"), 0, &mut auth_found, &mut perm_found);
    scan_container(get(&obj, "detail"), 0, &mut auth_found, &mut perm_found);
    for key in ["type", "code", "status_code", "error_code", "error_type"] {
        scan_codeish(get(&obj, key), &mut auth_found, &mut perm_found);
    }

    let mut scan_exact = |value: Option<&Value>| {
        if let Some(v) = value {
            let s = normalize_classifier_field(v);
            if AUTH_EXACT_PHRASES.contains(&s.as_str()) {
                exact_found = true;
            }
        }
    };
    match get(&obj, "error") {
        Some(e) if e.is_object() => scan_exact(get(e, "message")),
        Some(e) if e.is_string() => scan_exact(Some(e)),
        _ => {}
    }
    match get(&obj, "detail") {
        Some(d) if d.is_string() => scan_exact(Some(d)),
        Some(d) if d.is_object() => scan_exact(get(d, "message")),
        _ => {}
    }
    scan_exact(get(&obj, "message"));

    if perm_found {
        ForbiddenClass::Permission
    } else if auth_found {
        ForbiddenClass::Auth
    } else if exact_found {
        ForbiddenClass::AuthExact
    } else {
        ForbiddenClass::Permission
    }
}

/// OpenRouter's agentic-harness eligibility rejection.
pub fn is_agentic_harness_gate(status: u16, body: &[u8]) -> bool {
    status == 403
        && find_subslice(
            &body.to_ascii_lowercase(),
            b"only available on agentic harnesses",
        )
        .is_some()
}

// ---------------------------------------------------------------------------
// 400 repair + model enforcement (classify.py)
// ---------------------------------------------------------------------------

/// Parse NVIDIA's `Unsupported parameter(s): ...` 400 message.
pub fn unsupported_params_from_body(data: &[u8]) -> Vec<String> {
    let text = String::from_utf8_lossy(data);
    let lower = text.to_lowercase();
    let Some(pos) = lower.find("unsupported parameter(s)") else {
        return Vec::new();
    };
    let rest = &text[pos + "unsupported parameter(s)".len()..];
    let rest = rest.trim_start();
    let Some(rest) = rest.strip_prefix(':') else {
        return Vec::new();
    };
    let raw = match rest.find('"') {
        Some(end) => &rest[..end],
        None => rest,
    };
    let mut fields: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut chars = raw.chars().peekable();
    while let Some(c) = chars.next() {
        if c.is_ascii_alphabetic() || c == '_' {
            cur.push(c);
            while let Some(&n) = chars.peek() {
                if n.is_ascii_alphanumeric() || n == '_' {
                    cur.push(n);
                    chars.next();
                } else {
                    break;
                }
            }
            if !matches!(
                cur.to_lowercase().as_str(),
                "and" | "or" | "parameter" | "parameters"
            ) {
                fields.push(cur.clone());
            }
            cur.clear();
        }
    }
    fields
}

pub const REPAIR_FIELDS_400: [&str; 3] = ["reasoning", "reasoning_effort", "parallel_tool_calls"];
pub const REPAIR_MAX_ATTEMPTS_400: usize = 3;

/// Fields to strip for the next repair attempt, in order. NVIDIA names
/// offenders in its 400; otherwise a conservative cumulative fallback.
pub fn repair_fields_for_status(
    error_body: &[u8],
    provider_is_openai_compatible: bool,
    nvidia_max_repair_attempts: usize,
) -> Vec<String> {
    let named = unsupported_params_from_body(error_body);
    if provider_is_openai_compatible {
        let max_steps = nvidia_max_repair_attempts.max(1);
        let fallback = [
            "output_config",
            "reasoning",
            "system",
            "reasoning_effort",
            "verbosity",
            "structured_outputs",
        ];
        let source: Vec<String> = if named.is_empty() {
            fallback.iter().map(|s| s.to_string()).collect()
        } else {
            named
        };
        return source.into_iter().take(max_steps).collect();
    }
    if named.is_empty() {
        REPAIR_FIELDS_400.iter().map(|s| s.to_string()).collect()
    } else {
        named
    }
}

/// Copy of body with top-level fields removed; None when nothing
/// changed (never retry an identical payload) or body is not an object.
pub fn strip_body_fields(body: Option<&[u8]>, fields: &[&str]) -> Option<Vec<u8>> {
    let body = body?;
    let mut parsed: Value = serde_json::from_slice::<Value>(body).ok()?;
    let obj = parsed.as_object_mut()?;
    let mut changed = false;
    for f in fields {
        if obj.remove(*f).is_some() {
            changed = true;
        }
    }
    if changed {
        Some(parsed.to_string().into_bytes())
    } else {
        None
    }
}

/// Cumulative 400-repair steps: [(step_no, fields, repaired_body)] for
/// steps 1..max-1, skipping no-op strips and stopping when a repaired
/// body is identical to the original (never resend identical).
/// max = NVIDIA_MAX_REPAIR_ATTEMPTS for OpenAI-compatible providers,
/// else 3. (proxy.ProxyCore._repair_attempts)
pub fn repair_attempts(
    body: Option<&[u8]>,
    error_body: &[u8],
    provider_is_openai_compatible: bool,
    nvidia_max_repair_attempts: usize,
) -> Vec<(usize, Vec<String>, Vec<u8>)> {
    let fields = repair_fields_for_status(
        error_body,
        provider_is_openai_compatible,
        nvidia_max_repair_attempts,
    );
    let max_attempts = if provider_is_openai_compatible {
        nvidia_max_repair_attempts.max(1)
    } else {
        REPAIR_MAX_ATTEMPTS_400
    };
    let mut out = Vec::new();
    for step in 1..max_attempts {
        let take = step.min(fields.len());
        let step_fields: Vec<String> = fields[..take].to_vec();
        let refs: Vec<&str> = step_fields.iter().map(|s| s.as_str()).collect();
        let Some(repaired) = strip_body_fields(body, &refs) else {
            continue;
        };
        if Some(repaired.as_slice()) == body {
            break;
        }
        out.push((step, step_fields, repaired));
    }
    out
}

/// Authoritative provider/model override on an outgoing payload.
/// `_atlas_route` is always stripped. Routed model wins exactly;
/// force-default replaces the model (Dahl catalogue whitelist kept:
/// sibling trial/prepaid models stay selectable, not free-tier).
/// Non-JSON bodies pass through unchanged.
pub fn enforce_default_model(
    body: Option<&[u8]>,
    provider: &str,
    routed_model: Option<&str>,
    force_default_model: bool,
    default_model: &str,
    dahl_catalogue_models: &[String],
) -> Option<Vec<u8>> {
    let body = body?;
    let mut parsed: Value = match serde_json::from_slice::<Value>(body) {
        Ok(v) if v.is_object() => v,
        _ => return Some(body.to_vec()),
    };
    let obj = parsed.as_object_mut().unwrap();
    let stripped = obj.remove("_atlas_route").is_some();
    if let Some(routed) = routed_model {
        obj.insert("model".to_string(), json!(routed));
        return Some(parsed.to_string().into_bytes());
    }
    if !force_default_model || !obj.contains_key("model") {
        return Some(if stripped {
            parsed.to_string().into_bytes()
        } else {
            body.to_vec()
        });
    }
    if provider == "dahl" {
        if let Some(model) = obj.get("model").and_then(|m| m.as_str()) {
            if dahl_catalogue_models.iter().any(|m| m == model) {
                return Some(if stripped {
                    parsed.to_string().into_bytes()
                } else {
                    body.to_vec()
                });
            }
        }
    }
    obj.insert("model".to_string(), json!(default_model));
    Some(parsed.to_string().into_bytes())
}

pub fn body_model(body: Option<&[u8]>) -> String {
    body.and_then(|b| serde_json::from_slice::<Value>(b).ok())
        .and_then(|v| get_str(&v, "model").map(|s| s.to_string()))
        .unwrap_or_default()
}

pub fn with_body_model(body: Option<&[u8]>, model: &str) -> Option<Vec<u8>> {
    let body = body?;
    let mut parsed: Value = match serde_json::from_slice::<Value>(body) {
        Ok(v) if v.is_object() => v,
        _ => return Some(body.to_vec()),
    };
    parsed
        .as_object_mut()
        .unwrap()
        .insert("model".to_string(), json!(model));
    Some(parsed.to_string().into_bytes())
}

/// True if a 400 body reports a duplicate reasoning_content field.
pub fn is_duplicate_reasoning_error(body: &[u8]) -> bool {
    let text = String::from_utf8_lossy(body);
    text.contains("duplicate field") && text.contains("reasoning_content")
}

/// Upstream error body to log-safe text (credential fields redacted).
pub fn redact_error_body(data: &[u8]) -> String {
    let text = String::from_utf8_lossy(data).into_owned();
    if let Ok(mut parsed) = serde_json::from_str::<Value>(&text) {
        if let Some(obj) = parsed.as_object_mut() {
            for field in [
                "api_key",
                "apiKey",
                "key",
                "token",
                "access_token",
                "authorization",
            ] {
                if obj.contains_key(field) {
                    obj.insert(field.to_string(), json!("[REDACTED]"));
                }
            }
            return parsed.to_string();
        }
    }
    text
}

/// Capacity 429s (model/shared-pool), not credential faults.
pub fn is_capacity_429(status: u16, data: Option<&[u8]>) -> bool {
    if status != 429 {
        return false;
    }
    let Some(data) = data.filter(|d| !d.is_empty()) else {
        return false;
    };
    let text = String::from_utf8_lossy(data).to_lowercase();
    text.contains("model_concurrency")
        || text.contains("upstream_provider_shared_pool")
        || text.contains("at concurrency capacity")
}

pub const DAHL_FALLBACK_MODELS: [&str; 3] = [
    "MiniMaxAI/MiniMax-M2.7",
    "deepseek-ai/DeepSeek-V4-Flash-0731",
    "zai-org/GLM-5.3-Flash",
];

/// Models Dahl says are available in a model_concurrency 429 body,
/// in the order Dahl listed them.
pub fn dahl_available_models(data: Option<&[u8]>) -> Vec<String> {
    let Some(data) = data else { return Vec::new() };
    let text = String::from_utf8_lossy(data);
    let marker = "Other models available now:";
    let Some(pos) = text.find(marker) else {
        return Vec::new();
    };
    let tail = &text[pos + marker.len()..];
    let mut found: Vec<(usize, String)> = DAHL_FALLBACK_MODELS
        .iter()
        .filter_map(|m| tail.find(m).map(|p| (p, m.to_string())))
        .collect();
    found.sort();
    found.into_iter().map(|(_, m)| m).collect()
}

/// Retry-After header (delta-seconds or IMF-fixdate) to seconds.
/// `now_epoch` is supplied by the caller (pure).
pub fn retry_after_seconds(headers: &[(String, String)], now_epoch: f64) -> Option<f64> {
    let raw = headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case("retry-after"))
        .map(|(_, v)| v.trim().to_string())?;
    if raw.is_empty() {
        return None;
    }
    if let Ok(secs) = raw.parse::<f64>() {
        return Some(secs.max(0.0));
    }
    let epoch = parse_imf_fixdate(&raw)?;
    Some((epoch - now_epoch).max(0.0))
}

/// `Sun, 06 Nov 1994 08:49:37 GMT` to epoch seconds.
pub fn parse_imf_fixdate(s: &str) -> Option<f64> {
    let parts: Vec<&str> = s.split_whitespace().collect();
    if parts.len() != 6 {
        return None;
    }
    let day: i64 = parts[1].parse().ok()?;
    let month = match parts[2] {
        "Jan" => 1,
        "Feb" => 2,
        "Mar" => 3,
        "Apr" => 4,
        "May" => 5,
        "Jun" => 6,
        "Jul" => 7,
        "Aug" => 8,
        "Sep" => 9,
        "Oct" => 10,
        "Nov" => 11,
        "Dec" => 12,
        _ => return None,
    };
    let year: i64 = parts[3].parse().ok()?;
    let time: Vec<i64> = parts[4]
        .split(':')
        .map(|p| p.parse::<i64>())
        .collect::<Result<_, _>>()
        .ok()?;
    if time.len() != 3 {
        return None;
    }
    // Days from civil (Howard Hinnant's algorithm).
    let y = if month <= 2 { year - 1 } else { year };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (month + 9) % 12;
    let doy = (153 * mp + 2) / 5 + day - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    Some((days * 86400 + time[0] * 3600 + time[1] * 60 + time[2]) as f64)
}

// ---------------------------------------------------------------------------
// Empty-response recovery (proxy.py)
// ---------------------------------------------------------------------------

/// Silent reinforcement appended on empty-response retries. Verbatim.
pub const EMPTY_RETRY_REINFORCEMENT: &str = "[System note: your previous response returned empty. Do not mention this note. Do not stop, do not summarise, do not report back, and do not ask anything. Resume the task exactly where you left off, make your next tool call if the task needs one, and keep working until the task is complete.]";

/// Backoff before the retry following empty attempt `attempt`:
/// base, 2*base, 4*base, capped at 8*base. base<=0 disables.
pub fn empty_retry_delay(attempt: i64, base_seconds: f64) -> f64 {
    if base_seconds <= 0.0 {
        return 0.0;
    }
    (base_seconds * 2f64.powi(attempt.max(0) as i32)).min(8.0 * base_seconds)
}

pub fn message_contains_text(message: &Value, text: &str) -> bool {
    match get(message, "content") {
        Some(Value::String(s)) => s.contains(text),
        Some(Value::Array(parts)) => parts.iter().any(|p| {
            get_str(p, "text")
                .map(|t| t.contains(text))
                .unwrap_or(false)
        }),
        _ => false,
    }
}

/// Body for empty-retry number `attempt` (callers pass attempt+1).
/// Attempt 1 appends the reinforcement once and drops reasoning
/// controls; attempt 2+ also drops output caps and pins temperature
/// 0.7 when unset. Non-JSON/non-object bodies pass through.
pub fn empty_retry_body(body: Option<&[u8]>, attempt: i64) -> Option<Vec<u8>> {
    let body = body?;
    if attempt <= 0 || body.is_empty() {
        return Some(body.to_vec());
    }
    let mut parsed: Value = match serde_json::from_slice::<Value>(body) {
        Ok(v) if v.is_object() => v,
        _ => return Some(body.to_vec()),
    };
    let obj = parsed.as_object_mut().unwrap();
    obj.remove("reasoning");
    obj.remove("reasoning_effort");
    if attempt >= 2 {
        obj.remove("max_tokens");
        obj.remove("max_completion_tokens");
        obj.entry("temperature".to_string()).or_insert(json!(0.7));
    }
    if let Some(messages) = obj.get_mut("messages").and_then(|m| m.as_array_mut()) {
        let already = messages
            .last()
            .map(|m| message_contains_text(m, EMPTY_RETRY_REINFORCEMENT))
            .unwrap_or(false);
        if !already {
            messages.push(json!({"role": "user",
                                 "content": EMPTY_RETRY_REINFORCEMENT}));
        }
    }
    Some(parsed.to_string().into_bytes())
}

/// One-line finish_reason/provider/usage summary of an empty stream.
/// Metadata only, never content.
pub fn empty_stream_terminal_summary(buffered: &[Vec<u8>]) -> String {
    let joined: Vec<u8> = buffered.concat();
    let mut finish_reason: Option<Value> = None;
    let mut provider: Option<Value> = None;
    let mut usage: Option<Value> = None;
    for frame in joined.split(|b| *b == b'\n') {
        let line = frame.trim_ascii();
        let Some(payload) = line.strip_prefix(b"data:") else {
            continue;
        };
        let payload = payload.trim_ascii();
        if payload.is_empty() || payload == b"[DONE]" {
            continue;
        }
        let Ok(obj) = serde_json::from_slice::<Value>(payload) else {
            continue;
        };
        if !obj.is_object() {
            continue;
        }
        if truthy_opt(get(&obj, "provider")) {
            provider = get(&obj, "provider").cloned();
        }
        if get(&obj, "usage").map(|u| u.is_object()).unwrap_or(false) {
            usage = get(&obj, "usage").cloned();
        }
        if let Some(choices) = get(&obj, "choices").and_then(|c| c.as_array()) {
            for choice in choices {
                if truthy_opt(get(choice, "finish_reason")) {
                    finish_reason = get(choice, "finish_reason").cloned();
                }
            }
        }
    }
    let fmt = |v: &Option<Value>| match v {
        None => "None".to_string(),
        Some(Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
    };
    format!(
        "finish_reason={} provider={} usage={}",
        fmt(&finish_reason),
        fmt(&provider),
        fmt(&usage)
    )
}

/// Classify one probe pass: (saw_content, saw_done, prompt_fault).
/// Complete frames first; the trailing piece classified whole too.
pub fn classify_probe_frames(frames: &[Vec<u8>]) -> (bool, bool, Option<SseError>) {
    let mut saw_content = false;
    let mut saw_done = false;
    let mut prompt_fault: Option<SseError> = None;
    let complete = if frames.is_empty() {
        &[][..]
    } else {
        &frames[..frames.len() - 1]
    };
    for frame in complete {
        if let Some(err) = classify_sse_frame(frame) {
            if err.is_prompt_fault() {
                prompt_fault = Some(err);
                continue;
            }
        }
        if is_openai_done_frame(frame) {
            saw_done = true;
        } else if is_content_sse_frame(frame) {
            saw_content = true;
        }
    }
    if let Some(tail) = frames.last() {
        if !tail.trim_ascii().is_empty() {
            if let Some(err) = classify_sse_frame(tail) {
                if err.is_prompt_fault() {
                    prompt_fault = Some(err);
                }
            }
            if is_content_sse_frame(tail) {
                saw_content = true;
            }
        }
    }
    (saw_content, saw_done, prompt_fault)
}

#[derive(Debug, Clone, PartialEq)]
pub enum ProbeDecision {
    /// Keep reading (no content yet, within cap).
    Continue,
    /// Content seen (or cap overflow): replay buffered + go live.
    Content,
    /// Deterministic prompt fault: fail fast 400, key healthy.
    PromptFault(SseError),
    /// EOF/timeout with nothing usable: empty turn, retry upstream.
    Empty,
}

/// Incremental empty-stream probe state (OpenAI passthrough only).
/// Caller owns the deadline and the buffered chunks for replay.
#[derive(Debug, Default)]
pub struct EmptyStreamProbe {
    pub buffered_bytes: usize,
    unclassified: Vec<u8>,
    pub saw_content: bool,
    pub saw_done: bool,
    pub prompt_fault: Option<SseError>,
}

impl EmptyStreamProbe {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn feed(&mut self, chunk: &[u8]) -> ProbeDecision {
        if chunk.is_empty() {
            return ProbeDecision::Continue;
        }
        self.buffered_bytes += chunk.len();
        if self.buffered_bytes > PROBE_CAP_BYTES {
            self.saw_content = true;
            return ProbeDecision::Content;
        }
        self.unclassified.extend_from_slice(chunk);
        // Python splits the probe buffer on \n\n only.
        let mut parts: Vec<Vec<u8>> = Vec::new();
        let mut rest: &[u8] = &self.unclassified;
        while let Some(pos) = find_subslice(rest, b"\n\n") {
            parts.push(rest[..pos].to_vec());
            rest = &rest[pos + 2..];
        }
        let tail = rest.to_vec();
        if !parts.is_empty() {
            let mut frames = parts;
            frames.push(Vec::new());
            let (content, done, fault) = classify_probe_frames(&frames);
            self.saw_content = self.saw_content || content;
            self.saw_done = self.saw_done || done;
            if fault.is_some() {
                self.prompt_fault = fault;
            }
        }
        self.unclassified = tail;
        if let Some(fault) = &self.prompt_fault {
            return ProbeDecision::PromptFault(fault.clone());
        }
        if self.saw_content {
            return ProbeDecision::Content;
        }
        ProbeDecision::Continue
    }

    /// EOF or deadline: content replays, prompt fault fails fast,
    /// anything else is an empty turn. Note Python does not classify
    /// the final unclassified tail here (content must arrive in a
    /// complete frame or before [DONE] draining ends).
    pub fn finish(&self) -> ProbeDecision {
        if let Some(fault) = &self.prompt_fault {
            return ProbeDecision::PromptFault(fault.clone());
        }
        if self.saw_content {
            ProbeDecision::Content
        } else {
            ProbeDecision::Empty
        }
    }
}

// ---------------------------------------------------------------------------
// OpenAI SSE chunk -> Anthropic SSE events (translation_pkg/responses.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default)]
struct ToolBlockState {
    anthropic_idx: Option<usize>,
    started: bool,
    pending_args: String,
    pending_id: String,
    name: String,
}

/// Stateful translator for one OpenAI chat stream. Text block is
/// always index 0 (the route emits its start/stop scaffolding);
/// thinking/tool blocks allocate from index 1.
#[derive(Debug, Clone)]
pub struct OpenAiToAnthropicSse {
    thinking_started: bool,
    thinking_index: usize,
    tool_blocks: BTreeMap<i64, ToolBlockState>,
    next_index: usize,
    visible_text_emitted: bool,
    tool_block_started: bool,
    inline_think_mode: String, // undecided | in_think | visible
    inline_think_buffer: String,
    inline_think_text: String,
    inline_think_strip_leading_ws: bool,
}

impl Default for OpenAiToAnthropicSse {
    fn default() -> Self {
        OpenAiToAnthropicSse {
            thinking_started: false,
            thinking_index: 1,
            tool_blocks: BTreeMap::new(),
            next_index: 1,
            visible_text_emitted: false,
            tool_block_started: false,
            inline_think_mode: "undecided".to_string(),
            inline_think_buffer: String::new(),
            inline_think_text: String::new(),
            inline_think_strip_leading_ws: false,
        }
    }
}

impl OpenAiToAnthropicSse {
    pub fn new() -> Self {
        Self::default()
    }

    fn alloc(&mut self) -> usize {
        let idx = self.next_index;
        self.next_index += 1;
        idx
    }

    fn emit_text(&mut self, out: &mut Vec<(String, Value)>, text: &str) {
        if !text.is_empty() {
            self.visible_text_emitted = true;
            out.push((
                "content_block_delta".to_string(),
                json!({"type": "content_block_delta", "index": 0,
                       "delta": {"type": "text_delta", "text": text}}),
            ));
        }
    }

    fn emit_thinking(&mut self, out: &mut Vec<(String, Value)>, text: &str, inline: bool) {
        if text.is_empty() {
            return;
        }
        if inline {
            self.inline_think_text.push_str(text);
        }
        if !self.thinking_started {
            self.thinking_index = self.alloc();
            out.push((
                "content_block_start".to_string(),
                json!({"type": "content_block_start",
                       "index": self.thinking_index,
                       "content_block": {"type": "thinking", "thinking": ""}}),
            ));
            self.thinking_started = true;
        }
        out.push((
            "content_block_delta".to_string(),
            json!({"type": "content_block_delta",
                   "index": self.thinking_index,
                   "delta": {"type": "thinking_delta", "thinking": text}}),
        ));
    }

    fn feed_content(&mut self, out: &mut Vec<(String, Value)>, content: &str) {
        let mut buf = format!("{}{}", self.inline_think_buffer, content);
        if self.inline_think_mode == "visible" {
            self.inline_think_buffer.clear();
            if self.inline_think_strip_leading_ws {
                self.inline_think_strip_leading_ws = false;
                buf = buf.trim_start_matches(['\r', '\n']).to_string();
                if buf.is_empty() {
                    self.inline_think_strip_leading_ws = true;
                    return;
                }
            }
            self.emit_text(out, &buf);
            return;
        }
        if self.inline_think_mode == "undecided" {
            let stripped = buf.trim_start().to_string();
            if stripped.starts_with("<think>") {
                self.inline_think_mode = "in_think".to_string();
                buf = stripped["<think>".len()..].to_string();
            } else if "<think>".starts_with(&stripped) {
                self.inline_think_buffer = buf;
                return;
            } else {
                self.inline_think_mode = "visible".to_string();
                self.inline_think_buffer.clear();
                self.emit_text(out, &buf);
                return;
            }
        }
        // in_think
        if let Some(end) = buf.find("</think>") {
            let thinking = buf[..end].to_string();
            self.emit_thinking(out, &thinking, true);
            self.inline_think_mode = "visible".to_string();
            self.inline_think_buffer.clear();
            let visible = buf[end + "</think>".len()..]
                .trim_start_matches(['\r', '\n'])
                .to_string();
            if visible.is_empty() {
                self.inline_think_strip_leading_ws = true;
            } else {
                self.emit_text(out, &visible);
            }
            return;
        }
        let mut hold = 0usize;
        for n in (1..=buf.len().min("</think>".len() - 1)).rev() {
            if buf.is_char_boundary(buf.len() - n) && "</think>".starts_with(&buf[buf.len() - n..])
            {
                hold = n;
                break;
            }
        }
        let emit = buf[..buf.len() - hold].to_string();
        self.emit_thinking(out, &emit, true);
        self.inline_think_buffer = if hold > 0 {
            buf[buf.len() - hold..].to_string()
        } else {
            String::new()
        };
    }

    /// Convert one OpenAI SSE payload into Anthropic SSE events.
    pub fn feed_chunk(&mut self, chunk: &Value) -> Vec<(String, Value)> {
        let mut out: Vec<(String, Value)> = Vec::new();
        let choices = get(chunk, "choices")
            .and_then(|c| c.as_array())
            .cloned()
            .unwrap_or_default();
        if choices.is_empty() {
            return out;
        }
        let choice = &choices[0];
        let delta = get(choice, "delta").cloned().unwrap_or_else(|| json!({}));
        let finish_reason = get_str(choice, "finish_reason").map(|s| s.to_string());

        if let Some(content) = get_str(&delta, "content").filter(|s| !s.is_empty()) {
            let content = content.to_string();
            self.feed_content(&mut out, &content);
        }
        let reasoning = get_str(&delta, "reasoning_content")
            .filter(|s| !s.is_empty())
            .or_else(|| get_str(&delta, "reasoning").filter(|s| !s.is_empty()))
            .map(|s| s.to_string());
        if let Some(reasoning) = reasoning {
            self.emit_thinking(&mut out, &reasoning, false);
        }

        if let Some(tcs) = get(&delta, "tool_calls")
            .and_then(|v| v.as_array())
            .cloned()
        {
            for tc in &tcs {
                if !tc.is_object() {
                    continue;
                }
                let idx = get(tc, "index")
                    .and_then(|v| v.as_f64())
                    .map(|n| n as i64)
                    .unwrap_or(0);
                let fnv = get(tc, "function").cloned().unwrap_or_else(|| json!({}));
                let name = get_str(&fnv, "name")
                    .filter(|s| !s.is_empty())
                    .map(|s| s.to_string());
                let arguments = match get(&fnv, "arguments") {
                    Some(Value::String(s)) if !s.is_empty() => Some(s.clone()),
                    Some(v) if truthy(v) => Some(stringify_args(v)),
                    _ => None,
                };
                let block = self.tool_blocks.entry(idx).or_default();
                if let Some(id) = get_str(tc, "id").filter(|s| !s.is_empty()) {
                    block.pending_id = id.to_string();
                }
                if let Some(name) = &name {
                    if !block.started {
                        block.started = true;
                        block.name = name.clone();
                        self.tool_block_started = true;
                        let anthropic_idx = self.next_index;
                        self.next_index += 1;
                        block.anthropic_idx = Some(anthropic_idx);
                        out.push((
                            "content_block_start".to_string(),
                            json!({"type": "content_block_start",
                                   "index": anthropic_idx,
                                   "content_block": {
                                       "type": "tool_use",
                                       "id": block.pending_id,
                                       "name": name,
                                       "input": {}}}),
                        ));
                        if !block.pending_args.is_empty() {
                            let pending = std::mem::take(&mut block.pending_args);
                            out.push((
                                "content_block_delta".to_string(),
                                json!({"type": "content_block_delta",
                                       "index": anthropic_idx,
                                       "delta": {"type": "input_json_delta",
                                                 "partial_json": pending}}),
                            ));
                        }
                    }
                }
                if let Some(arguments) = arguments {
                    let block = self.tool_blocks.get_mut(&idx).unwrap();
                    if block.started {
                        out.push((
                            "content_block_delta".to_string(),
                            json!({"type": "content_block_delta",
                                   "index": block.anthropic_idx,
                                   "delta": {"type": "input_json_delta",
                                             "partial_json": arguments}}),
                        ));
                    } else {
                        block.pending_args.push_str(&arguments);
                    }
                }
            }
        }

        if let Some(finish_reason) = finish_reason.filter(|s| !s.is_empty()) {
            let held = std::mem::take(&mut self.inline_think_buffer);
            if !held.is_empty() {
                if self.inline_think_mode == "in_think" {
                    self.emit_thinking(&mut out, &held, true);
                } else {
                    self.emit_text(&mut out, &held);
                }
            }
            if self.inline_think_mode == "in_think"
                && !self.visible_text_emitted
                && !self.tool_block_started
                && !self.inline_think_text.is_empty()
            {
                let (_, fin) = split_unclosed_think_final(&self.inline_think_text.clone());
                if !fin.is_empty() {
                    self.emit_text(&mut out, &fin);
                }
            }
            if self.thinking_started {
                out.push((
                    "content_block_stop".to_string(),
                    json!({"type": "content_block_stop",
                           "index": self.thinking_index}),
                ));
                self.thinking_started = false;
            }
            for block in self.tool_blocks.values() {
                if block.started {
                    out.push((
                        "content_block_stop".to_string(),
                        json!({"type": "content_block_stop",
                               "index": block.anthropic_idx}),
                    ));
                }
            }
            self.tool_blocks.clear();
            let mut msg_delta = Map::new();
            msg_delta.insert("type".to_string(), json!("message_delta"));
            msg_delta.insert(
                "delta".to_string(),
                json!({"stop_reason": anthropic_stop_reason(Some(&finish_reason))}),
            );
            if let Some(usage) = get(chunk, "usage").filter(|u| truthy(u)) {
                msg_delta.insert(
                    "usage".to_string(),
                    json!({
                        "input_tokens": get(usage, "prompt_tokens")
                            .and_then(|v| v.as_f64()).map(|n| n as i64).unwrap_or(0),
                        "output_tokens": get(usage, "completion_tokens")
                            .and_then(|v| v.as_f64()).map(|n| n as i64).unwrap_or(0),
                    }),
                );
            }
            out.push(("message_delta".to_string(), Value::Object(msg_delta)));
        }
        out
    }
}

/// Route-level wrapper: message_start + text-block scaffolding,
/// message_delta buffered until after the final content_block_stop,
/// empty/truncated streams end in an explicit error event.
/// (routes._stream_openai_to_anthropic, minus IO/timers.)
#[derive(Debug)]
pub struct OpenAiToAnthropicStream {
    rid: String,
    model: String,
    translator: OpenAiToAnthropicSse,
    buf: Vec<u8>,
    emitted_any: bool,
    terminal_seen: bool,
    pending_delta: Option<Value>,
    pub finished: bool,
    /// Parsed upstream chunks; routes.py resets its stall guard on
    /// every parsed chunk, content or not.
    pub parsed_chunks: u64,
}

impl OpenAiToAnthropicStream {
    pub fn new(rid: &str, model: &str) -> Self {
        OpenAiToAnthropicStream {
            rid: rid.to_string(),
            model: model.to_string(),
            translator: OpenAiToAnthropicSse::new(),
            buf: Vec::new(),
            emitted_any: false,
            terminal_seen: false,
            pending_delta: None,
            finished: false,
            parsed_chunks: 0,
        }
    }

    pub fn start_frames(&self) -> Vec<Vec<u8>> {
        vec![
            sse_event(
                "message_start",
                &json!({"type": "message_start", "message": {
                    "id": self.rid, "type": "message", "role": "assistant",
                    "model": self.model, "content": [],
                    "stop_reason": Value::Null, "stop_sequence": Value::Null,
                    "usage": {"input_tokens": 0, "output_tokens": 0}}}),
            ),
            sse_event(
                "content_block_start",
                &json!({"type": "content_block_start", "index": 0,
                        "content_block": {"type": "text", "text": ""}}),
            ),
        ]
    }

    fn error_frame(message: &str) -> Vec<u8> {
        sse_event(
            "error",
            &json!({"type": "error",
                    "error": {"type": "api_error", "message": message}}),
        )
    }

    fn feed_value(&mut self, chunk: &Value, out: &mut Vec<Vec<u8>>) -> bool {
        self.parsed_chunks += 1;
        // Returns false when the stream must stop (error emitted).
        if get_str(chunk, "type") == Some("error")
            || get(chunk, "error").map(|e| e.is_object()).unwrap_or(false)
        {
            let err = get(chunk, "error").filter(|e| e.is_object());
            let (etype, message) = match err {
                Some(e) => (
                    get_str(e, "type").unwrap_or("api_error").to_string(),
                    get(e, "message")
                        .map(|m| py_str(m))
                        .unwrap_or_else(|| "Upstream stream failed; retry the turn".to_string()),
                ),
                None => (
                    "api_error".to_string(),
                    "Upstream stream failed; retry the turn".to_string(),
                ),
            };
            out.push(sse_event(
                "error",
                &json!({"type": "error",
                        "error": {"type": etype, "message": message}}),
            ));
            self.finished = true;
            return false;
        }
        for (name, data) in self.translator.feed_chunk(chunk) {
            if name == "message_delta" {
                self.terminal_seen = true;
                self.pending_delta = Some(data);
                continue;
            }
            if name == "content_block_delta" {
                self.emitted_any = true;
            } else if name == "content_block_start" {
                let bt = get(&data, "content_block")
                    .and_then(|b| get_str(b, "type"))
                    .unwrap_or("");
                if matches!(bt, "thinking" | "tool_use" | "redacted_thinking") {
                    self.emitted_any = true;
                }
            }
            out.push(sse_event(&name, &data));
        }
        true
    }

    fn feed_frame(&mut self, frame: &[u8], out: &mut Vec<Vec<u8>>) -> bool {
        if frame.trim_ascii().is_empty() {
            return true;
        }
        let mut data_line: Option<Vec<u8>> = None;
        for line in frame.split(|b| *b == b'\n') {
            if let Some(rest) = line.strip_prefix(b"data:") {
                data_line = Some(rest.trim_ascii().to_vec());
                break;
            }
        }
        let Some(data_line) = data_line else {
            return true;
        };
        if data_line == b"[DONE]" {
            return true;
        }
        let chunk: Value = match serde_json::from_slice::<Value>(&data_line) {
            Ok(v) if v.is_object() => v,
            _ => {
                out.push(Self::error_frame("Upstream stream failed; retry the turn"));
                self.finished = true;
                return false;
            }
        };
        self.feed_value(&chunk, out)
    }

    pub fn feed_bytes(&mut self, chunk: &[u8]) -> Vec<Vec<u8>> {
        let mut out = Vec::new();
        if self.finished {
            return out;
        }
        self.buf.extend_from_slice(chunk);
        let (frames, rest) = split_sse_frames(&self.buf);
        self.buf = rest;
        for frame in &frames {
            if !self.feed_frame(frame, &mut out) {
                break;
            }
        }
        out
    }

    /// Stall-guard expiry: first-content vs idle message, then stop.
    pub fn on_timeout(&mut self, first_content_seen: bool) -> Vec<Vec<u8>> {
        self.finished = true;
        vec![Self::error_frame(if first_content_seen {
            "Upstream stream stalled; retry the turn"
        } else {
            "Upstream produced no output; retry the turn"
        })]
    }

    /// EOF: flush trailing frame, then stop/delta/stop ordering, or an
    /// explicit error for empty/truncated output.
    pub fn finish(&mut self) -> Vec<Vec<u8>> {
        let mut out = Vec::new();
        if self.finished {
            return out;
        }
        self.finished = true;
        let tail = std::mem::take(&mut self.buf);
        if !tail.trim_ascii().is_empty() && !is_openai_done_frame(&tail) {
            let tail_trimmed = tail.trim_ascii().to_vec();
            if !self.feed_frame(&tail_trimmed, &mut out) {
                return out;
            }
        }
        if !self.emitted_any || !self.terminal_seen {
            out.push(sse_event(
                "content_block_stop",
                &json!({"type": "content_block_stop", "index": 0}),
            ));
            out.push(Self::error_frame(if !self.emitted_any {
                "Upstream produced no output; retry the turn"
            } else {
                "Upstream stream ended before completion; retry the turn"
            }));
            return out;
        }
        out.push(sse_event(
            "content_block_stop",
            &json!({"type": "content_block_stop", "index": 0}),
        ));
        if let Some(delta) = self.pending_delta.take() {
            out.push(sse_event("message_delta", &delta));
        }
        out.push(sse_event("message_stop", &json!({"type": "message_stop"})));
        out
    }
}

// ---------------------------------------------------------------------------
// Anthropic SSE events -> OpenAI chat chunks (reverse lane; no direct
// Python counterpart, symmetric to OpenAiToAnthropicSse)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default)]
pub struct AnthropicToOpenAiSse {
    id: String,
    model: String,
    tool_index_by_block: BTreeMap<usize, usize>,
    next_tool_index: usize,
    pub done: bool,
}

impl AnthropicToOpenAiSse {
    pub fn new(id: &str, model: &str) -> Self {
        AnthropicToOpenAiSse {
            id: id.to_string(),
            model: model.to_string(),
            ..Default::default()
        }
    }

    fn chunk(&self, delta: Value, finish_reason: Option<&str>, usage: Option<Value>) -> Value {
        let mut out = Map::new();
        out.insert("id".to_string(), json!(self.id));
        out.insert("object".to_string(), json!("chat.completion.chunk"));
        out.insert("model".to_string(), json!(self.model));
        out.insert(
            "choices".to_string(),
            json!([{"index": 0, "delta": delta,
                    "finish_reason": finish_reason}]),
        );
        if let Some(usage) = usage {
            out.insert("usage".to_string(), usage);
        }
        Value::Object(out)
    }

    /// One Anthropic SSE event payload to zero+ OpenAI chunks.
    /// Sets `done` on message_stop (caller emits [DONE]).
    pub fn feed_event(&mut self, event: &Value) -> Vec<Value> {
        let mut out = Vec::new();
        match get_str(event, "type").unwrap_or("") {
            "message_start" => {
                if let Some(msg) = get(event, "message") {
                    if let Some(id) = get_str(msg, "id").filter(|s| !s.is_empty()) {
                        self.id = id.to_string();
                    }
                    if let Some(model) = get_str(msg, "model").filter(|s| !s.is_empty()) {
                        self.model = model.to_string();
                    }
                }
                out.push(self.chunk(json!({"role": "assistant", "content": ""}), None, None));
            }
            "content_block_start" => {
                let index = get(event, "index")
                    .and_then(|v| v.as_f64())
                    .map(|n| n as usize)
                    .unwrap_or(0);
                let block = get(event, "content_block")
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                if get_str(&block, "type") == Some("tool_use") {
                    let tool_index = self.next_tool_index;
                    self.next_tool_index += 1;
                    self.tool_index_by_block.insert(index, tool_index);
                    out.push(self.chunk(
                        json!({"tool_calls": [{
                            "index": tool_index,
                            "id": get_str(&block, "id").unwrap_or(""),
                            "type": "function",
                            "function": {
                                "name": get_str(&block, "name").unwrap_or(""),
                                "arguments": ""}}]}),
                        None,
                        None,
                    ));
                }
            }
            "content_block_delta" => {
                let index = get(event, "index")
                    .and_then(|v| v.as_f64())
                    .map(|n| n as usize)
                    .unwrap_or(0);
                let delta = get(event, "delta").cloned().unwrap_or_else(|| json!({}));
                match get_str(&delta, "type").unwrap_or("") {
                    "text_delta" => {
                        if let Some(text) = get_str(&delta, "text").filter(|s| !s.is_empty()) {
                            out.push(self.chunk(json!({"content": text}), None, None));
                        }
                    }
                    "thinking_delta" => {
                        if let Some(t) = get_str(&delta, "thinking").filter(|s| !s.is_empty()) {
                            out.push(self.chunk(json!({"reasoning_content": t}), None, None));
                        }
                    }
                    "input_json_delta" => {
                        if let Some(partial) =
                            get_str(&delta, "partial_json").filter(|s| !s.is_empty())
                        {
                            let tool_index =
                                self.tool_index_by_block.get(&index).cloned().unwrap_or(0);
                            out.push(self.chunk(
                                json!({"tool_calls": [{
                                    "index": tool_index,
                                    "function": {"arguments": partial}}]}),
                                None,
                                None,
                            ));
                        }
                    }
                    _ => {}
                }
            }
            "message_delta" => {
                let delta = get(event, "delta").cloned().unwrap_or_else(|| json!({}));
                let finish = crate::translation::map_finish_reason_anthropic_to_openai(get_str(
                    &delta,
                    "stop_reason",
                ));
                let usage = get(event, "usage").map(|u| {
                    let input = get(u, "input_tokens")
                        .and_then(|v| v.as_f64())
                        .map(|n| n as i64)
                        .unwrap_or(0);
                    let output = get(u, "output_tokens")
                        .and_then(|v| v.as_f64())
                        .map(|n| n as i64)
                        .unwrap_or(0);
                    json!({"prompt_tokens": input,
                           "completion_tokens": output,
                           "total_tokens": input + output})
                });
                out.push(self.chunk(json!({}), finish.as_deref(), usage));
            }
            "message_stop" => {
                self.done = true;
            }
            "error" => {
                let err = get(event, "error").cloned().unwrap_or_else(|| json!({}));
                out.push(json!({"error": {
                    "message": get_str(&err, "message")
                        .unwrap_or("Upstream stream failed; retry the turn"),
                    "type": get_str(&err, "type").unwrap_or("api_error"),
                }}));
                self.done = true;
            }
            _ => {}
        }
        out
    }
}

// ---------------------------------------------------------------------------
// Passthrough stream state machine (streaming.event_generator)
// ---------------------------------------------------------------------------

/// Side effects the coordinator must perform (key-pool accounting).
#[derive(Debug, Clone, PartialEq)]
pub enum StreamAction {
    MarkError {
        status: u16,
        kind: String,
        prompt_fault: bool,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TimeoutDecision {
    Keepalive,
    FirstContentTimeout,
    IdleTimeout,
}

/// Stall-guard decision at a keepalive tick. Times are seconds since
/// stream start / last content; timeouts of 0 disable.
pub fn timeout_decision(
    first_content_seen: bool,
    elapsed_since_start: f64,
    elapsed_since_last_content: f64,
    first_byte_timeout: f64,
    idle_timeout: f64,
) -> TimeoutDecision {
    if !first_content_seen && first_byte_timeout > 0.0 && elapsed_since_start > first_byte_timeout {
        return TimeoutDecision::FirstContentTimeout;
    }
    if first_content_seen && idle_timeout > 0.0 && elapsed_since_last_content > idle_timeout {
        return TimeoutDecision::IdleTimeout;
    }
    TimeoutDecision::Keepalive
}

/// Normalized mid-stream error frame (streaming.event_generator).
pub fn stream_error_frame(is_messages: bool, err: &SseError) -> Vec<u8> {
    let prompt_fault = err.is_prompt_fault();
    let message = if err.kind == "content_filtered" {
        "Upstream filtered this prompt under its content policy"
    } else {
        "Upstream provider stream failed; retry the turn"
    };
    if is_messages {
        let inner = json!({
            "type": if prompt_fault { "invalid_request_error" } else { "api_error" },
            "message": message,
        });
        format!(
            "event: error\ndata: {{\"type\":\"error\",\"error\":{}}}\n\n",
            inner
        )
        .into_bytes()
    } else {
        let inner = json!({
            "message": message,
            "type": if prompt_fault { "invalid_request_error" } else { "upstream_error" },
            "code": if prompt_fault { 400 } else { 502 },
        });
        format!("data: {{\"error\":{}}}\n\n", inner).into_bytes()
    }
}

/// Terminal tail frames (streaming._stream_terminal_tail, minus
/// cleanup): synthesized message_stop on clean early close with
/// content; explicit error otherwise. Client-cancelled yields nothing.
pub fn stream_terminal_tail(
    is_messages: bool,
    saw_content: bool,
    saw_message_stop: bool,
    stream_error: bool,
    stream_error_reason: &str,
    error_emitted: bool,
) -> Vec<Vec<u8>> {
    let mut out = Vec::new();
    if is_messages && saw_content && !saw_message_stop && !stream_error {
        out.push(
            b"event: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":0}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
                .to_vec(),
        );
    } else if is_messages && !saw_message_stop && stream_error {
        if !error_emitted && stream_error_reason != "client_cancelled" {
            out.push(
                b"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"Upstream stream failed; retry the turn\"}}\n\n"
                    .to_vec(),
            );
        }
    }
    if !is_messages && stream_error && !error_emitted && stream_error_reason != "client_cancelled" {
        out.push(
            b"data: {\"error\":{\"type\":\"upstream_error\",\"message\":\"Upstream stream failed; retry the turn\"}}\n\n"
                .to_vec(),
        );
    }
    out
}

/// Passthrough SSE forwarding state: [DONE] handling, mid-stream
/// error classification, content tracking, EOF classification
/// (empty_stream / premature_eof) and terminal tail. Timers, pool
/// accounting and upstream IO belong to the coordinator.
#[derive(Debug)]
pub struct PassthroughStream {
    pub is_messages: bool,
    buf: Vec<u8>,
    pub saw_message_stop: bool,
    pub saw_content: bool,
    pub done_seen: bool,
    pub stream_error: bool,
    pub stream_error_reason: String,
    pub error_emitted: bool,
    pub yielded_any: bool,
    pub finished: bool,
    /// Content frames seen; the coordinator watches this counter to
    /// run Python's first-content/idle stall guards.
    pub content_events: u64,
    actions: Vec<StreamAction>,
}

impl PassthroughStream {
    pub fn new(is_messages: bool) -> Self {
        PassthroughStream {
            is_messages,
            buf: Vec::new(),
            saw_message_stop: false,
            saw_content: false,
            done_seen: false,
            stream_error: false,
            stream_error_reason: String::new(),
            error_emitted: false,
            yielded_any: false,
            finished: false,
            content_events: 0,
            actions: Vec::new(),
        }
    }

    pub fn take_actions(&mut self) -> Vec<StreamAction> {
        std::mem::take(&mut self.actions)
    }

    /// Keepalive tick with no upstream bytes. Returns frames to yield;
    /// on timeout the stream is in error and `finish` emits the tail.
    pub fn on_keepalive_tick(
        &mut self,
        elapsed_since_start: f64,
        elapsed_since_last_content: f64,
        first_byte_timeout: f64,
        idle_timeout: f64,
    ) -> Vec<Vec<u8>> {
        if self.finished || self.stream_error {
            return Vec::new();
        }
        match timeout_decision(
            self.saw_content,
            elapsed_since_start,
            elapsed_since_last_content,
            first_byte_timeout,
            idle_timeout,
        ) {
            TimeoutDecision::Keepalive => {
                self.yielded_any = true;
                vec![KEEPALIVE_FRAME.to_vec()]
            }
            TimeoutDecision::FirstContentTimeout => {
                self.fail("first_byte_timeout", 504);
                Vec::new()
            }
            TimeoutDecision::IdleTimeout => {
                self.fail("idle_timeout", 504);
                Vec::new()
            }
        }
    }

    fn fail(&mut self, reason: &str, mark_status: u16) {
        self.stream_error = true;
        self.stream_error_reason = reason.to_string();
        self.actions.push(StreamAction::MarkError {
            status: mark_status,
            kind: reason.to_string(),
            prompt_fault: false,
        });
    }

    /// Upstream read error / generic mid-stream failure.
    pub fn on_upstream_error(&mut self, reason: &str, mark_status: u16) {
        self.fail(reason, mark_status);
    }

    pub fn on_client_cancelled(&mut self) {
        self.stream_error = true;
        self.stream_error_reason = "client_cancelled".to_string();
    }

    pub fn feed_bytes(&mut self, chunk: &[u8]) -> Vec<Vec<u8>> {
        let mut out: Vec<Vec<u8>> = Vec::new();
        if self.finished || chunk.is_empty() {
            return out;
        }
        self.buf.extend_from_slice(chunk);
        let (frames, rest) = split_sse_frames(&self.buf);
        self.buf = rest;
        for frame in &frames {
            if is_openai_done_frame(frame) {
                self.done_seen = true;
                if !self.is_messages {
                    out.push(DONE_FRAME.to_vec());
                    self.yielded_any = true;
                }
                continue;
            }
            if let Some(err) = classify_sse_frame(frame) {
                self.stream_error = true;
                self.stream_error_reason = format!("provider_error/{}", err.kind);
                if !err.is_prompt_fault() {
                    self.actions.push(StreamAction::MarkError {
                        status: err.status(),
                        kind: err.kind.clone(),
                        prompt_fault: false,
                    });
                }
                out.push(stream_error_frame(self.is_messages, &err));
                self.error_emitted = true;
                self.yielded_any = true;
                self.finished = true;
                return out;
            }
            if self.is_messages && find_subslice(frame, b"message_stop").is_some() {
                self.saw_message_stop = true;
            }
            if is_content_sse_frame(frame) {
                self.saw_content = true;
                self.content_events += 1;
            }
            let mut yielded = frame.clone();
            yielded.extend_from_slice(b"\n\n");
            out.push(yielded);
            self.yielded_any = true;
        }
        out
    }

    /// Clean EOF (or post-error tail): flush remainder, classify
    /// empty/premature, append terminal tail. Idempotent.
    pub fn finish(&mut self) -> Vec<Vec<u8>> {
        let mut out: Vec<Vec<u8>> = Vec::new();
        if self.finished {
            // Mid-stream error already emitted its frame; Python's
            // finally still runs the tail (a no-op then) + cleanup.
            return out;
        }
        self.finished = true;
        let buf = std::mem::take(&mut self.buf);
        if !buf.trim_ascii().is_empty() && !is_openai_done_frame(&buf) {
            if is_content_sse_frame(&buf) {
                self.saw_content = true;
                self.content_events += 1;
            }
            if self.is_messages && find_subslice(&buf, b"message_stop").is_some() {
                self.saw_message_stop = true;
            }
            let mut yielded = buf.clone();
            if !yielded.ends_with(b"\n\n") {
                yielded.extend_from_slice(b"\n\n");
            }
            out.push(yielded);
            self.yielded_any = true;
        }
        if !self.stream_error && !self.saw_content {
            self.fail("empty_stream", 502);
            out.push(if self.is_messages {
                b"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"api_error\",\"message\":\"Upstream produced no output; retry the turn\"}}\n\n".to_vec()
            } else {
                b"data: {\"error\":{\"type\":\"upstream_error\",\"message\":\"Upstream produced no output; retry the turn\"}}\n\n".to_vec()
            });
            self.error_emitted = true;
            self.yielded_any = true;
        } else if !self.stream_error && self.saw_content && !self.is_messages && !self.done_seen {
            self.fail("premature_eof", 502);
            if !self.error_emitted {
                out.push(
                    b"data: {\"error\":{\"type\":\"upstream_error\",\"message\":\"Upstream stream ended before completion; retry the turn\"}}\n\n"
                        .to_vec(),
                );
                self.error_emitted = true;
            }
        }
        out.extend(stream_terminal_tail(
            self.is_messages,
            self.saw_content,
            self.saw_message_stop,
            self.stream_error,
            &self.stream_error_reason.clone(),
            self.error_emitted,
        ));
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(data: &Value) -> Vec<u8> {
        format!("data: {}\n\n", data).into_bytes()
    }

    #[test]
    fn split_frames_lf_and_crlf() {
        let (frames, rest) = split_sse_frames(b"data: a\n\ndata: b\n\npartial");
        assert_eq!(frames.len(), 2);
        assert_eq!(rest, b"partial");
        let (frames, rest) = split_sse_frames(b"event: x\r\ndata: y\r\n\r\nnext");
        assert_eq!(frames.len(), 1);
        assert_eq!(rest, b"next");
        let (frames, rest) = split_sse_frames(b"");
        assert!(frames.is_empty() && rest.is_empty());
    }

    #[test]
    fn parse_frame_fields() {
        let f = parse_sse_frame(b"event: message_start\nid: 7\ndata: {\"a\":1}\n: comment");
        assert_eq!(f.event.as_deref(), Some("message_start"));
        assert_eq!(f.id.as_deref(), Some("7"));
        assert_eq!(f.json().unwrap()["a"], 1);
        assert_eq!(f.comments, vec!["comment"]);
        assert!(parse_sse_frame(b"data: [DONE]").is_done());
    }

    #[test]
    fn done_frame_detection() {
        assert!(is_openai_done_frame(b"data: [DONE]"));
        assert!(is_openai_done_frame(b""));
        assert!(is_openai_done_frame(b"event: data\ndata: [DONE]"));
        assert!(!is_openai_done_frame(b"data: {\"x\":1}"));
    }

    #[test]
    fn classify_sse_errors_structurally() {
        let err = classify_sse_frame(&frame(&json!({
            "error": {"type": "rate_limit_error", "message": "slow down"}
        })))
        .unwrap();
        assert_eq!(err.kind, "rate_limit");
        assert_eq!(err.status(), 429);
        assert!(!err.is_prompt_fault());

        let err = classify_sse_frame(
            b"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}",
        )
        .unwrap();
        assert_eq!(err.kind, "overloaded");
        assert_eq!(err.status(), 503);

        let err = classify_sse_frame(&frame(&json!({
            "error": {"type": "invalid_request_error",
                      "message": "filtered due to the prompt"}
        })))
        .unwrap();
        assert_eq!(err.kind, "content_filtered");
        assert!(err.is_prompt_fault());
        assert_eq!(err.status(), 400);

        let err = classify_sse_frame(&frame(&json!({
            "error": {"message": "maximum context length exceeded"}
        })))
        .unwrap();
        assert_eq!(err.kind, "context_length");

        // Content mentioning scary words is not an error.
        assert!(classify_sse_frame(&frame(&json!({
            "type": "content_block_delta",
            "delta": {"type": "text_delta",
                      "text": "concurrently at capacity, rpm worker"}
        })))
        .is_none());
        assert!(classify_sse_frame(b"event: error\ndata: not json").is_some());
        assert!(classify_sse_frame(b"data: [DONE]").is_none());
    }

    #[test]
    fn content_frame_detection() {
        assert!(is_content_sse_frame(&frame(&json!({
            "type": "content_block_delta",
            "delta": {"type": "thinking_delta", "thinking": "x"}
        }))));
        assert!(is_content_sse_frame(&frame(&json!({
            "type": "message_start", "message": {}
        }))));
        assert!(is_content_sse_frame(&frame(&json!({
            "choices": [{"delta": {"reasoning_content": "plan"}}]
        }))));
        // Bare finish is not content (empty-turn guard).
        assert!(!is_content_sse_frame(&frame(&json!({
            "choices": [{"delta": {"content": ""}, "finish_reason": "stop"}]
        }))));
        assert!(!is_content_sse_frame(b": keepalive"));
    }

    #[test]
    fn empty_response_body_detection() {
        assert!(is_empty_response_body(b""));
        assert!(is_empty_response_body(b"not json"));
        assert!(is_empty_response_body(
            br#"{"choices":[{"message":{"content":"  "}}]}"#
        ));
        assert!(!is_empty_response_body(
            br#"{"choices":[{"message":{"content":"","reasoning_content":"plan"}}]}"#
        ));
        assert!(!is_empty_response_body(
            br#"{"choices":[{"message":{"tool_calls":[{"id":"c"}]}}]}"#
        ));
        assert!(!is_empty_response_body(
            br#"{"type":"message","content":[]}"#
        ));
        assert!(!is_empty_response_body(br#"{"output":[]}"#));
    }

    #[test]
    fn classify_403_matrix() {
        assert_eq!(
            classify_403(br#"{"error":{"code":"invalid_api_key"}}"#),
            ForbiddenClass::Auth
        );
        assert_eq!(
            classify_403(br#"{"error":{"type":"authentication_error"}}"#),
            ForbiddenClass::Auth
        );
        assert_eq!(
            classify_403(br#"{"error":{"code":"error.invalid_api_key"}}"#),
            ForbiddenClass::Auth
        );
        // Permission token wins over auth wording.
        assert_eq!(
            classify_403(br#"{"error":{"code":"permission_denied","message":"invalid api key"}}"#),
            ForbiddenClass::Permission
        );
        // Negated embedding must not classify as auth.
        assert_eq!(
            classify_403(br#"{"error":{"code":"not_invalid_api_key"}}"#),
            ForbiddenClass::Permission
        );
        // Exact whole-field phrase (NVIDIA shape).
        assert_eq!(
            classify_403(br#"{"status":403,"title":"Forbidden","detail":"Authorization failed"}"#),
            ForbiddenClass::AuthExact
        );
        // Longer echo text fails closed.
        assert_eq!(
            classify_403(
                br#"{"error":{"message":"your invalid api key was revoked for this model"}}"#
            ),
            ForbiddenClass::Permission
        );
        assert_eq!(classify_403(b"not json"), ForbiddenClass::Permission);
        assert_eq!(
            classify_403(&vec![b'x'; MAX_CLASSIFY_BODY_BYTES + 1]),
            ForbiddenClass::Permission
        );
        assert!(is_agentic_harness_gate(
            403,
            b"model only available on agentic harnesses"
        ));
        assert!(!is_agentic_harness_gate(
            200,
            b"only available on agentic harnesses"
        ));
    }

    #[test]
    fn repair_and_strip_fields() {
        let err = br#"{"error":{"message":"Unsupported parameter(s): reasoning, `output_config` and verbosity"}}"#;
        assert_eq!(
            unsupported_params_from_body(err),
            vec!["reasoning", "output_config", "verbosity"]
        );
        assert_eq!(
            repair_fields_for_status(err, true, 4),
            vec!["reasoning", "output_config", "verbosity"]
        );
        assert_eq!(
            repair_fields_for_status(b"{}", true, 4),
            vec!["output_config", "reasoning", "system", "reasoning_effort"]
        );
        assert_eq!(
            repair_fields_for_status(b"{}", false, 4),
            vec!["reasoning", "reasoning_effort", "parallel_tool_calls"]
        );
        let body = br#"{"model":"m","reasoning":{},"output_config":{}}"#;
        let steps = repair_attempts(Some(body), err, true, 4);
        assert_eq!(steps.len(), 3); // steps 1..max-1, cumulative
        let step2: Value = serde_json::from_slice::<Value>(&steps[1].2).unwrap();
        assert!(step2.get("reasoning").is_none());
        assert!(step2.get("output_config").is_none());
        assert!(strip_body_fields(Some(body), &["nope"]).is_none());
        assert!(strip_body_fields(None, &["reasoning"]).is_none());
    }

    #[test]
    fn enforce_model_rules() {
        let body = br#"{"model":"client","_atlas_route":{"x":1}}"#;
        let out = enforce_default_model(Some(body), "openrouter", None, true, "def", &[]).unwrap();
        let v: Value = serde_json::from_slice::<Value>(&out).unwrap();
        assert_eq!(v["model"], "def");
        assert!(v.get("_atlas_route").is_none());

        let out = enforce_default_model(Some(body), "openrouter", Some("routed"), true, "def", &[])
            .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&out).unwrap()["model"],
            "routed"
        );

        // No force, no route field: byte-identical passthrough.
        let plain = br#"{"model":"client"}"#;
        assert_eq!(
            enforce_default_model(Some(plain), "openrouter", None, false, "def", &[]).unwrap(),
            plain
        );
        // Dahl catalogue whitelist preserved under force.
        let dahl = br#"{"model":"zai-org/GLM-5.3-Flash"}"#;
        assert_eq!(
            enforce_default_model(
                Some(dahl),
                "dahl",
                None,
                true,
                "def",
                &["zai-org/GLM-5.3-Flash".to_string()]
            )
            .unwrap(),
            dahl
        );
        assert_eq!(enforce_default_model(None, "x", None, true, "d", &[]), None);
        assert_eq!(
            enforce_default_model(Some(b"junk"), "x", None, true, "d", &[]).unwrap(),
            b"junk"
        );
    }

    #[test]
    fn empty_retry_mutation() {
        assert_eq!(empty_retry_delay(0, 1.0), 1.0);
        assert_eq!(empty_retry_delay(1, 1.0), 2.0);
        assert_eq!(empty_retry_delay(9, 1.0), 8.0);
        assert_eq!(empty_retry_delay(1, 0.0), 0.0);

        let body = br#"{"model":"m","reasoning":{"effort":"high"},"max_tokens":10,"messages":[{"role":"user","content":"hi"}]}"#;
        assert_eq!(empty_retry_body(Some(body), 0).unwrap(), body);
        let retry1: Value =
            serde_json::from_slice::<Value>(&empty_retry_body(Some(body), 1).unwrap()).unwrap();
        assert!(retry1.get("reasoning").is_none());
        assert_eq!(retry1["max_tokens"], 10);
        let msgs = retry1["messages"].as_array().unwrap();
        assert_eq!(msgs.len(), 2);
        assert_eq!(msgs[1]["content"], EMPTY_RETRY_REINFORCEMENT);
        // Second pass over the mutated body: reinforcement not duplicated.
        let retry1_bytes = retry1.to_string().into_bytes();
        let retry2: Value =
            serde_json::from_slice::<Value>(&empty_retry_body(Some(&retry1_bytes), 2).unwrap())
                .unwrap();
        assert_eq!(retry2["messages"].as_array().unwrap().len(), 2);
        assert!(retry2.get("max_tokens").is_none());
        assert_eq!(retry2["temperature"], 0.7);
        assert_eq!(empty_retry_body(Some(b"junk"), 1).unwrap(), b"junk");
    }

    #[test]
    fn probe_classification() {
        let mut probe = EmptyStreamProbe::new();
        assert_eq!(probe.feed(b": keepalive\n\n"), ProbeDecision::Continue);
        assert_eq!(
            probe.feed(&frame(&json!({"choices": [{"delta": {"content": ""},
                "finish_reason": "stop"}]}))),
            ProbeDecision::Continue
        );
        assert_eq!(probe.finish(), ProbeDecision::Empty);

        let mut probe = EmptyStreamProbe::new();
        assert_eq!(
            probe.feed(&frame(&json!({"choices": [{"delta": {"content": "hi"}}]}))),
            ProbeDecision::Content
        );

        let mut probe = EmptyStreamProbe::new();
        match probe.feed(&frame(&json!({
            "error": {"type": "invalid_request_error",
                      "message": "content policy violation"}
        }))) {
            ProbeDecision::PromptFault(err) => {
                assert_eq!(err.kind, "content_filtered")
            }
            other => panic!("expected prompt fault, got {:?}", other),
        }
    }

    #[test]
    fn openai_to_anthropic_stream_events() {
        let mut t = OpenAiToAnthropicSse::new();
        let events = t.feed_chunk(&json!({"choices": [{"delta": {
            "reasoning_content": "plan", "content": "hel"}}]}));
        assert_eq!(events[0].0, "content_block_delta"); // text first
        assert!(events
            .iter()
            .any(|(n, d)| n == "content_block_start" && d["content_block"]["type"] == "thinking"));
        let events = t.feed_chunk(&json!({"choices": [{"delta": {
            "tool_calls": [{"index": 0, "id": "call_1", "function": {
                "arguments": "{\"pa"}}]}}]}));
        assert!(events.is_empty()); // args buffered until name arrives
        let events = t.feed_chunk(&json!({"choices": [{"delta": {
            "tool_calls": [{"index": 0, "function": {
                "name": "read", "arguments": "th\":1}"}}]},
            "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2}}));
        let names: Vec<&str> = events.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(names[0], "content_block_start");
        assert!(events
            .iter()
            .any(|(_, d)| { d["delta"]["partial_json"] == "{\"pa" }));
        let delta = events.last().unwrap();
        assert_eq!(delta.0, "message_delta");
        assert_eq!(delta.1["delta"]["stop_reason"], "tool_use");
        assert_eq!(delta.1["usage"]["input_tokens"], 3);
    }

    #[test]
    fn inline_think_streaming() {
        let mut t = OpenAiToAnthropicSse::new();
        let mut all = Vec::new();
        for piece in ["<thi", "nk>reason", "ing</thi", "nk>\nanswer"] {
            all.extend(t.feed_chunk(&json!({"choices": [{"delta": {
                "content": piece}}]})));
        }
        all.extend(t.feed_chunk(&json!({"choices": [{"delta": {},
            "finish_reason": "stop"}]})));
        let thinking: String = all
            .iter()
            .filter(|(_, d)| d["delta"]["type"] == "thinking_delta")
            .map(|(_, d)| d["delta"]["thinking"].as_str().unwrap())
            .collect();
        let text: String = all
            .iter()
            .filter(|(_, d)| d["delta"]["type"] == "text_delta")
            .map(|(_, d)| d["delta"]["text"].as_str().unwrap())
            .collect();
        assert_eq!(thinking, "reasoning");
        assert_eq!(text, "answer");
    }

    #[test]
    fn anthropic_stream_wrapper_ordering() {
        let mut s = OpenAiToAnthropicStream::new("rid", "model");
        let start = s.start_frames();
        assert!(String::from_utf8_lossy(&start[0]).contains("message_start"));
        let mut out = s.feed_bytes(&frame(&json!({"choices": [{"delta": {
            "content": "hi"}, "finish_reason": "stop"}]})));
        out.extend(s.finish());
        let text: String = out
            .iter()
            .map(|f| String::from_utf8_lossy(f).into_owned())
            .collect();
        let stop_pos = text.rfind("content_block_stop").unwrap();
        let delta_pos = text.find("message_delta").unwrap();
        let msg_stop_pos = text.find("message_stop").unwrap();
        assert!(stop_pos < delta_pos && delta_pos < msg_stop_pos);

        // Empty stream: explicit error, never clean completion.
        let mut s = OpenAiToAnthropicStream::new("rid", "model");
        let _ = s.start_frames();
        let out = s.finish();
        let text: String = out
            .iter()
            .map(|f| String::from_utf8_lossy(f).into_owned())
            .collect();
        assert!(text.contains("event: error"));
        assert!(text.contains("no output"));
    }

    #[test]
    fn anthropic_to_openai_stream_events() {
        let mut t = AnthropicToOpenAiSse::new("msg_1", "m");
        let chunks = t.feed_event(&json!({"type": "message_start",
            "message": {"id": "msg_9", "model": "claude"}}));
        assert_eq!(chunks[0]["id"], "msg_9");
        assert_eq!(chunks[0]["choices"][0]["delta"]["role"], "assistant");
        let chunks = t.feed_event(&json!({"type": "content_block_start",
            "index": 1, "content_block": {"type": "tool_use",
            "id": "toolu_1", "name": "read"}}));
        assert_eq!(
            chunks[0]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"],
            "read"
        );
        let chunks = t.feed_event(&json!({"type": "content_block_delta",
            "index": 1, "delta": {"type": "input_json_delta",
            "partial_json": "{\"x\":1}"}}));
        assert_eq!(
            chunks[0]["choices"][0]["delta"]["tool_calls"][0]["index"],
            0
        );
        let chunks = t.feed_event(&json!({"type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"input_tokens": 5, "output_tokens": 2}}));
        assert_eq!(chunks[0]["choices"][0]["finish_reason"], "tool_calls");
        assert_eq!(chunks[0]["usage"]["total_tokens"], 7);
        t.feed_event(&json!({"type": "message_stop"}));
        assert!(t.done);
    }

    #[test]
    fn passthrough_openai_done_and_content() {
        let mut s = PassthroughStream::new(false);
        let out = s.feed_bytes(&frame(&json!({"choices": [{"delta": {
            "content": "hi"}}]})));
        assert_eq!(out.len(), 1);
        let out = s.feed_bytes(b"data: [DONE]\n\n");
        assert_eq!(out, vec![DONE_FRAME.to_vec()]);
        assert!(s.finish().is_empty());
        assert!(!s.stream_error);
    }

    #[test]
    fn passthrough_anthropic_hides_done_and_synthesizes_stop() {
        let mut s = PassthroughStream::new(true);
        let _ = s.feed_bytes(&frame(&json!({
            "type": "content_block_delta",
            "delta": {"type": "text_delta", "text": "hi"}
        })));
        let out = s.feed_bytes(b"data: [DONE]\n\n");
        assert!(out.is_empty());
        let tail = s.finish();
        let text: String = tail
            .iter()
            .map(|f| String::from_utf8_lossy(f).into_owned())
            .collect();
        assert!(text.contains("message_stop"));
    }

    #[test]
    fn passthrough_empty_and_premature() {
        let mut s = PassthroughStream::new(false);
        let out = s.finish();
        assert_eq!(s.stream_error_reason, "empty_stream");
        assert!(String::from_utf8_lossy(&out[0]).contains("no output"));
        assert_eq!(
            s.take_actions(),
            vec![StreamAction::MarkError {
                status: 502,
                kind: "empty_stream".to_string(),
                prompt_fault: false
            }]
        );

        let mut s = PassthroughStream::new(false);
        let _ = s.feed_bytes(&frame(&json!({"choices": [{"delta": {
            "content": "hi"}}]})));
        let out = s.finish();
        assert_eq!(s.stream_error_reason, "premature_eof");
        assert!(String::from_utf8_lossy(&out[0]).contains("ended before completion"));
    }

    #[test]
    fn passthrough_midstream_error() {
        let mut s = PassthroughStream::new(true);
        let out = s.feed_bytes(&frame(&json!({
            "error": {"type": "rate_limit_error", "message": "slow"}
        })));
        assert_eq!(out.len(), 1);
        assert!(String::from_utf8_lossy(&out[0]).starts_with("event: error"));
        assert_eq!(s.stream_error_reason, "provider_error/rate_limit");
        assert_eq!(
            s.take_actions()[0],
            StreamAction::MarkError {
                status: 429,
                kind: "rate_limit".to_string(),
                prompt_fault: false,
            }
        );
        assert!(s.finish().is_empty());
    }

    #[test]
    fn timeout_decisions() {
        assert_eq!(
            timeout_decision(false, 10.0, 10.0, 30.0, 60.0),
            TimeoutDecision::Keepalive
        );
        assert_eq!(
            timeout_decision(false, 31.0, 31.0, 30.0, 60.0),
            TimeoutDecision::FirstContentTimeout
        );
        assert_eq!(
            timeout_decision(true, 100.0, 61.0, 30.0, 60.0),
            TimeoutDecision::IdleTimeout
        );
        assert_eq!(
            timeout_decision(true, 100.0, 61.0, 0.0, 0.0),
            TimeoutDecision::Keepalive
        );
    }

    #[test]
    fn misc_proxy_helpers() {
        assert!(is_capacity_429(429, Some(b"model_concurrency full")));
        assert!(!is_capacity_429(500, Some(b"model_concurrency")));
        assert_eq!(
            dahl_available_models(Some(
                b"Other models available now: zai-org/GLM-5.3-Flash, MiniMaxAI/MiniMax-M2.7"
            )),
            vec!["zai-org/GLM-5.3-Flash", "MiniMaxAI/MiniMax-M2.7"]
        );
        assert_eq!(
            retry_after_seconds(&[("Retry-After".to_string(), "5".to_string())], 0.0),
            Some(5.0)
        );
        // 1994-11-06 08:49:37 GMT = 784111777
        assert_eq!(
            parse_imf_fixdate("Sun, 06 Nov 1994 08:49:37 GMT"),
            Some(784111777.0)
        );
        assert!(is_duplicate_reasoning_error(
            b"duplicate field reasoning_content"
        ));
        assert!(redact_error_body(br#"{"api_key":"secret"}"#).contains("[REDACTED]"));
        assert_eq!(body_model(Some(br#"{"model":"m"}"#)), "m");
    }
}
