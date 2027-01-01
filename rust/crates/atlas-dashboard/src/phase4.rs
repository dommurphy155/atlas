// Phase 4: Atlas Operator routes (brain/status/settings/kill-switch,
// memory/audit/undo/paid-consents, voice transcribe/partial/warm/
// fillers/tts). Port of dashboard/api/routers/chat_pkg/atlas.py +
// services/atlas/{store,brain,voice,tools}.py.
//
// Honest scope notes:
// * Brain candidates come from the catalogue cache
//   (.cache/{provider}_models.json, 6h TTL as in atlas/bin/models.py)
//   plus key-file enabled counts. Lane C: a stale/missing cache now
//   triggers a native fetch refresh (phase2::refresh_catalogue, with
//   failure backoff) instead of reading as unavailable; a configured
//   local base URL with no model name is probed natively too.
// * Voice: Edge/Piper CLI legs and the OpenAI HTTP legs run natively
//   (no Python bridge); filler generation/warm use the same legs and
//   write the same disk cache. Moonshine/Whisper/Kokoro/NVIDIA model
//   legs still shell to the Python voice service (ONNX/CTranslate2/
//   NVCF), as does config/provider undo. Failure maps to the same
//   501 {fallback:"browser"} / 502 contract as Python.
// * Operator tool-execution loop lives in operator.rs (native).
//   Undo kinds config/provider from THIS route still delegate to the
//   Python tool executor via the bridge; the operator tool path
//   applies them natively.
use crate::*;
use axum::{body::Bytes, extract::DefaultBodyLimit, routing::patch};
use base64::{engine::general_purpose::STANDARD, Engine as _};
use sha2::Digest as _;

// ---------------------------------------------------------------------
// Schema (verbatim from services/atlas/store.py _SCHEMA)
// ---------------------------------------------------------------------
pub(crate) fn ensure_schema(c: &Cfg) {
    let x = conn(c);
    let _ = x.execute_batch(
        "CREATE TABLE IF NOT EXISTS atlas_memory (id TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'fact', text TEXT NOT NULL, scope TEXT NOT NULL DEFAULT 'global', source TEXT NOT NULL DEFAULT 'user_explicit', confidence REAL NOT NULL DEFAULT 1.0, pinned INTEGER NOT NULL DEFAULT 0, local_only INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, expires_at INTEGER NOT NULL DEFAULT 0, superseded_by TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS atlas_session_state (session_id TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT '', last_provider TEXT NOT NULL DEFAULT '', last_model TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS operator_action (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, session_id TEXT NOT NULL DEFAULT '', brain_provider TEXT NOT NULL DEFAULT '', brain_model TEXT NOT NULL DEFAULT '', tool TEXT NOT NULL, args_redacted TEXT NOT NULL DEFAULT '', tier INTEGER NOT NULL DEFAULT 0, decision TEXT NOT NULL DEFAULT 'pending', approver TEXT NOT NULL DEFAULT '', before_hash TEXT NOT NULL DEFAULT '', after_hash TEXT NOT NULL DEFAULT '', undo_id TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_operator_action_ts ON operator_action(ts DESC);
CREATE TABLE IF NOT EXISTS atlas_undo (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, session_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, label TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '{}', applied_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS atlas_brain_route (provider TEXT NOT NULL, model TEXT NOT NULL, successes INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, tool_failures INTEGER NOT NULL DEFAULT 0, empty INTEGER NOT NULL DEFAULT 0, rate_limited INTEGER NOT NULL DEFAULT 0, ewma_latency_ms REAL NOT NULL DEFAULT 0, cooldown_until INTEGER NOT NULL DEFAULT 0, probe_ok INTEGER NOT NULL DEFAULT -1, probe_at INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '', updated_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (provider, model));
CREATE TABLE IF NOT EXISTS atlas_brain_usage (day TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0, turns INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, provider, model));
CREATE TABLE IF NOT EXISTS atlas_paid_consent (id TEXT PRIMARY KEY, provider TEXT NOT NULL, cap_usd REAL NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS atlas_setting (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS atlas_vault_chunk (path TEXT NOT NULL, heading TEXT NOT NULL DEFAULT '', chunk TEXT NOT NULL, mtime INTEGER NOT NULL DEFAULT 0, hash TEXT NOT NULL DEFAULT '', PRIMARY KEY (path, heading, hash));
CREATE INDEX IF NOT EXISTS idx_atlas_vault_path ON atlas_vault_chunk(path);",
    );
}

fn rate(app: &App, ip: &str, route: &str, limit: i64) -> Result<(), Response> {
    let ws = now() - now().rem_euclid(60);
    let key = format!("{}|{}|{}", ip, route, limit);
    let mut m = app.rates.lock().unwrap();
    if m.len() > 512 {
        m.retain(|_, v| v.0 >= ws - 60);
    }
    let e = m.entry(key).or_insert((ws, 0));
    if e.0 != ws {
        *e = (ws, 0);
    }
    e.1 += 1;
    if e.1 > limit {
        let mut r = err(429, "Rate limit exceeded. Try again later.");
        r.headers_mut()
            .insert(header::RETRY_AFTER, (ws + 60 - now()).max(1).to_string().parse().unwrap());
        Err(r)
    } else {
        Ok(())
    }
}

fn query(uri: &Uri) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for pair in uri.query().unwrap_or("").split('&') {
        if let Some((k, v)) = pair.split_once('=') {
            out.insert(k.to_string(), pct_decode(v));
        }
    }
    out
}
fn pct_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if i + 2 < b.len() => {
                let h = std::str::from_utf8(&b[i + 1..i + 3]).unwrap_or("");
                if let Ok(n) = u8::from_str_radix(h, 16) {
                    out.push(n);
                    i += 2;
                } else {
                    out.push(b[i]);
                }
            }
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}
fn qlimit(q: &HashMap<String, String>, default: i64) -> Result<i64, Response> {
    match q.get("limit") {
        None => Ok(default),
        Some(v) => v.parse::<i64>().map_err(|_| err(422, "limit must be an integer")),
    }
}
fn body_json(b: &Bytes) -> Result<Value, Response> {
    if b.is_empty() {
        return Ok(json!({}));
    }
    serde_json::from_slice(b).map_err(|_| err(422, "Request body must be valid JSON"))
}

// ---------------------------------------------------------------------
// Settings (store.py SETTING_DEFAULTS + validate_settings)
// ---------------------------------------------------------------------
const SETTING_DEFAULTS: &[(&str, &str)] = &[
    ("atlas_brain_policy", "auto_free"), ("atlas_paid_allowlist", ""),
    ("atlas_paid_per_turn_cap_usd", "0.50"), ("atlas_paid_daily_cap_usd", "2.00"),
    ("atlas_daily_token_cap", "0"), ("atlas_max_steps", "100"),
    ("atlas_delegate_wait_seconds", "75"),
    ("atlas_delegation_watch_timeout_seconds", "7200"),
    ("atlas_probe_enabled", "true"), ("atlas_kill_switch", "false"),
    ("atlas_vault_path", ""), ("atlas_vault_inbox", "Atlas Inbox.md"),
    ("atlas_stt_model", "whisper-1"), ("atlas_tts_model", "gpt-4o-mini-tts"),
    ("atlas_tts_voice", "alloy"), ("atlas_voice_provider", "auto"),
    ("atlas_stt_provider", "auto"), ("atlas_whisper_model", "tiny.en"),
    ("atlas_moonshine_model", "base"), ("atlas_whisper_beam_size", "1"),
    ("atlas_whisper_vad_min_silence_ms", "500"),
    ("atlas_stt_hotwords", "Atlas Claude Codex Hermes OpenCode"),
    ("atlas_nvidia_stt_model", "nvidia/parakeet-tdt-0.6b"),
    ("atlas_nvidia_stt_language", "en-GB"), ("atlas_nvidia_stt_function", ""),
    ("atlas_nvidia_tts_function", ""),
    ("atlas_nvidia_tts_model", "nvidia/magpie-tts-multilingual"),
    ("atlas_nvidia_voice", "Magpie-Multilingual.EN-US.Aria"),
    ("atlas_nvidia_tts_voice", ""), ("atlas_voice_filler", "true"),
    ("atlas_edge_voice", "en-GB-RyanNeural"), ("atlas_piper_voice", ""),
    ("atlas_kokoro_voice", "bm_george"), ("atlas_voice_speed", "1"),
    ("atlas_voice_pitch_hz", "0"),
    ("atlas_kokoro_blend_voice", ""), ("atlas_kokoro_blend_weight", "0"),
];
pub(crate) fn get_settings(c: &Cfg) -> Map<String, Value> {
    ensure_schema(c);
    let mut out = Map::new();
    for (k, v) in SETTING_DEFAULTS {
        out.insert(k.to_string(), json!(v));
    }
    for r in rows_json(c, "SELECT key, value FROM atlas_setting") {
        if let (Some(k), Some(v)) = (r["key"].as_str(), r["value"].as_str()) {
            if out.contains_key(k) {
                out.insert(k.to_string(), json!(v));
            }
        }
    }
    out
}
pub(crate) fn sget(s: &Map<String, Value>, k: &str) -> String {
    s.get(k).and_then(|v| v.as_str()).unwrap_or("").to_string()
}
fn charset_ok(v: &str, extra: &str, max: usize) -> bool {
    // Mirrors [A-Za-z0-9][A-Za-z0-9<extra>]{0,max}
    let mut ch = v.chars();
    match ch.next() {
        Some(c) if c.is_ascii_alphanumeric() => {}
        _ => return false,
    }
    v.chars().count() <= max + 1
        && ch.all(|c| c.is_ascii_alphanumeric() || extra.contains(c))
}
fn validate_settings(values: &Map<String, Value>) -> Result<Map<String, Value>, String> {
    let unknown: Vec<&String> = values
        .keys()
        .filter(|k| !SETTING_DEFAULTS.iter().any(|(d, _)| *d == k.as_str()))
        .collect();
    if !unknown.is_empty() {
        let mut u: Vec<String> = unknown.iter().map(|s| s.to_string()).collect();
        u.sort();
        return Err(format!("unknown atlas setting(s): {}", u.join(", ")));
    }
    let mut clean = Map::new();
    for (key, raw) in values {
        let mut v = match raw {
            Value::String(s) => s.trim().to_string(),
            Value::Bool(b) => if *b { "True" } else { "False" }.to_string(),
            Value::Number(n) => n.to_string(),
            _ => return Err(format!("{} must be a string", key)),
        };
        match key.as_str() {
            "atlas_brain_policy" => {
                v = v.to_lowercase().replace('-', "_");
                if v != "auto_free" && v != "auto_best" {
                    return Err("atlas_brain_policy must be auto_free or auto_best".into());
                }
            }
            "atlas_probe_enabled" | "atlas_kill_switch" | "atlas_voice_filler" => {
                if v.to_lowercase() != "true" && v.to_lowercase() != "false" {
                    return Err(format!("{} must be true or false", key));
                }
                v = v.to_lowercase();
            }
            "atlas_paid_per_turn_cap_usd" | "atlas_paid_daily_cap_usd"
            | "atlas_voice_speed" => {
                let f: f64 = v.parse().map_err(|_| format!("{} must be a number", key))?;
                let (lo, hi) = if key == "atlas_voice_speed" { (0.5, 2.0) } else { (0.0, 1000.0) };
                if !(lo..=hi).contains(&f) {
                    return Err(format!("{} must be between {} and {}", key, lo, hi));
                }
                v = format!("{:.4}", f);
                while v.ends_with('0') { v.pop(); }
                if v.ends_with('.') { v.pop(); }
                if v.is_empty() || v == "-" { v = "0".into(); }
            }
            "atlas_daily_token_cap" | "atlas_max_steps"
            | "atlas_delegate_wait_seconds"
            | "atlas_delegation_watch_timeout_seconds"
            | "atlas_kokoro_blend_weight" | "atlas_whisper_beam_size"
            | "atlas_whisper_vad_min_silence_ms" | "atlas_voice_pitch_hz" => {
                let n: i64 = v.parse().map_err(|_| format!("{} must be an integer", key))?;
                let (hi, lo) = match key.as_str() {
                    "atlas_max_steps" => (100, 1),
                    "atlas_delegate_wait_seconds" => (300, 0),
                    "atlas_delegation_watch_timeout_seconds" => (86400, 60),
                    "atlas_kokoro_blend_weight" => (100, 0),
                    "atlas_whisper_beam_size" => (5, 1),
                    "atlas_whisper_vad_min_silence_ms" => (2000, 100),
                    "atlas_voice_pitch_hz" => (50, -50),
                    _ => (100_000_000, 0),
                };
                if n < lo || n > hi {
                    return Err(format!("{} must be between {} and {}", key, lo, hi));
                }
                v = n.to_string();
            }
            "atlas_paid_allowlist" => {
                let mut parts: Vec<String> = Vec::new();
                for p in v.split(',').map(|p| p.trim().to_lowercase()).filter(|p| !p.is_empty()) {
                    let ok = p.chars().next().map(|c| c.is_ascii_lowercase()).unwrap_or(false)
                        && p.len() <= 64
                        && p.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-');
                    if !ok {
                        return Err(format!("invalid provider in paid allowlist: {:?}", p));
                    }
                    if !parts.contains(&p) { parts.push(p); }
                }
                v = parts.join(",");
            }
            "atlas_vault_path" => {
                if !v.is_empty() {
                    if v.contains('\0') || v.len() > 4096 {
                        return Err("atlas_vault_path is invalid".into());
                    }
                    if is_secret_path(&v) {
                        return Err("atlas_vault_path must not be a secret path".into());
                    }
                }
            }
            "atlas_vault_inbox" => {
                if v.is_empty() || v.contains('/') || v.contains('\\') || v.contains("..") || v.len() > 200 {
                    return Err("atlas_vault_inbox must be a plain note filename".into());
                }
                if !v.to_lowercase().ends_with(".md") { v += ".md"; }
            }
            "atlas_stt_hotwords" => {
                let probe = if v.is_empty() { "x" } else { &v };
                if v.len() > 200 || !charset_ok(probe, " .,_'-", 10_000) {
                    return Err("atlas_stt_hotwords is invalid".into());
                }
            }
            "atlas_piper_voice" => {
                if !v.is_empty()
                    && !charset_ok(&v, "._-", 99)
                    && !(v.starts_with('/') && v.ends_with(".onnx")
                        && v.chars().all(|c| c.is_ascii_alphanumeric() || "._/-".contains(c)))
                {
                    return Err("atlas_piper_voice is invalid".into());
                }
            }
            _ => {
                // Model/voice/provider name keys (store.py allowlist branch).
                let empty_ok = matches!(key.as_str(),
                    "atlas_kokoro_blend_voice" | "atlas_nvidia_stt_model"
                    | "atlas_nvidia_tts_model" | "atlas_nvidia_tts_voice"
                    | "atlas_nvidia_voice" | "atlas_nvidia_stt_language"
                    | "atlas_nvidia_stt_function" | "atlas_nvidia_tts_function");
                let slash_ok = matches!(key.as_str(),
                    "atlas_nvidia_stt_model" | "atlas_nvidia_tts_model"
                    | "atlas_nvidia_tts_voice" | "atlas_nvidia_voice"
                    | "atlas_nvidia_stt_language" | "atlas_nvidia_stt_function"
                    | "atlas_nvidia_tts_function");
                if v.is_empty() && empty_ok {
                    // empty = no blend / NVIDIA leg not configured
                } else if slash_ok {
                    if !charset_ok(&v, "._/-", 149) {
                        return Err(format!("{} is invalid", key));
                    }
                } else if !charset_ok(&v, "._-", 99) {
                    return Err(format!("{} is invalid", key));
                }
                match key.as_str() {
                    "atlas_voice_provider" if !matches!(v.as_str(),
                        "auto" | "nvidia" | "edge" | "piper" | "kokoro" | "openai" | "browser") =>
                        return Err("atlas_voice_provider must be auto, nvidia, edge, piper, kokoro, openai or browser".into()),
                    "atlas_stt_provider" if !matches!(v.as_str(),
                        "auto" | "moonshine" | "nvidia" | "whisper" | "openai" | "browser") =>
                        return Err("atlas_stt_provider must be auto, moonshine, nvidia, whisper, openai or browser".into()),
                    "atlas_moonshine_model" if !matches!(v.as_str(), "tiny" | "base") =>
                        return Err("atlas_moonshine_model must be tiny or base".into()),
                    "atlas_whisper_model" if !matches!(v.as_str(),
                        "tiny.en" | "base.en" | "small.en" | "medium.en" | "tiny"
                        | "base" | "small" | "medium" | "large-v3-turbo") =>
                        return Err("atlas_whisper_model must be tiny.en, base.en, small.en, medium.en, tiny, base, small, medium or large-v3-turbo".into()),
                    _ => {}
                }
            }
        }
        if v.len() > 4096 {
            return Err(format!("{} too long", key));
        }
        clean.insert(key.clone(), json!(v));
    }
    Ok(clean)
}
fn is_secret_path(v: &str) -> bool {
    let lower = v.to_lowercase().replace('\\', "/");
    lower.split('/').any(|p| matches!(p, ".ssh" | ".aws" | ".gnupg" | ".env" | "id_rsa" | "id_ed25519" | "credentials"))
        || lower.ends_with(".pem") || lower.ends_with(".key")
}
pub(crate) fn set_settings(c: &Cfg, values: &Map<String, Value>) -> Result<Map<String, Value>, String> {
    let clean = validate_settings(values)?;
    ensure_schema(c);
    let x = conn(c);
    for (k, v) in &clean {
        let _ = x.execute(
            "INSERT INTO atlas_setting (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            params![k, v.as_str().unwrap_or("")],
        );
    }
    Ok(get_settings(c))
}
pub(crate) fn kill_switch_on(c: &Cfg) -> (bool, bool) {
    if matches!(envs("ATLAS_OPERATOR_KILL", "").trim(), "1" | "true" | "yes") {
        return (true, true);
    }
    (sget(&get_settings(c), "atlas_kill_switch") == "true", false)
}

// ---------------------------------------------------------------------
// Memory (store.py: secret scan refuses, never redacts-and-stores)
// ---------------------------------------------------------------------
pub(crate) fn secret_scan(text: &str) -> bool {
    let t = text;
    let lower = t.to_lowercase();
    for prefix in ["sk-", "nvapi-"] {
        let mut from = 0;
        while let Some(i) = t[from..].find(prefix) {
            let rest = &t[from + i + prefix.len()..];
            if rest.chars().take_while(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-').count() >= 8 {
                return true;
            }
            from += i + prefix.len();
        }
    }
    for kw in ["api_key", "api-key", "apikey", "password", "passwd", "secret", "token"] {
        let mut from = 0;
        while let Some(i) = lower[from..].find(kw) {
            let rest = lower[from + i + kw.len()..].trim_start();
            if let Some(after) = rest.strip_prefix(':').or_else(|| rest.strip_prefix('=')) {
                if after.trim_start().chars().next().map(|c| !c.is_whitespace()).unwrap_or(false) {
                    return true;
                }
            }
            from += i + kw.len();
        }
    }
    if let Some(i) = lower.find("bearer ") {
        let rest = &t[i + 7..];
        if rest.chars().take_while(|c| c.is_ascii_alphanumeric() || "._-~+/=".contains(*c)).count() >= 8 {
            return true;
        }
    }
    if t.contains("-----BEGIN ") && t.contains("PRIVATE KEY-----") {
        return true;
    }
    for tok in t.split(|c: char| c.is_whitespace() || c == '"' || c == '\'') {
        let parts: Vec<&str> = tok.split('.').collect();
        if parts.len() == 3 && parts[0].starts_with("eyJ")
            && parts[0].len() >= 13 && parts[1].len() >= 10 && parts[2].len() >= 5
            && parts.iter().all(|p| p.chars().all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-'))
        {
            return true;
        }
        let p = tok.trim_start_matches("~/").trim_start_matches('/');
        if p.starts_with(".ssh/") || p.starts_with(".aws/") || p.starts_with(".gnupg/")
            || p == ".env" || p.starts_with(".env.") || p.starts_with("id_rsa")
            || p.starts_with("credentials")
        {
            return true;
        }
    }
    false
}
pub(crate) fn redact_text(s: &str) -> String {
    if secret_scan(s) { "«redacted»".to_string() } else { s.chars().take(2000).collect() }
}
fn redact_args(args: &Value) -> String {
    let mut cleaned = Map::new();
    if let Some(obj) = args.as_object() {
        for (k, v) in obj {
            let lk = k.to_lowercase();
            if ["key", "token", "secret", "password", "auth"].iter().any(|w| lk.contains(w)) {
                cleaned.insert(k.clone(), json!("«redacted»"));
            } else if let Some(s) = v.as_str() {
                cleaned.insert(k.clone(), json!(redact_text(s)));
            } else {
                cleaned.insert(k.clone(), v.clone());
            }
        }
    }
    Value::Object(cleaned).to_string().chars().take(8000).collect()
}

fn mem_row(c: &Cfg, sql: &str, arg: &str) -> Option<Value> {
    let x = conn(c);
    x.query_row(sql, params![arg], |r| {
        Ok(json!({
            "id": r.get::<_, String>(0)?, "kind": r.get::<_, String>(1)?,
            "text": r.get::<_, String>(2)?, "scope": r.get::<_, String>(3)?,
            "source": r.get::<_, String>(4)?, "confidence": r.get::<_, f64>(5)?,
            "pinned": r.get::<_, i64>(6)? != 0, "local_only": r.get::<_, i64>(7)? != 0,
            "created_at": r.get::<_, i64>(8)?, "updated_at": r.get::<_, i64>(9)?,
            "expires_at": r.get::<_, i64>(10)?, "superseded_by": r.get::<_, String>(11)?,
        }))
    }).optional().ok().flatten()
}
pub(crate) const MEM_COLS: &str = "id, kind, text, scope, source, confidence, pinned, local_only, created_at, updated_at, expires_at, superseded_by";
pub(crate) fn memory_get(c: &Cfg, mid: &str) -> Option<Value> {
    ensure_schema(c);
    mem_row(c, &format!("SELECT {} FROM atlas_memory WHERE id = ?", MEM_COLS), mid)
}
pub(crate) fn memory_add(c: &Cfg, text: &str, kind: &str, scope: &str, source: &str,
              confidence: f64, pinned: bool, local_only: bool) -> Result<Value, String> {
    let text: String = text.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(2000).collect();
    if text.is_empty() {
        return Err("memory text is empty".into());
    }
    if secret_scan(&text) {
        return Err("refusing to store memory: text looks like it contains a secret or credential path".into());
    }
    let kind = if matches!(kind, "fact" | "preference" | "rule" | "decision" | "project") { kind } else { "fact" };
    let scope = if matches!(scope, "global" | "project" | "session") { scope } else { "global" };
    let source = if matches!(source, "user_explicit" | "inferred" | "session_summary" | "vault") { source } else { "inferred" };
    ensure_schema(c);
    let x = conn(c);
    if let Some(row) = mem_row(c, &format!("SELECT {} FROM atlas_memory WHERE text = ? AND superseded_by = ''", MEM_COLS), &text) {
        let _ = x.execute("UPDATE atlas_memory SET updated_at = ? WHERE id = ?",
            params![now(), row["id"].as_str().unwrap_or("")]);
        return Ok(row);
    }
    let mid = format!("mem_{}", uid());
    let ts = now();
    x.execute(
        "INSERT INTO atlas_memory (id, kind, text, scope, source, confidence, pinned, local_only, created_at, updated_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
        params![mid, kind, text, scope, source, confidence.clamp(0.0, 1.0),
                pinned as i64, local_only as i64, ts, ts],
    ).map_err(|e| e.to_string())?;
    memory_get(c, &mid).ok_or_else(|| "memory insert failed".to_string())
}
pub(crate) fn memory_rows(c: &Cfg, sql: &str, limit: i64) -> Vec<Value> {
    ensure_schema(c);
    let x = conn(c);
    let Ok(mut st) = x.prepare(sql) else { return vec![] };
    let Ok(rs) = st.query_map(params![limit], |r| {
        Ok(json!({
            "id": r.get::<_, String>(0)?, "kind": r.get::<_, String>(1)?,
            "text": r.get::<_, String>(2)?, "scope": r.get::<_, String>(3)?,
            "source": r.get::<_, String>(4)?, "confidence": r.get::<_, f64>(5)?,
            "pinned": r.get::<_, i64>(6)? != 0, "local_only": r.get::<_, i64>(7)? != 0,
            "created_at": r.get::<_, i64>(8)?, "updated_at": r.get::<_, i64>(9)?,
            "expires_at": r.get::<_, i64>(10)?, "superseded_by": r.get::<_, String>(11)?,
        }))
    }) else { return vec![] };
    rs.filter_map(|r| r.ok()).collect()
}
pub(crate) fn memory_list(c: &Cfg, limit: i64) -> Vec<Value> {
    let limit = limit.clamp(1, 500);
    memory_rows(c, &format!("SELECT {} FROM atlas_memory WHERE superseded_by = '' ORDER BY pinned DESC, updated_at DESC LIMIT ?", MEM_COLS), limit)
}
fn tokens(s: &str) -> std::collections::HashSet<String> {
    s.to_lowercase().split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|t| t.len() >= 3).map(|t| t.to_string()).collect()
}
pub(crate) fn memory_search(c: &Cfg, query: &str, limit: i64) -> Vec<Value> {
    let limit = limit.clamp(1, 50) as usize;
    let q = tokens(query);
    let ts = now();
    let rows = memory_rows(c, &format!(
        "SELECT {} FROM atlas_memory WHERE superseded_by = '' AND (expires_at = 0 OR expires_at > {}) ORDER BY updated_at DESC LIMIT ?", MEM_COLS, ts), 1000);
    let mut scored: Vec<(f64, Value)> = Vec::new();
    for row in rows {
        let overlap = q.intersection(&tokens(row["text"].as_str().unwrap_or(""))).count();
        let pinned = row["pinned"].as_bool().unwrap_or(false);
        if !q.is_empty() && overlap == 0 && !pinned {
            continue;
        }
        let age_days = ((ts - row["updated_at"].as_i64().unwrap_or(ts)) as f64 / 86400.0).max(0.0);
        let score = overlap as f64 * 10.0 + if pinned { 5.0 } else { 0.0 }
            + (2.0 - age_days / 30.0).max(0.0) + row["confidence"].as_f64().unwrap_or(0.0);
        scored.push((score, row));
    }
    scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    scored.into_iter().take(limit).map(|(_, r)| r).collect()
}
pub(crate) fn memory_update(c: &Cfg, mid: &str, text: Option<&str>, kind: Option<&str>,
                 pinned: Option<bool>, local_only: Option<bool>) -> Result<Option<Value>, String> {
    ensure_schema(c);
    let Some(cur) = memory_get(c, mid) else { return Ok(None) };
    if !cur["superseded_by"].as_str().unwrap_or("").is_empty() {
        return Ok(None);
    }
    if let Some(t) = text {
        let norm = t.split_whitespace().collect::<Vec<_>>().join(" ");
        if norm != cur["text"].as_str().unwrap_or("") {
            let new = memory_add(c, t, kind.unwrap_or(cur["kind"].as_str().unwrap_or("fact")),
                cur["scope"].as_str().unwrap_or("global"),
                cur["source"].as_str().unwrap_or("user_explicit"),
                cur["confidence"].as_f64().unwrap_or(1.0),
                pinned.unwrap_or(cur["pinned"].as_bool().unwrap_or(false)),
                local_only.unwrap_or(cur["local_only"].as_bool().unwrap_or(false)))?;
            let _ = conn(c).execute(
                "UPDATE atlas_memory SET superseded_by = ?, updated_at = ? WHERE id = ?",
                params![new["id"].as_str().unwrap_or(""), now(), mid]);
            return Ok(Some(new));
        }
    }
    let x = conn(c);
    if let Some(k) = kind {
        if matches!(k, "fact" | "preference" | "rule" | "decision" | "project") {
            let _ = x.execute("UPDATE atlas_memory SET kind = ?, updated_at = ? WHERE id = ?", params![k, now(), mid]);
        }
    }
    if let Some(p) = pinned {
        let _ = x.execute("UPDATE atlas_memory SET pinned = ?, updated_at = ? WHERE id = ?", params![p as i64, now(), mid]);
    }
    if let Some(l) = local_only {
        let _ = x.execute("UPDATE atlas_memory SET local_only = ?, updated_at = ? WHERE id = ?", params![l as i64, now(), mid]);
    }
    Ok(memory_get(c, mid))
}
pub(crate) fn memory_forget(c: &Cfg, mid: &str) -> Option<Value> {
    ensure_schema(c);
    let cur = memory_get(c, mid)?;
    let _ = conn(c).execute("DELETE FROM atlas_memory WHERE id = ?", params![mid]);
    Some(cur)
}
pub(crate) fn memory_restore(c: &Cfg, row: &Value) -> Result<Value, String> {
    ensure_schema(c);
    let id = row["id"].as_str().ok_or("memory row missing id")?;
    conn(c).execute(
        "INSERT OR REPLACE INTO atlas_memory (id, kind, text, scope, source, confidence, pinned, local_only, created_at, updated_at, expires_at, superseded_by) VALUES (?,?,?,?,?,?,?,?,?,?,?,'')",
        params![id, row["kind"].as_str().unwrap_or("fact"), row["text"].as_str().unwrap_or(""),
            row["scope"].as_str().unwrap_or("global"), row["source"].as_str().unwrap_or("user_explicit"),
            row["confidence"].as_f64().unwrap_or(1.0),
            row["pinned"].as_bool().unwrap_or(false) as i64,
            row["local_only"].as_bool().unwrap_or(false) as i64,
            row["created_at"].as_i64().filter(|n| *n != 0).unwrap_or_else(now), now(),
            row["expires_at"].as_i64().unwrap_or(0)],
    ).map_err(|e| e.to_string())?;
    memory_get(c, id).ok_or_else(|| "memory restore failed".to_string())
}

// ---------------------------------------------------------------------
// Operator audit / undo / consents / usage
// ---------------------------------------------------------------------
fn audit_begin(c: &Cfg, tool: &str, tier: i64, args: &Value) -> String {
    ensure_schema(c);
    let aid = format!("op_{}", uid());
    let _ = conn(c).execute(
        "INSERT INTO operator_action (id, ts, session_id, brain_provider, brain_model, tool, args_redacted, tier, decision, before_hash) VALUES (?,?,'','','',?,?,?,'pending','')",
        params![aid, now(), tool, redact_args(args), tier]);
    aid
}
fn audit_finish(c: &Cfg, aid: &str, decision: &str, approver: &str, result: &str, undo_id: &str) {
    let _ = conn(c).execute(
        "UPDATE operator_action SET decision = ?, approver = ?, result = ?, undo_id = ? WHERE id = ?",
        params![decision, approver, result.chars().take(4000).collect::<String>(), undo_id, aid]);
}
pub(crate) fn audit_begin_full(c: &Cfg, session_id: &str, tool: &str, tier: i64,
                               args: &Value, brain_provider: &str,
                               brain_model: &str) -> String {
    ensure_schema(c);
    let aid = format!("op_{}", uid());
    let _ = conn(c).execute(
        "INSERT INTO operator_action (id, ts, session_id, brain_provider, brain_model, tool, args_redacted, tier, decision, before_hash) VALUES (?,?,?,?,?,?,?,?,'pending','')",
        params![aid, now(), session_id, brain_provider, brain_model, tool,
                redact_args(args), tier]);
    aid
}
pub(crate) fn audit_finish_full(c: &Cfg, aid: &str, decision: &str,
                                approver: &str, result: &str,
                                after_hash: &str, undo_id: &str) {
    let _ = conn(c).execute(
        "UPDATE operator_action SET decision = ?, approver = ?, result = ?, after_hash = ?, undo_id = ? WHERE id = ?",
        params![decision, approver, result.chars().take(4000).collect::<String>(),
                after_hash, undo_id, aid]);
}
pub(crate) fn audit_list(c: &Cfg, limit: i64) -> Vec<Value> {
    ensure_schema(c);
    rows_json(c, &format!(
        "SELECT * FROM operator_action ORDER BY ts DESC, rowid DESC LIMIT {}", limit.clamp(1, 500)))
}
pub(crate) fn undo_list(c: &Cfg, limit: i64) -> Vec<Value> {
    ensure_schema(c);
    rows_json(c, &format!(
        "SELECT id, ts, session_id, kind, label, applied_at FROM atlas_undo ORDER BY ts DESC, rowid DESC LIMIT {}",
        limit.clamp(1, 100)))
}
pub(crate) fn undo_peek(c: &Cfg, undo_id: &str) -> Option<Value> {
    ensure_schema(c);
    let x = conn(c);
    let row = if undo_id.is_empty() {
        x.query_row("SELECT id, ts, session_id, kind, label, payload, applied_at FROM atlas_undo WHERE applied_at = 0 ORDER BY ts DESC, rowid DESC LIMIT 1",
            [], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?, r.get::<_, String>(4)?, r.get::<_, String>(5)?,
                        r.get::<_, i64>(6)?))).optional().ok().flatten()
    } else {
        x.query_row("SELECT id, ts, session_id, kind, label, payload, applied_at FROM atlas_undo WHERE id = ? AND applied_at = 0",
            params![undo_id], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?, r.get::<_, String>(2)?,
                        r.get::<_, String>(3)?, r.get::<_, String>(4)?, r.get::<_, String>(5)?,
                        r.get::<_, i64>(6)?))).optional().ok().flatten()
    }?;
    let payload: Value = serde_json::from_str(&row.5).unwrap_or(json!({}));
    Some(json!({"id": row.0, "ts": row.1, "session_id": row.2, "kind": row.3,
                "label": row.4, "payload": payload, "applied_at": row.6}))
}
fn consent_list(c: &Cfg) -> Vec<Value> {
    ensure_schema(c);
    let _ = conn(c).execute("DELETE FROM atlas_paid_consent WHERE expires_at <= ?", params![now()]);
    rows_json(c, "SELECT * FROM atlas_paid_consent ORDER BY created_at DESC")
}
fn consent_for(c: &Cfg, provider: &str) -> Option<Value> {
    consent_list(c).into_iter().find(|r| r["provider"].as_str() == Some(provider))
}
pub(crate) fn today_string() -> String {
    // Civil-from-days (UTC; Python uses localtime, VPS runs UTC).
    let days = now().div_euclid(86400);
    let z = days + 719468;
    let era = z.div_euclid(146097);
    let doe = z.rem_euclid(146097);
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{:04}-{:02}-{:02}", y, m, d)
}
pub(crate) fn usage_today(c: &Cfg) -> Value {
    ensure_schema(c);
    let day = today_string();
    let x = conn(c);
    let (tokens, cost, turns) = x.query_row(
        "SELECT COALESCE(SUM(tokens),0), COALESCE(SUM(cost_usd),0), COALESCE(SUM(turns),0) FROM atlas_brain_usage WHERE day = ?",
        params![day], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, f64>(1)?, r.get::<_, i64>(2)?)))
        .unwrap_or((0, 0.0, 0));
    json!({"day": day, "tokens": tokens, "cost_usd": cost, "turns": turns})
}
pub(crate) fn route_state(c: &Cfg, provider: &str, model: &str) -> Value {
    ensure_schema(c);
    let rows = rows_json(c, &format!(
        "SELECT * FROM atlas_brain_route WHERE provider = '{}' AND model = '{}'",
        provider.replace('\'', ""), model.replace('\'', "")));
    rows.into_iter().next().unwrap_or_else(|| json!({
        "provider": provider, "model": model, "successes": 0, "failures": 0,
        "tool_failures": 0, "empty": 0, "rate_limited": 0, "ewma_latency_ms": 0.0,
        "cooldown_until": 0, "probe_ok": -1, "probe_at": 0, "last_error": "", "updated_at": 0}))
}

// ---------------------------------------------------------------------
// Brain router (brain.py choose/gather, catalogue-cache backed)
// ---------------------------------------------------------------------
#[derive(Clone)]
pub(crate) struct Cand {
    pub(crate) provider: String, pub(crate) model: String,
    pub(crate) tier: String, pub(crate) cost_class: String,
    pub(crate) prompt_price: Option<f64>,
    pub(crate) completion_price: Option<f64>,
    pub(crate) context_length: i64, pub(crate) tool_evidence: String,
    pub(crate) score_hint: f64, pub(crate) catalogue_rank: usize,
    pub(crate) modalities: Vec<String>,
    pub(crate) reason: String, pub(crate) excluded: String,
}
impl Cand {
    pub(crate) fn cost_label(&self) -> &'static str {
        match self.cost_class.as_str() {
            "free" => "Free", "keyless" => "Free · no key",
            "local" => "Local · free", "paid" => "Paid",
            _ => "Price unknown",
        }
    }
    pub(crate) fn is_paid_boundary(&self) -> bool {
        self.cost_class == "paid" || self.cost_class == "unknown"
    }
    pub(crate) fn estimate_cost(&self, input: i64, output: i64) -> Option<f64> {
        if matches!(self.cost_class.as_str(), "free" | "keyless" | "local") {
            return Some(0.0);
        }
        match (self.prompt_price, self.completion_price) {
            (Some(p), Some(q)) => Some(input as f64 * p + output as f64 * q),
            _ => None,
        }
    }
    pub(crate) fn public(&self) -> Value {
        json!({"provider": self.provider, "model": self.model, "tier": self.tier,
               "cost_class": self.cost_class, "cost_label": self.cost_label(),
               "reason": if self.reason.is_empty() { &self.excluded } else { &self.reason },
               "available": self.excluded.is_empty(),
               "context_length": self.context_length,
               "tool_evidence": self.tool_evidence})
    }
}
// (slug, tier, requires_key, key_prefix, key_file relative to data root, env override)
pub(crate) const PROVIDERS: &[(&str, &str, bool, &str, &str, &str)] = &[
    ("openrouter", "free", true, "sk-", "openrouter_data/openroute_keys.txt", "ATLAS_OPENROUTER_KEYS_FILE"),
    ("nvidia", "free", true, "nvapi-", "nvda_data/keys.txt", "ATLAS_NV_KEYS_FILE"),
    ("groq", "free", true, "gsk_", "groq_data/keys.txt", "ATLAS_GROQ_KEYS_FILE"),
    ("kilo", "no_api_key", false, "", "kilo_data/keys.txt", ""),
    // Credits/prepaid lanes: paid tier, so Auto-Free stops at the
    // paid boundary and only consent/Auto-Best allowlist can use them.
    ("inferaft", "paid", true, "rl_", "inferaft_data/keys.txt", "ATLAS_INFERAFT_KEYS_FILE"),
    ("dahl", "paid", true, "dahl_", "dahl_data/keys.txt", "ATLAS_DAHL_KEYS_FILE"),
    ("openai", "paid", true, "sk-", "openai_data/keys.txt", "ATLAS_OPENAI_KEYS_FILE"),
    ("anthropic", "paid", true, "sk-ant-", "anthropic_data/keys.txt", "ATLAS_ANTHROPIC_KEYS_FILE"),
    ("google", "paid", true, "", "google_data/keys.txt", "ATLAS_GOOGLE_KEYS_FILE"),
    ("xai", "paid", true, "xai-", "xai_data/keys.txt", "ATLAS_XAI_KEYS_FILE"),
    ("deepseek", "paid", true, "sk-", "deepseek_data/keys.txt", "ATLAS_DEEPSEEK_KEYS_FILE"),
    ("zai", "paid", true, "", "zai_data/keys.txt", "ATLAS_ZAI_KEYS_FILE"),
    ("moonshot", "paid", true, "sk-", "moonshot_data/keys.txt", "ATLAS_MOONSHOT_KEYS_FILE"),
    ("minimax", "paid", true, "", "minimax_data/keys.txt", "ATLAS_MINIMAX_KEYS_FILE"),
    ("alibaba", "paid", true, "sk-", "alibaba_data/keys.txt", "ATLAS_ALIBABA_KEYS_FILE"),
    ("mistral", "paid", true, "", "mistral_data/keys.txt", "ATLAS_MISTRAL_KEYS_FILE"),
    ("cohere", "paid", true, "", "cohere_data/keys.txt", "ATLAS_COHERE_KEYS_FILE"),
];
fn data_root(c: &Cfg) -> PathBuf {
    std::env::var("ATLAS_DATA_DIR").map(PathBuf::from).unwrap_or_else(|_| c.root.join("data"))
}
pub(crate) fn enabled_keys(c: &Cfg, slug: &str) -> i64 {
    // Counts only; key values never leave this function.
    let Some((_, _, _, prefix, rel, env_key)) = PROVIDERS.iter().find(|p| p.0 == slug) else { return 0 };
    let path = if !env_key.is_empty() && !envs(env_key, "").is_empty() {
        PathBuf::from(envs(env_key, ""))
    } else if slug == "openrouter" && !envs("KEY_FILE", "").is_empty() {
        PathBuf::from(envs("KEY_FILE", ""))
    } else {
        data_root(c).join(rel)
    };
    let Ok(text) = std::fs::read_to_string(path) else { return 0 };
    text.lines().map(|l| l.trim())
        .filter(|s| !s.is_empty() && !s.starts_with('#')
            && (prefix.is_empty() || s.starts_with(prefix)))
        .count() as i64
}
pub(crate) fn price_of(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        Value::String(s) if !s.is_empty() => s.parse().ok(),
        _ => None,
    }
}
pub(crate) fn catalogue_items(c: &Cfg, provider: &str) -> Vec<Value> {
    // .cache/{provider}_models.json + meta, 6h TTL (atlas/bin/models.py).
    let dir = c.root.join(".cache");
    let meta: Value = std::fs::read_to_string(dir.join(format!("{}_models.meta.json", provider)))
        .ok().and_then(|s| serde_json::from_str(&s).ok()).unwrap_or(json!(null));
    let fetched = meta["fetched_at"].as_i64().unwrap_or(0);
    if fetched == 0 || now() - fetched > 6 * 3600 {
        return vec![];
    }
    let Ok(text) = std::fs::read_to_string(dir.join(format!("{}_models.json", provider))) else { return vec![] };
    let Ok(Value::Array(mut items)) = serde_json::from_str::<Value>(&text) else { return vec![] };
    // catalogue(free_only=True) for the free/keyless lanes only.
    // Inferaft/Dahl are credits/prepaid: mark rows paid so stale
    // zero-priced caches cannot leak into free-only consumers.
    if matches!(provider, "inferaft" | "dahl") {
        for m in items.iter_mut() { m["raw"]["paid"] = json!(true); }
    }
    if matches!(provider, "openrouter" | "kilo" | "groq") {
        items.retain(|m| {
            m["raw"]["paid"].as_bool() != Some(true)
                && price_of(&m["pricing"]["prompt"]).unwrap_or(0.0) == 0.0
                && price_of(&m["pricing"]["completion"]).unwrap_or(0.0) == 0.0
        });
    }
    // rank() approximation: task weights + context + score_hint.
    let score = |m: &Value| -> f64 {
        let tasks: Vec<&str> = m["tasks"].as_array()
            .map(|a| a.iter().filter_map(|t| t.as_str()).collect()).unwrap_or_default();
        let mut s = m["context_length"].as_i64().unwrap_or(0) as f64 * 0.00002
            + m["score_hint"].as_f64().unwrap_or(0.0) * 10.0;
        if tasks.contains(&"conversational") { s += 100.0; }
        if tasks.contains(&"coding") { s += 25.0; }
        if tasks.contains(&"reasoning") { s += 15.0 - 30.0; }
        s
    };
    items.sort_by(|a, b| score(b).partial_cmp(&score(a)).unwrap_or(std::cmp::Ordering::Equal));
    items
}
pub(crate) fn local_model(c: &Cfg) -> (String, String) {
    // (base_url, model) from env or data/local_data/config.json slots.
    let mut base = envs("ATLAS_LOCAL_BASE_URL", "");
    let mut model = envs("ATLAS_LOCAL_MODEL", "");
    if base.is_empty() || model.is_empty() {
        if let Ok(text) = std::fs::read_to_string(data_root(c).join("local_data/config.json")) {
            if let Ok(v) = serde_json::from_str::<Value>(&text) {
                let slot = if v.get("custom").is_some() || v.get("managed").is_some() {
                    let active = v["active_source"].as_str().unwrap_or("custom");
                    v[if active == "managed" { "managed" } else { "custom" }].clone()
                } else { v.clone() };
                if base.is_empty() { base = slot["base_url"].as_str().unwrap_or("").into(); }
                if model.is_empty() { model = slot["model"].as_str().unwrap_or("").into(); }
            }
        }
    }
    (base, model)
}
fn cost_class_for(tier: &str, item: &Value) -> &'static str {
    let pricing_known = price_of(&item["pricing"]["prompt"]).is_some()
        && price_of(&item["pricing"]["completion"]).is_some();
    let prompt = price_of(&item["pricing"]["prompt"]);
    let completion = price_of(&item["pricing"]["completion"]);
    if tier == "local" {
        "local"
    } else if item["raw"]["paid"].as_bool() == Some(true) || tier == "paid" {
        // Paid tier wins even over stale zero pricing (Inferaft/Dahl).
        "paid"
    } else if pricing_known && prompt == Some(0.0) && completion == Some(0.0) {
        if tier == "no_api_key" { "keyless" } else { "free" }
    } else if pricing_known && (prompt.unwrap_or(0.0) != 0.0 || completion.unwrap_or(0.0) != 0.0) {
        "paid"
    } else {
        "unknown"
    }
}
fn cand_from_item(c: &Cfg, provider: &str, tier: &str, item: &Value, rank: usize) -> Cand {
    let model = item["id"].as_str().unwrap_or("").to_string();
    let pricing_known = price_of(&item["pricing"]["prompt"]).is_some()
        && price_of(&item["pricing"]["completion"]).is_some();
    let prompt = if pricing_known { price_of(&item["pricing"]["prompt"]) } else { None };
    let completion = if pricing_known { price_of(&item["pricing"]["completion"]) } else { None };
    let cost_class = cost_class_for(tier, item).to_string();
    let route = route_state(c, provider, &model);
    let probe_ok = route["probe_ok"].as_i64().unwrap_or(-1);
    let probe_at = route["probe_at"].as_i64().unwrap_or(0);
    let supported: Vec<String> = item["raw"]["supported_parameters"].as_array()
        .map(|a| a.iter().filter_map(|t| t.as_str().map(|s| s.to_lowercase())).collect())
        .unwrap_or_default();
    let tool_evidence = if probe_ok >= 0 && now() - probe_at < 7 * 86400 {
        if probe_ok != 0 { "yes" } else { "no" }
    } else if route["successes"].as_i64().unwrap_or(0) > 0
        && route["tool_failures"].as_i64().unwrap_or(0) == 0 {
        "yes"
    } else if route["tool_failures"].as_i64().unwrap_or(0) >= 3 {
        "no"
    } else if supported.iter().any(|s| s == "tools") {
        "yes"
    } else if !supported.is_empty() {
        "no"
    } else {
        "unknown"
    }.to_string();
    Cand {
        provider: provider.into(), model, tier: tier.into(), cost_class,
        prompt_price: prompt, completion_price: completion,
        context_length: item["context_length"].as_i64().unwrap_or(0),
        tool_evidence,
        score_hint: item["score_hint"].as_f64().unwrap_or(0.0),
        catalogue_rank: rank,
        modalities: item["modalities"].as_array()
            .map(|a| a.iter().filter_map(|t| t.as_str().map(|s| s.to_lowercase())).collect())
            .unwrap_or_default(),
        reason: String::new(), excluded: String::new(),
    }
}

fn catalogue_refresh_due(slug: &str) -> bool {
    catalogue_failure_map().lock().unwrap()
        .get(slug).map(|at| now() - *at > 600).unwrap_or(true)
}
fn note_catalogue_refresh_failure(slug: &str) {
    catalogue_failure_map().lock().unwrap().insert(slug.to_string(), now());
}
fn catalogue_failure_map()
    -> &'static std::sync::Mutex<std::collections::HashMap<String, i64>> {
    static MAP: std::sync::OnceLock<
        std::sync::Mutex<std::collections::HashMap<String, i64>>> =
        std::sync::OnceLock::new();
    MAP.get_or_init(|| std::sync::Mutex::new(std::collections::HashMap::new()))
}
fn gather(c: &Cfg) -> (Vec<Cand>, Vec<Cand>) {
    let mut candidates = Vec::new();
    let mut excluded = Vec::new();
    let blank = |provider: &str, tier: &str, cost: &str, why: &str| Cand {
        provider: provider.into(), model: String::new(), tier: tier.into(),
        cost_class: cost.into(), prompt_price: None, completion_price: None,
        context_length: 0, tool_evidence: "unknown".into(), score_hint: 0.0,
        catalogue_rank: 999, modalities: vec![], reason: String::new(),
        excluded: why.into(),
    };
    for (slug, tier, requires_key, ..) in PROVIDERS {
        if *requires_key && enabled_keys(c, slug) <= 0 {
            excluded.push(blank(slug, tier, if *tier == "paid" { "paid" } else { "unknown" },
                                "no enabled key configured"));
            continue;
        }
        let mut items = catalogue_items(c, slug);
        if items.is_empty() {
            // Native catalogue fetch refresh (lane C): stale/missing
            // cache fetches instead of excluding the provider. Failure
            // backs off 10 minutes per provider so a dead upstream is
            // not re-hit on every brain request.
            if catalogue_refresh_due(slug) {
                let app = App { cfg: c.clone(),
                    rates: std::sync::Arc::new(std::sync::Mutex::new(
                        std::collections::HashMap::new())) };
                match crate::phase2::refresh_catalogue(&app, slug, true) {
                    Some(_fresh) => {
                        items = catalogue_items(c, slug);
                    }
                    None => note_catalogue_refresh_failure(slug),
                }
            }
        }
        if items.is_empty() {
            excluded.push(blank(slug, tier, if *tier == "paid" { "paid" } else { "unknown" },
                                "model catalogue empty or unavailable"));
            continue;
        }
        for (rank, item) in items.iter().enumerate() {
            if item["id"].as_str().unwrap_or("").is_empty() { continue; }
            candidates.push(cand_from_item(c, slug, tier, item, rank));
        }
    }
    let (base, model) = local_model(c);
    if base.is_empty() && model.is_empty() {
        excluded.push(blank("local", "local", "local", "no local model configured"));
    } else if model.is_empty() {
        // Probe the endpoint catalogue natively (models.local_models):
        // phantom `default` rows filtered in phase2's local parser.
        let app = App { cfg: c.clone(),
            rates: std::sync::Arc::new(std::sync::Mutex::new(
                std::collections::HashMap::new())) };
        let probed = if catalogue_refresh_due("local") {
            match crate::phase2::refresh_catalogue(&app, "local", true) {
                Some(rows) => rows,
                None => {
                    note_catalogue_refresh_failure("local");
                    vec![]
                }
            }
        } else { vec![] };
        if probed.is_empty() {
            excluded.push(blank("local", "local", "local", "local endpoint unreachable"));
        } else {
            for (rank, item) in probed.iter().enumerate() {
                if item["id"].as_str().unwrap_or("").is_empty() { continue; }
                candidates.push(cand_from_item(c, "local", "local", item, rank));
            }
        }
    } else {
        candidates.push(Cand {
            provider: "local".into(), model, tier: "local".into(),
            cost_class: "local".into(), prompt_price: Some(0.0),
            completion_price: Some(0.0), context_length: 0,
            tool_evidence: "unknown".into(), score_hint: 0.0,
            catalogue_rank: 0, modalities: vec!["text".into()],
            reason: String::new(), excluded: String::new(),
        });
    }
    (candidates, excluded)
}
fn voice_excluded_reason(model: &str) -> String {
    let m = model.to_lowercase();
    if ["glm", "thinking", "reasoner", "deepseek-r1", "-ultra", "550b", "405b"]
        .iter().any(|w| m.contains(w))
    {
        return "excluded from voice lane: GLM/planner-class model (voice needs the fastest tool-capable free lane)".into();
    }
    // (\d{3,})b\b with >=100
    let b = m.as_bytes();
    let mut i = 0;
    while i < b.len() {
        if b[i].is_ascii_digit() {
            let start = i;
            while i < b.len() && b[i].is_ascii_digit() { i += 1; }
            if i - start >= 3 && i < b.len() && b[i] == b'b'
                && (i + 1 == b.len() || !b[i + 1].is_ascii_alphanumeric())
            {
                let n: i64 = m[start..i].parse().unwrap_or(0);
                if n >= 100 {
                    return format!("excluded from voice lane: {}B planner-class model is too slow for a call", n);
                }
            }
        } else {
            i += 1;
        }
    }
    String::new()
}
fn gate(c: &Cfg, cand: &Cand, lane: &str, settings: &Map<String, Value>, usage: &Value) -> String {
    if cand.model.is_empty() {
        return "no model".into();
    }
    if !cand.modalities.is_empty() && !cand.modalities.iter().any(|m| m == "text") {
        return "not chat-usable (no text modality)".into();
    }
    if cand.modalities.iter().any(|m| matches!(m.as_str(),
        "embeddings" | "audio" | "speech" | "rerank" | "moderation")) {
        return "not chat-usable (non-chat modality)".into();
    }
    if cand.tool_evidence == "no" {
        return "no tool-calling evidence (catalogue/probe says no)".into();
    }
    if lane == "voice" {
        let r = voice_excluded_reason(&cand.model);
        if !r.is_empty() { return r; }
    }
    let need: i64 = if lane == "voice" { 8_000 } else { 32_000 };
    if cand.context_length != 0 && cand.context_length < need {
        return format!("context {} below {} lane need {}", cand.context_length, lane, need);
    }
    let route = route_state(c, &cand.provider, &cand.model);
    if route["cooldown_until"].as_i64().unwrap_or(0) > now() {
        return "in cooldown after recent failures/rate limit".into();
    }
    let token_cap: i64 = sget(settings, "atlas_daily_token_cap").parse().unwrap_or(0);
    if token_cap > 0 && usage["tokens"].as_i64().unwrap_or(0) >= token_cap {
        return "operator daily token cap reached".into();
    }
    String::new()
}
fn score_key(c: &Cfg, cand: &Cand, lane: &str) -> (i64, i64, i64, i64, i64, i64, i64, i64) {
    // Lexicographic tuple scaled to integers (brain.py _score).
    let route = route_state(c, &cand.provider, &cand.model);
    let successes = route["successes"].as_i64().unwrap_or(0);
    let failures = route["failures"].as_i64().unwrap_or(0) + route["empty"].as_i64().unwrap_or(0);
    let tool_failures = route["tool_failures"].as_i64().unwrap_or(0);
    let reliability = ((tool_failures * 3 + failures) as f64
        / (successes + failures).max(1) as f64 * 1000.0) as i64;
    let latency = route["ewma_latency_ms"].as_f64().unwrap_or(0.0);
    let latency_rank = if latency > 0.0 { latency as i64 } else { 4000 };
    // Free-lane preference only: Inferaft/Dahl are paid boundary
    // candidates now and rank by policy_class, not this list.
    let order: &[&str] = if lane == "voice" {
        &["kilo", "groq", "openrouter", "nvidia", "local"]
    } else {
        &["openrouter", "nvidia", "groq", "kilo", "local"]
    };
    let provider_rank = order.iter().position(|p| *p == cand.provider)
        .unwrap_or(order.len()) as i64;
    let policy_class = match cand.cost_class.as_str() {
        "free" | "keyless" | "local" => 0, "paid" => 1, _ => 2,
    };
    let evidence_rank = match cand.tool_evidence.as_str() { "yes" => 0, "unknown" => 1, _ => 2 };
    if lane == "voice" {
        let m = cand.model.to_lowercase();
        let fast = if ["lightning", "flash", "nemotron", "mini", "small", "nano", "turbo", "instant", "fast"]
            .iter().any(|w| m.contains(w)) { 0 } else { 1 };
        (policy_class, evidence_rank, reliability, fast, latency_rank,
         provider_rank, cand.catalogue_rank as i64, -(cand.score_hint * 1000.0) as i64)
    } else {
        (policy_class, evidence_rank, reliability, cand.catalogue_rank as i64,
         -(cand.score_hint * 1000.0) as i64, -cand.context_length,
         provider_rank, latency_rank)
    }
}
fn reason_for(cand: &Cand, lane: &str, policy: &str) -> String {
    let mut bits = vec![cand.cost_label().to_string()];
    if cand.tool_evidence == "yes" {
        bits.push("tool-calling proven".into());
    } else if cand.tool_evidence == "unknown" {
        bits.push("tool-calling unproven (probe/telemetry will tell)".into());
    }
    if cand.context_length != 0 {
        bits.push(format!("{}k context", cand.context_length / 1000));
    }
    bits.push(format!("{} lane", lane));
    if policy == "auto_best" && cand.cost_class != "paid" {
        bits.push("free preferred over paid".into());
    }
    bits.join(" · ")
}
fn parse_pin(pin: &str) -> Option<(String, String)> {
    let (provider, model) = pin.trim().split_once('/')?;
    let provider = provider.trim().to_lowercase();
    let model = model.trim().to_string();
    let pok = provider.chars().next().map(|c| c.is_ascii_lowercase()).unwrap_or(false)
        && provider.len() <= 64
        && provider.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_' || c == '-');
    let mok = model.chars().next()
        .map(|c| c.is_ascii_alphanumeric() || c == '~').unwrap_or(false)
        && model.len() <= 200
        && model.chars().all(|c| c.is_ascii_alphanumeric() || "._:/@+~[]-".contains(c));
    if pok && mok { Some((provider, model)) } else { None }
}
pub(crate) struct BrainChoiceFull {
    pub(crate) chain: Vec<Cand>,
    pub(crate) paid_boundary: Option<Cand>,
    pub(crate) public: Value,
}
pub(crate) fn brain_choose(c: &Cfg, lane: &str, pin: &str) -> Value {
    brain_choose_full(c, lane, pin).public
}
pub(crate) fn brain_choose_full(c: &Cfg, lane: &str, pin: &str) -> BrainChoiceFull {
    let settings = get_settings(c);
    let usage = usage_today(c);
    let policy = sget(&settings, "atlas_brain_policy");
    let (kill, _) = kill_switch_on(c);
    let (candidates, mut excluded) = gather(c);
    let allowlist: Vec<String> = sget(&settings, "atlas_paid_allowlist")
        .split(',').map(|p| p.trim().to_string()).filter(|p| !p.is_empty()).collect();
    let per_turn_cap: f64 = sget(&settings, "atlas_paid_per_turn_cap_usd").parse().unwrap_or(0.0);
    let daily_cap: f64 = sget(&settings, "atlas_paid_daily_cap_usd").parse().unwrap_or(0.0);
    let spent = usage["cost_usd"].as_f64().unwrap_or(0.0);
    let mut chain: Vec<Cand> = Vec::new();
    let mut boundary: Option<Cand> = None;
    for mut cand in candidates {
        let g = gate(c, &cand, lane, &settings, &usage);
        if !g.is_empty() {
            cand.excluded = g;
            excluded.push(cand);
            continue;
        }
        if matches!(cand.cost_class.as_str(), "free" | "keyless" | "local") {
            cand.reason = reason_for(&cand, lane, &policy);
            chain.push(cand);
            continue;
        }
        if let Some(consent) = consent_for(c, &cand.provider) {
            let est = cand.estimate_cost(4000, 1000);
            let consent_cap = consent["cap_usd"].as_f64().unwrap_or(0.0);
            let cap = [per_turn_cap, consent_cap].iter().cloned()
                .filter(|x| *x > 0.0).fold(f64::INFINITY, f64::min);
            let cap = if cap.is_infinite() { 0.0 } else { cap };
            if (est.is_none() || cap == 0.0 || est.unwrap() <= cap)
                && !(daily_cap > 0.0 && spent >= daily_cap)
            {
                cand.reason = "paid consent on file (scoped, revocable)".into();
                chain.push(cand);
                continue;
            }
        }
        if policy == "auto_best" && cand.cost_class == "paid"
            && allowlist.contains(&cand.provider)
        {
            let consent = consent_for(c, &cand.provider);
            let est = cand.estimate_cost(4000, 1000);
            if consent.is_none() {
                cand.excluded = "paid: no live consent for this provider".into();
                if boundary.is_none() { boundary = Some(cand.clone()); }
                excluded.push(cand);
                continue;
            }
            if est.is_some() && per_turn_cap > 0.0 && est.unwrap() > per_turn_cap {
                cand.excluded = "paid: estimated cost above per-turn cap".into();
                excluded.push(cand);
                continue;
            }
            if daily_cap > 0.0 && spent >= daily_cap {
                cand.excluded = "paid: daily spend cap reached".into();
                excluded.push(cand);
                continue;
            }
            cand.reason = "Auto-Best paid (allowlisted, consented, in caps)".into();
            chain.push(cand);
            continue;
        }
        cand.excluded = if cand.cost_class == "paid" {
            "paid boundary: Auto-Free never spends without asking".into()
        } else {
            "price unknown: never treated as free, ask before using".into()
        };
        if boundary.as_ref().map(|b| score_key(c, &cand, lane) < score_key(c, b, lane)).unwrap_or(true) {
            boundary = Some(cand.clone());
        }
        excluded.push(cand);
    }
    chain.sort_by_key(|cand| score_key(c, cand, lane));
    chain.truncate(8);
    let mut reason = String::new();
    if !pin.is_empty() {
        if let Some((provider, model)) = parse_pin(pin) {
            if let Some(pos) = chain.iter().position(|x| x.provider == provider && x.model == model) {
                let mut pinned = chain.remove(pos);
                pinned.reason = "pinned for this session".into();
                chain.insert(0, pinned);
            } else if let Some(pe) = excluded.iter()
                .find(|x| x.provider == provider && x.model == model).cloned()
            {
                if pe.is_paid_boundary()
                    && (pe.excluded.starts_with("paid boundary")
                        || pe.excluded.starts_with("price unknown")
                        || pe.excluded.starts_with("paid:"))
                {
                    boundary = Some(pe);
                    chain = vec![];
                } else {
                    return BrainChoiceFull { chain: vec![], paid_boundary: None,
                        public: json!({"provider": "", "model": "", "tier": "",
                        "cost_label": "", "cost_class": "",
                        "reason": format!("pinned brain {} unavailable: {}", pin, pe.excluded),
                        "available": false, "lane": lane, "policy": policy,
                        "kill_switch": kill, "chain": [], "paid_boundary": null}) };
                }
            } else {
                let (tier, cost) = if provider == "local" {
                    ("local", "local")
                } else if provider == "kilo" {
                    ("no_api_key", "keyless")
                } else if matches!(provider.as_str(), "inferaft" | "dahl") {
                    ("paid", "paid")
                } else {
                    ("free", "unknown")
                };
                let mut synth = Cand {
                    provider: provider.clone(), model, tier: tier.into(),
                    cost_class: cost.into(), prompt_price: None,
                    completion_price: None, context_length: 0,
                    tool_evidence: "unknown".into(), score_hint: 0.0,
                    catalogue_rank: 999, modalities: vec![],
                    reason: "pinned for this session (not in catalogue)".into(),
                    excluded: String::new(),
                };
                if matches!(cost, "local" | "keyless") || consent_for(c, &provider).is_some() {
                    synth.reason = if matches!(cost, "local" | "keyless") {
                        "pinned for this session".into()
                    } else {
                        "pinned, paid consent on file".into()
                    };
                    chain = vec![synth];
                } else {
                    boundary = Some(synth);
                    chain = vec![];
                }
            }
        }
    }
    if chain.is_empty() {
        reason = if boundary.is_some() {
            "no free/keyless/local brain available".into()
        } else {
            "no configured brain available — add a provider key, use the keyless lane, or start a local model".into()
        };
    }
    let sel = chain.first();
    let public = json!({
        "provider": sel.map(|s| s.provider.clone()).unwrap_or_default(),
        "model": sel.map(|s| s.model.clone()).unwrap_or_default(),
        "tier": sel.map(|s| s.tier.clone()).unwrap_or_default(),
        "cost_label": sel.map(|s| s.cost_label()).unwrap_or_default(),
        "cost_class": sel.map(|s| s.cost_class.clone()).unwrap_or_default(),
        "reason": sel.map(|s| s.reason.clone()).unwrap_or(reason),
        "available": sel.is_some(), "lane": lane, "policy": policy,
        "kill_switch": kill,
        "chain": chain.iter().map(|x| x.public()).collect::<Vec<_>>(),
        "paid_boundary": boundary.as_ref().map(|b| b.public()),
    });
    BrainChoiceFull { chain, paid_boundary: boundary, public }
}
pub(crate) fn brain_configured(c: &Cfg) -> bool {
    if kill_switch_on(c).0 {
        return false;
    }
    if matches!(envs("ATLAS_FAKE_BRAIN", "").trim(), "1" | "true") {
        return true;
    }
    // Kilo is keyless in the provider menu, so this is true unless the
    // menu itself changes; kept explicit to mirror brain.configured().
    for (slug, _, requires_key, ..) in PROVIDERS {
        if !requires_key || enabled_keys(c, slug) > 0 {
            return true;
        }
    }
    let (base, model) = local_model(c);
    !base.is_empty() || !model.is_empty()
}

// ---------------------------------------------------------------------
// Voice status / fillers (voice.py shapes; legs run via Python bridge)
// ---------------------------------------------------------------------
const FILLER_PHRASES: [&str; 5] = [
    "One moment.", "Let me check.", "Working on it.",
    "Give me a second.", "Bear with me.",
];
fn has_module(c: &Cfg, name: &str) -> bool {
    let lib = c.root.join(".venv/lib");
    let Ok(entries) = std::fs::read_dir(&lib) else { return false };
    for e in entries.flatten() {
        let sp = e.path().join("site-packages");
        if sp.join(name).exists() || sp.join(format!("{}.py", name)).exists() {
            return true;
        }
    }
    false
}
fn piper_voice_path(c: &Cfg, settings: &Map<String, Value>) -> String {
    let configured = sget(settings, "atlas_piper_voice");
    let configured = configured.trim();
    if !configured.is_empty() {
        if configured.ends_with(".onnx") && FsPath::new(configured).exists() {
            return configured.to_string();
        }
        let named = PathBuf::from(envs("HOME", "/root"))
            .join(".piper_voices").join(format!("{}.onnx", configured));
        if named.exists() {
            return named.to_string_lossy().into_owned();
        }
        return String::new();
    }
    let dir = PathBuf::from(envs("HOME", "/root")).join(".piper_voices");
    if let Ok(entries) = std::fs::read_dir(&dir) {
        let mut paths: Vec<PathBuf> = entries.flatten().map(|e| e.path())
            .filter(|p| p.extension().map(|x| x == "onnx").unwrap_or(false)).collect();
        paths.sort();
        if let Some(p) = paths.first() {
            return p.to_string_lossy().into_owned();
        }
    }
    let _ = c;
    String::new()
}
fn filler_key(text: &str, settings: &Map<String, Value>) -> String {
    let provider = {
        let p = sget(settings, "atlas_voice_provider");
        if p.is_empty() { "auto".to_string() } else { p }
    };
    let chain = match provider.as_str() {
        "nvidia" => "nvidia", "edge" => "edge", "piper" => "piper",
        "kokoro" => "kokoro", "openai" => "openai", "browser" => "",
        _ => "edge>piper",
    };
    let material = [
        text.to_string(),
        provider,
        chain.to_string(),
        sget(settings, "atlas_edge_voice"),
        sget(settings, "atlas_piper_voice"),
        sget(settings, "atlas_kokoro_voice"),
        sget(settings, "atlas_kokoro_blend_voice"),
        sget(settings, "atlas_kokoro_blend_weight"),
        sget(settings, "atlas_tts_voice"),
        sget(settings, "atlas_nvidia_tts_model"),
        sget(settings, "atlas_nvidia_tts_voice"),
        sget(settings, "atlas_voice_speed"),
        sget(settings, "atlas_voice_pitch_hz"),
    ].join("\0");
    // Python defaults provider to "auto" only when unset; settings here
    // always carry defaults, and speed defaults to "1" likewise.
    hex(&sha2::Sha256::digest(material.as_bytes()))[..32].to_string()
}
fn filler_dir(c: &Cfg) -> PathBuf {
    c.data.join("voice/filler")
}
fn filler_disk_lookup(c: &Cfg, key: &str) -> Option<(Vec<u8>, String, String)> {
    let mut paths: Vec<PathBuf> = std::fs::read_dir(filler_dir(c)).ok()?
        .flatten().map(|e| e.path())
        .filter(|p| p.file_name().map(|n| n.to_string_lossy().starts_with(&format!("{}-", key))).unwrap_or(false))
        .collect();
    paths.sort();
    for p in paths {
        let stem = p.file_stem()?.to_string_lossy().into_owned();
        let provider = stem.split_once('-')?.1.to_string();
        let ct = if p.extension().map(|x| x == "wav").unwrap_or(false) {
            "audio/wav"
        } else {
            "audio/mpeg"
        }.to_string();
        if let Ok(data) = std::fs::read(&p) {
            if !data.is_empty() {
                return Some((data, ct, provider));
            }
        }
    }
    None
}
fn filler_status(c: &Cfg, settings: &Map<String, Value>) -> Value {
    let cached = FILLER_PHRASES.iter()
        .filter(|p| filler_disk_lookup(c, &filler_key(p, settings)).is_some())
        .count();
    json!({"cached": cached, "total": FILLER_PHRASES.len(),
           "warming": false, "phrases": FILLER_PHRASES})
}
fn voice_status(c: &Cfg, settings: &Map<String, Value>) -> Value {
    let stt_provider = sget(settings, "atlas_stt_provider");
    let tts_provider = sget(settings, "atlas_voice_provider");
    let whisper = has_module(c, "faster_whisper");
    let edge = has_module(c, "edge_tts");
    let piper_path = piper_voice_path(c, settings);
    let piper = has_module(c, "piper") && !piper_path.is_empty();
    let kokoro = has_module(c, "kokoro_onnx");
    let openai = enabled_keys(c, "openai") > 0;
    let nv = enabled_keys(c, "nvidia") > 0;
    let moonshine = has_module(c, "onnxruntime");
    let stt_chain: Vec<&str> = match stt_provider.as_str() {
        "nvidia" => vec!["nvidia"], "moonshine" => vec!["moonshine"],
        "whisper" => vec!["whisper"], "openai" => vec!["openai"],
        "browser" => vec![], _ => vec!["moonshine", "whisper"],
    };
    let tts_chain: Vec<&str> = match tts_provider.as_str() {
        "nvidia" => vec!["nvidia"], "edge" => vec!["edge"],
        "piper" => vec!["piper"], "kokoro" => vec!["kokoro"],
        "openai" => vec!["openai"], "browser" => vec![],
        _ => vec!["edge", "piper"],
    };
    let stt_avail = |p: &str| match p {
        "nvidia" => nv, "whisper" => whisper,
        "moonshine" => moonshine, "openai" => openai, _ => false,
    };
    let tts_avail = |p: &str| match p {
        "nvidia" => nv, "edge" => edge, "piper" => piper,
        "kokoro" => kokoro, "openai" => openai, _ => false,
    };
    let stt_ready = stt_chain.iter().find(|p| stt_avail(p)).cloned().unwrap_or("");
    let tts_ready = tts_chain.iter().find(|p| tts_avail(p)).cloned().unwrap_or("");
    let model_name = sget(settings, "atlas_whisper_model");
    let moon_size = sget(settings, "atlas_moonshine_model");
    let moon_name = format!("moonshine-{}", moon_size);
    let stt_model = if stt_ready == "nvidia" {
        sget(settings, "atlas_nvidia_stt_model")
    } else if stt_ready == "moonshine" {
        moon_name.clone()
    } else {
        model_name.clone()
    };
    let tts_voice = match tts_ready {
        "nvidia" => {
            let v = sget(settings, "atlas_nvidia_voice");
            if v.is_empty() { sget(settings, "atlas_nvidia_tts_voice") } else { v }
        }
        "kokoro" => sget(settings, "atlas_kokoro_voice"),
        "piper" => FsPath::new(&piper_path).file_stem()
            .map(|s| s.to_string_lossy().into_owned()).unwrap_or_default(),
        "openai" => sget(settings, "atlas_tts_voice"),
        _ => sget(settings, "atlas_edge_voice"),
    };
    let fillers = filler_status(c, settings);
    let whisper_cached = PathBuf::from(envs("HOME", "/root"))
        .join(format!(".cache/huggingface/hub/models--Systran--faster-whisper-{}", model_name))
        .exists();
    let beam: i64 = sget(settings, "atlas_whisper_beam_size").parse().unwrap_or(1);
    let vad: i64 = sget(settings, "atlas_whisper_vad_min_silence_ms").parse().unwrap_or(500);
    json!({
        "configured": !stt_ready.is_empty() || !tts_ready.is_empty(),
        "stt": {"provider": stt_provider, "ready": stt_ready, "chain": stt_chain,
                "model": stt_model, "moonshine_model": moon_size,
                "moonshine_cached": false, "moonshine_warmed": false,
                "whisper_model": model_name,
                "local": matches!(stt_ready, "whisper" | "moonshine"),
                "partial_supported": (whisper || moonshine) && stt_provider != "browser",
                "model_cached": if stt_ready == "moonshine" { false } else { whisper_cached },
                "warmed": false, "warming": false,
                "beam_size": beam.clamp(1, 5),
                "vad_min_silence_ms": vad.clamp(100, 2000),
                "nvidia_configured": nv, "nvidia_down": false,
                "nvidia_model": sget(settings, "atlas_nvidia_stt_model"),
                "fallback": if stt_ready.is_empty() { "browser" } else { "" },
                "guidance": if stt_ready.is_empty() {
                    "add an NVIDIA key in Atlas, install requirements-voice.txt (faster-whisper), or configure an OpenAI key; otherwise browser speech is used"
                } else { "" }},
        "tts": {"provider": tts_provider, "ready": tts_ready, "chain": tts_chain,
                "voice": tts_voice,
                "local": matches!(tts_ready, "piper" | "kokoro"),
                "nvidia_configured": nv, "nvidia_down": false,
                "nvidia_model": sget(settings, "atlas_nvidia_tts_model"),
                "kokoro_auto": false, "kokoro_available": kokoro,
                "filler_cached": fillers["cached"], "filler_total": fillers["total"],
                "fallback": if tts_ready.is_empty() { "browser" } else { "" },
                "guidance": if tts_ready.is_empty() {
                    "add an NVIDIA key in Atlas, install requirements-voice.txt (edge-tts/piper), or configure an OpenAI key; otherwise browser speech is used"
                } else { "" }},
    })
}


// ---- Native voice legs (lane C) ----
// Piper/Edge run their installed CLIs directly (the same entry points
// the Python service imported); OpenAI legs are plain HTTPS via curl
// with the key in stdin config, never argv. Moonshine/Whisper/Kokoro/
// NVIDIA stay on the Python bridge (model runtimes), reported as gaps.
fn voice_speed(settings: &Map<String, Value>) -> f64 {
    sget(settings, "atlas_voice_speed").parse::<f64>()
        .unwrap_or(1.0).clamp(0.5, 2.0)
}
fn voice_pitch_hz(settings: &Map<String, Value>) -> i64 {
    // voice.py _pitch_hz: int(float(...)) truncates, then clamps.
    sget(settings, "atlas_voice_pitch_hz").parse::<f64>()
        .map(|f| f as i64).unwrap_or(0).clamp(-50, 50)
}
fn openai_voice_key(c: &Cfg) -> String {
    let env = envs("OPENAI_API_KEY", "");
    if !env.trim().is_empty() {
        return env.trim().to_string();
    }
    // key_service.server_side_key("openai"): first enabled pool key.
    let path = if !envs("ATLAS_OPENAI_KEYS_FILE", "").is_empty() {
        PathBuf::from(envs("ATLAS_OPENAI_KEYS_FILE", ""))
    } else {
        data_root(c).join("openai_data/keys.txt")
    };
    std::fs::read_to_string(path).unwrap_or_default().lines()
        .map(|l| l.trim())
        .find(|l| !l.is_empty() && !l.starts_with('#') && l.starts_with("sk-"))
        .unwrap_or("")
        .to_string()
}
fn openai_base() -> String {
    let b = envs("ATLAS_OPENAI_BASE", "");
    if b.is_empty() { "https://api.openai.com/v1".into() }
    else { b.trim_end_matches('/').to_string() }
}
fn venv_bin(c: &Cfg, name: &str) -> Option<String> {
    let p = c.root.join(".venv/bin").join(name);
    if crate::native::is_exec(&p) {
        return Some(p.to_string_lossy().into_owned());
    }
    crate::native::which(name).map(|p| p.to_string_lossy().into_owned())
}
/// voice.py _sentences: split on sentence-final punctuation,
/// keeping the terminator (and any closing quote/bracket) attached.
fn piper_sentences(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let mut parts: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut i = 0;
    while i < chars.len() {
        let ch = chars[i];
        cur.push(ch);
        i += 1;
        if matches!(ch, '.' | '!' | '?') {
            while i < chars.len()
                && (matches!(chars[i], '.' | '!' | '?')
                    || matches!(chars[i], '"' | '\'' | ')' | ']'))
            {
                cur.push(chars[i]);
                i += 1;
            }
            if !cur.trim().is_empty() {
                parts.push(cur.trim().to_string());
            }
            cur = String::new();
        }
    }
    if !cur.trim().is_empty() {
        parts.push(cur.trim().to_string());
    }
    if parts.is_empty() {
        vec![text.to_string()]
    } else {
        parts
    }
}

/// voice.py _trim_piper_pcm: trim excess edge silence (threshold
/// 260, keep 25ms lead / 45ms tail) and fade 5ms at both ends so
/// sentence joins do not click.
fn trim_piper_pcm(pcm: &[u8], sample_rate: i64) -> Vec<u8> {
    let mut samples: Vec<i16> = pcm
        .chunks_exact(2)
        .map(|b| i16::from_le_bytes([b[0], b[1]]))
        .collect();
    if samples.is_empty() {
        return Vec::new();
    }
    let threshold: i32 = 260;
    let first = samples
        .iter()
        .position(|v| (*v as i32).abs() > threshold)
        .unwrap_or(0);
    let last = samples
        .iter()
        .rposition(|v| (*v as i32).abs() > threshold)
        .unwrap_or(samples.len() - 1);
    let lead = (sample_rate as f64 * 0.025) as usize;
    let tail = (sample_rate as f64 * 0.045) as usize;
    let start = first.saturating_sub(lead);
    let end = (last + tail + 1).min(samples.len());
    samples = samples[start..end].to_vec();
    let fade = (samples.len() / 2).min((sample_rate as f64 * 0.005) as usize);
    let n = samples.len();
    for i in 0..fade {
        let gain = i as f64 / fade.max(1) as f64;
        samples[i] = (samples[i] as f64 * gain) as i16;
        samples[n - 1 - i] = (samples[n - 1 - i] as f64 * gain) as i16;
    }
    samples.iter().flat_map(|v| v.to_le_bytes()).collect()
}

/// Split a Piper CLI WAV into (sample_rate, mono int16 PCM).
fn wav_pcm(wav: &[u8]) -> Option<(i64, Vec<u8>)> {
    if wav.len() < 44 || &wav[0..4] != b"RIFF" || &wav[8..12] != b"WAVE" {
        return None;
    }
    let mut rate: i64 = 0;
    let mut pos = 12usize;
    while pos + 8 <= wav.len() {
        let id = &wav[pos..pos + 4];
        let size = u32::from_le_bytes(
            wav[pos + 4..pos + 8].try_into().ok()?) as usize;
        let body = pos + 8;
        if id == b"fmt " && body + 16 <= wav.len() {
            rate = u32::from_le_bytes(
                wav[body + 4..body + 8].try_into().ok()?) as i64;
        } else if id == b"data" {
            let end = (body + size).min(wav.len());
            if rate > 0 {
                return Some((rate, wav[body..end].to_vec()));
            }
        }
        pos = body + size + (size % 2);
    }
    None
}

fn build_wav(sample_rate: i64, pcm: &[u8]) -> Vec<u8> {
    let mut out: Vec<u8> = Vec::with_capacity(44 + pcm.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&(36 + pcm.len() as u32).to_le_bytes());
    out.extend_from_slice(b"WAVEfmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&1u16.to_le_bytes());
    out.extend_from_slice(&(sample_rate as u32).to_le_bytes());
    out.extend_from_slice(&((sample_rate * 2) as u32).to_le_bytes());
    out.extend_from_slice(&2u16.to_le_bytes());
    out.extend_from_slice(&16u16.to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&(pcm.len() as u32).to_le_bytes());
    out.extend_from_slice(pcm);
    out
}

// voice.py _piper_cache: 48-entry FIFO (hits do not reorder),
// keyed by (stripped text, voice path, speed rounded to 3dp).
// The synthesis lock mirrors _piper_lock serialising Piper work.
type PiperCacheKey = (String, String, i64);
fn piper_cache() -> &'static std::sync::Mutex<(
    std::collections::HashMap<PiperCacheKey, Vec<u8>>,
    Vec<PiperCacheKey>,
)> {
    static CACHE: std::sync::OnceLock<std::sync::Mutex<(
        std::collections::HashMap<PiperCacheKey, Vec<u8>>,
        Vec<PiperCacheKey>,
    )>> = std::sync::OnceLock::new();
    CACHE.get_or_init(|| {
        std::sync::Mutex::new((std::collections::HashMap::new(), Vec::new()))
    })
}
fn piper_synth_lock() -> &'static std::sync::Mutex<()> {
    static LOCK: std::sync::OnceLock<std::sync::Mutex<()>> =
        std::sync::OnceLock::new();
    LOCK.get_or_init(|| std::sync::Mutex::new(()))
}

fn tts_piper_native(c: &Cfg, settings: &Map<String, Value>, text: &str,
                    speed: f64) -> Result<Vec<u8>, String> {
    let voice_path = piper_voice_path(c, settings);
    if voice_path.is_empty() {
        return Err("piper voice not installed".into());
    }
    let bin = venv_bin(c, "piper").ok_or("piper not installed")?;
    let cache_key: PiperCacheKey = (
        text.trim().to_string(),
        voice_path.clone(),
        (speed * 1000.0).round() as i64,
    );
    let _guard = piper_synth_lock().lock().unwrap();
    if let Ok(cache) = piper_cache().lock() {
        if let Some(audio) = cache.0.get(&cache_key) {
            return Ok(audio.clone());
        }
    }
    // Conversational prosody (voice.py SynthesisConfig): slightly
    // brisker than stock, less pitch/duration noise, headroom
    // below clipping. Sentence by sentence with trimmed edges and
    // a 90ms breath between, exactly as _tts_piper_sync joins them.
    // ONNX thread bounding is library-only in Python; the CLI leg
    // caps OpenMP threads to the same 2 as the closest equivalent.
    let length_scale = 0.94 / speed.max(0.5);
    let sentences = piper_sentences(text);
    let mut sample_rate: i64 = 0;
    let mut pcm: Vec<u8> = Vec::new();
    for (index, sentence) in sentences.iter().enumerate() {
        // -f - is load-bearing: without it this piper CLI plays
        // the audio / writes ./output.wav and stdout stays empty.
        let argv = vec![bin.clone(), "-m".into(), voice_path.clone(),
            "-f".into(), "-".into(),
            "--length-scale".into(), format!("{length_scale}"),
            "--noise-scale".into(), "0.58".into(),
            "--noise-w-scale".into(), "0.72".into(),
            "--volume".into(), "0.92".into(),
            "--sentence-silence".into(), "0".into()];
        let out = crate::native::run_cmd(&argv, None, 60,
            32 * 1024 * 1024,
            &[("OMP_NUM_THREADS", "2")],
            Some(sentence.as_bytes()))?;
        if out.rc != 0 || out.out.is_empty() {
            return Err(format!("piper exit {}: {}", out.rc,
                String::from_utf8_lossy(&out.err).trim()
                    .chars().take(200).collect::<String>()));
        }
        let (rate, raw) = wav_pcm(&out.out)
            .ok_or("piper returned no WAV audio")?;
        sample_rate = rate;
        pcm.extend_from_slice(&trim_piper_pcm(&raw, rate));
        if index + 1 < sentences.len() {
            pcm.extend(std::iter::repeat(0u8)
                .take((rate as f64 * 0.09) as usize * 2));
        }
    }
    if sample_rate <= 0 || pcm.is_empty() {
        return Err("piper returned no audio".into());
    }
    let audio = build_wav(sample_rate, &pcm);
    if let Ok(mut cache) = piper_cache().lock() {
        cache.0.insert(cache_key.clone(), audio.clone());
        cache.1.push(cache_key);
        while cache.1.len() > 48 {
            let evicted = cache.1.remove(0);
            cache.0.remove(&evicted);
        }
    }
    Ok(audio)
}
fn tts_edge_native(c: &Cfg, settings: &Map<String, Value>, text: &str,
                   speed: f64) -> Result<Vec<u8>, String> {
    let bin = venv_bin(c, "edge-tts").ok_or("edge-tts not installed")?;
    let voice = {
        let v = sget(settings, "atlas_edge_voice");
        if v.is_empty() { "en-GB-RyanNeural".into() } else { v }
    };
    let pct = ((speed - 1.0) * 100.0).round() as i64;
    let rate = if pct >= 0 { format!("+{pct}%") } else { format!("{pct}%") };
    let pitch_hz = voice_pitch_hz(settings);
    let pitch = if pitch_hz >= 0 {
        format!("+{pitch_hz}Hz")
    } else {
        format!("{pitch_hz}Hz")
    };
    // Text via temp file (-f): no argv length/escaping surprises.
    let tmp = std::env::temp_dir().join(format!(
        "atlas-edge-{}-{}.txt", std::process::id(), now()));
    std::fs::write(&tmp, text).map_err(|e| e.to_string())?;
    // Equals form is load-bearing: argparse reads a space-separated
    // negative value ("--pitch -8Hz", every British preset) as a
    // new option and exits 2. Same for a negative rate.
    let argv = vec![bin, "-f".into(), tmp.to_string_lossy().into_owned(),
        "-v".into(), voice, format!("--rate={rate}"),
        format!("--pitch={pitch}")];
    let res = crate::native::run_cmd(&argv, None, 30, 32 * 1024 * 1024,
        &[], None);
    let _ = std::fs::remove_file(&tmp);
    let out = res?;
    if out.rc != 0 || out.out.is_empty() {
        return Err(format!("edge-tts exit {}: {}", out.rc,
            String::from_utf8_lossy(&out.err).trim()
                .chars().take(200).collect::<String>()));
    }
    Ok(out.out)
}
fn tts_openai_native(c: &Cfg, settings: &Map<String, Value>, text: &str,
                     speed: f64) -> Result<Vec<u8>, String> {
    let key = openai_voice_key(c);
    if key.is_empty() {
        return Err("no OpenAI key configured for voice".into());
    }
    let model = {
        let m = sget(settings, "atlas_tts_model");
        if m.is_empty() { "gpt-4o-mini-tts".into() } else { m }
    };
    let voice = {
        let v = sget(settings, "atlas_tts_voice");
        if v.is_empty() { "alloy".into() } else { v }
    };
    let body = serde_json::to_vec(&json!({"model": model, "voice": voice,
        "input": text, "response_format": "mp3", "speed": speed}))
        .unwrap_or_default();
    let (status, _h, raw) = crate::native::http_request(
        "POST", &format!("{}/audio/speech", openai_base()),
        &[("Authorization".into(), format!("Bearer {key}")),
          ("Content-Type".into(), "application/json".into())],
        Some(&body), 60, 32 * 1024 * 1024)
        .map_err(|e| format!("tts request failed: {e}"))?;
    if status >= 400 {
        return Err(format!("tts upstream returned {status}"));
    }
    if raw.is_empty() {
        return Err("tts upstream returned no audio".into());
    }
    Ok(raw)
}
/// Native TTS chain. Returns None when the configured chain needs a
/// Python-only leg (nvidia/kokoro pin) so the caller uses the bridge;
/// Some(Err((code,msg))) mirrors VoiceNotConfigured=501 /
/// VoiceUpstreamError=502.
fn tts_native(c: &Cfg, settings: &Map<String, Value>, text: &str)
    -> Option<Result<(Vec<u8>, String, String, i64), (u16, String)>> {
    let text: String = text.trim().chars().take(4000).collect();
    if text.is_empty() {
        return Some(Err((502, "empty text".into())));
    }
    let provider = {
        let p = sget(settings, "atlas_voice_provider");
        if p.is_empty() { "auto".into() } else { p }
    };
    let chain: Vec<&str> = match provider.as_str() {
        "edge" => vec!["edge"], "piper" => vec!["piper"],
        "openai" => vec!["openai"], "browser" => vec![],
        "nvidia" | "kokoro" => return None,
        _ => vec!["edge", "piper"],
    };
    let speed = voice_speed(settings);
    let started = std::time::Instant::now();
    let mut errors: Vec<String> = Vec::new();
    let mut attempted = false;
    for leg in chain {
        let configured = match leg {
            "piper" => !piper_voice_path(c, settings).is_empty()
                && venv_bin(c, "piper").is_some(),
            "edge" => venv_bin(c, "edge-tts").is_some(),
            "openai" => !openai_voice_key(c).is_empty(),
            _ => false,
        };
        if !configured {
            errors.push(match leg {
                "piper" => "piper voice not installed".into(),
                "edge" => "edge-tts not installed".into(),
                _ => "no OpenAI key configured for voice".into(),
            });
            continue;
        }
        attempted = true;
        let res = match leg {
            "piper" => tts_piper_native(c, settings, &text, speed),
            "edge" => tts_edge_native(c, settings, &text, speed),
            _ => tts_openai_native(c, settings, &text, speed),
        };
        match res {
            Ok(audio) => {
                let ct = if leg == "piper" { "audio/wav" } else { "audio/mpeg" };
                return Some(Ok((audio, ct.into(), leg.into(),
                    started.elapsed().as_millis() as i64)));
            }
            Err(e) => errors.push(format!("{leg}: {e}")),
        }
    }
    if attempted {
        Some(Err((502, format!("server tts failed ({})", errors.join("; ")))))
    } else {
        Some(Err((501, format!("server tts not configured ({})",
            errors.join("; ")))))
    }
}
fn filler_store_native(c: &Cfg, key: &str, audio: &[u8],
                       content_type: &str, provider: &str) {
    let dir = filler_dir(c);
    if std::fs::create_dir_all(&dir).is_err() { return; }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(&dir,
            std::fs::Permissions::from_mode(0o700));
    }
    let ext = if content_type == "audio/wav" { "wav" } else { "mp3" };
    let target = dir.join(format!("{key}-{provider}.{ext}"));
    let tmp = dir.join(format!("{key}-{provider}.{ext}.tmp"));
    if std::fs::write(&tmp, audio).is_ok() {
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&tmp,
                std::fs::Permissions::from_mode(0o600));
        }
        let _ = std::fs::rename(&tmp, &target);
    }
}
fn transcribe_openai_native(c: &Cfg, settings: &Map<String, Value>,
                            audio: &[u8], filename: &str, mime: &str)
    -> Result<Value, (u16, String)> {
    let key = openai_voice_key(c);
    if key.is_empty() {
        return Err((501, "no OpenAI key configured for voice".into()));
    }
    let model = {
        let m = sget(settings, "atlas_stt_model");
        if m.is_empty() { "whisper-1".into() } else { m }
    };
    // Multipart body built directly; key rides curl stdin config.
    let boundary = format!("atlas{}", uid());
    let mut body: Vec<u8> = Vec::new();
    let field = |body: &mut Vec<u8>, name: &str, value: &str| {
        body.extend_from_slice(format!(
            "--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n")
            .as_bytes());
    };
    field(&mut body, "model", &model);
    field(&mut body, "response_format", "json");
    let fname = if filename.is_empty() { "audio.webm" } else { filename };
    let ctype = if mime.is_empty() { "audio/webm" } else { mime };
    body.extend_from_slice(format!(
        "--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{}\"\r\nContent-Type: {}\r\n\r\n",
        fname.replace('"', ""), ctype).as_bytes());
    body.extend_from_slice(audio);
    body.extend_from_slice(format!("\r\n--{boundary}--\r\n").as_bytes());
    let (status, _h, raw) = crate::native::http_request(
        "POST", &format!("{}/audio/transcriptions", openai_base()),
        &[("Authorization".into(), format!("Bearer {key}")),
          ("Content-Type".into(),
           format!("multipart/form-data; boundary={boundary}"))],
        Some(&body), 60, 4 * 1024 * 1024)
        .map_err(|e| (502u16, format!("transcription request failed: {e}")))?;
    if status >= 400 {
        return Err((502,
            format!("transcription upstream returned {status}")));
    }
    let data: Value = serde_json::from_slice(&raw)
        .map_err(|_| (502u16,
            "transcription upstream returned bad JSON".to_string()))?;
    Ok(json!({"text": data["text"].as_str().unwrap_or("").trim(),
        "provider": "openai", "model": model}))
}
// Python bridge: existing voice service (Rust sidecar + Python fallback
// inside it) and, for config/provider undo, the tool executor.
const PY_BRIDGE: &str = r#"
import sys, json, base64, asyncio
_real_out = sys.stdout
sys.stdout = sys.stderr
def handle(req):
    op = req.get("op")
    try:
        if op in ("transcribe", "tts", "warm", "filler"):
            from dashboard.api.services.atlas import voice as v
            if op == "transcribe":
                r = asyncio.run(v.transcribe(
                    base64.b64decode(req["audio_b64"]), req.get("filename") or "audio.webm",
                    req.get("mime_type") or "audio/webm",
                    partial=bool(req.get("partial")),
                    audio_format=req.get("audio_format") or "auto"))
                return {"ok": True, "result": r}
            if op == "tts":
                audio, ct, provider, latency = asyncio.run(
                    v.tts(req.get("text") or "", req.get("overrides") or None))
                return {"ok": True, "audio_b64": base64.b64encode(audio).decode(),
                        "content_type": ct, "provider": provider, "latency_ms": latency}
            if op == "filler":
                audio, ct, provider, hit = asyncio.run(v.filler_audio(int(req["index"])))
                return {"ok": True, "audio_b64": base64.b64encode(audio).decode(),
                        "content_type": ct, "provider": provider, "cache_hit": hit}
            stt = v.warmup(force=bool(req.get("force")))
            asyncio.run(v._warm_fillers())
            return {"ok": True, "result": {"stt": stt, "filler": v.filler_status()}}
        if op == "undo_tool":
            from dashboard.api.services.atlas import tools as t
            async def _allow(_payload):
                return "allow"
            ctx = t.ToolContext(session_id="", owner="",
                                permission_mode="approve_for_me", approve=_allow)
            r = asyncio.run(t.execute(ctx, "atlas_undo_apply",
                                      {"undo_id": req.get("undo_id") or ""}))
            return {"ok": True, "result": r}
        return {"ok": False, "error_kind": "upstream", "error": "unknown op"}
    except Exception as exc:
        kind = "not_configured" if type(exc).__name__ == "VoiceNotConfigured" else "upstream"
        return {"ok": False, "error_kind": kind, "error": str(exc)[:1000]}
for _line in sys.stdin:
    if not _line.strip():
        continue
    try:
        _req = json.loads(_line)
    except Exception:
        continue
    _out = handle(_req)
    _real_out.write(json.dumps(_out) + "\n")
    _real_out.flush()
"#;
// One persistent bridge process: Moonshine/Piper models stay loaded
// exactly as in the Python dashboard, instead of reloading per call.
// Requests serialise on the mutex (voice legs are single-utterance
// anyway); a dead/timed-out bridge is killed and respawned next call.
struct Bridge {
    child: std::process::Child,
    stdin: std::process::ChildStdin,
    lines: std::sync::mpsc::Receiver<String>,
}
static BRIDGE: Mutex<Option<Bridge>> = Mutex::new(None);
fn spawn_bridge(c: &Cfg) -> Result<Bridge, (u16, String)> {
    use std::io::{BufRead, BufReader};
    let python = {
        let env_py = envs("ATLAS_DASHBOARD_PYTHON", "");
        if !env_py.is_empty() {
            env_py
        } else if c.root.join(".venv/bin/python").exists() {
            c.root.join(".venv/bin/python").to_string_lossy().into_owned()
        } else {
            "python3".to_string()
        }
    };
    let mut child = std::process::Command::new(&python)
        .arg("-c").arg(PY_BRIDGE)
        .current_dir(&c.root)
        .env("DASHBOARD_DATA_DIR", &c.data)
        .env("DASHBOARD_DB", &c.db)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null())
        .spawn()
        .map_err(|e| (501u16, format!("voice service unavailable: {}", e)))?;
    let stdin = child.stdin.take().unwrap();
    let stdout = child.stdout.take().unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines() {
            match line {
                Ok(l) => { if tx.send(l).is_err() { break; } }
                Err(_) => break,
            }
        }
    });
    Ok(Bridge { child, stdin, lines: rx })
}
fn py_bridge(c: Cfg, req: Value, timeout_s: u64) -> Result<Value, (u16, String)> {
    use std::io::Write;
    let mut guard = BRIDGE.lock().unwrap();
    if guard.is_none() {
        *guard = Some(spawn_bridge(&c)?);
    }
    let bridge = guard.as_mut().unwrap();
    let fail = |guard: &mut Option<Bridge>, code: u16, msg: String| {
        if let Some(mut b) = guard.take() {
            let _ = b.child.kill();
        }
        Err((code, msg))
    };
    if bridge.stdin.write_all(format!("{}\n", req).as_bytes()).is_err()
        || bridge.stdin.flush().is_err()
    {
        return fail(&mut guard, 502, "voice service unavailable".into());
    }
    let line = match bridge.lines.recv_timeout(std::time::Duration::from_secs(timeout_s)) {
        Ok(l) => l,
        Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {
            return fail(&mut guard, 502, "voice service timed out".into());
        }
        Err(_) => return fail(&mut guard, 502, "voice service exited".into()),
    };
    let v: Value = serde_json::from_str(&line)
        .map_err(|_| (502u16, "voice service returned no result".to_string()))?;
    if v["ok"].as_bool() == Some(true) {
        Ok(v)
    } else if v["error_kind"].as_str() == Some("not_configured") {
        Err((501, v["error"].as_str().unwrap_or("voice not configured").to_string()))
    } else {
        Err((502, v["error"].as_str().unwrap_or("voice upstream error").to_string()))
    }
}
fn voice_fallback(code: u16, error: &str) -> Response {
    (StatusCode::from_u16(code).unwrap(),
     Json(json!({"fallback": "browser", "error": error}))).into_response()
}
async fn bridge_async(c: Cfg, req: Value, timeout_s: u64) -> Result<Value, (u16, String)> {
    tokio::task::spawn_blocking(move || py_bridge(c, req, timeout_s)).await
        .map_err(|_| (502u16, "voice service task failed".to_string()))?
}

// Upload parsing (routers/chat_pkg/atlas.py _read_audio_upload)
const MAX_AUDIO_BYTES: usize = 25 * 1024 * 1024;
fn parse_multipart(body: &[u8], content_type: &str) -> Result<(Vec<u8>, String, String), String> {
    let boundary = content_type.split(';')
        .filter_map(|p| p.trim().strip_prefix("boundary="))
        .next().map(|b| b.trim().trim_matches('"').to_string())
        .ok_or("multipart boundary missing")?;
    let delimiter = format!("--{}", boundary).into_bytes();
    let mut best: Option<(Vec<u8>, String, String)> = None;
    let mut start = 0usize;
    let mut parts: Vec<&[u8]> = Vec::new();
    while let Some(pos) = find_subslice(&body[start..], &delimiter) {
        parts.push(&body[start..start + pos]);
        start += pos + delimiter.len();
    }
    parts.push(&body[start..]);
    for part in parts {
        let mut part = part;
        if part.is_empty() || part == b"--" || part == b"--\r\n" || part == b"\r\n" {
            continue;
        }
        if part.starts_with(b"\r\n") { part = &part[2..]; }
        if part.ends_with(b"\r\n") { part = &part[..part.len() - 2]; }
        if part.ends_with(b"--") {
            part = &part[..part.len() - 2];
            if part.ends_with(b"\r\n") { part = &part[..part.len() - 2]; }
        }
        let Some(sep) = find_subslice(part, b"\r\n\r\n") else { continue };
        let headers = String::from_utf8_lossy(&part[..sep]).to_lowercase();
        let name = header_param(&headers, "name=\"");
        if name.as_deref() != Some("file") && name.as_deref() != Some("audio") {
            continue;
        }
        let filename = header_param(&headers, "filename=\"").unwrap_or_default();
        let filename = filename.replace('\\', "/").rsplit('/').next().unwrap_or("")
            .chars().take(100).collect::<String>();
        let filename = if filename.is_empty() { "audio.webm".to_string() } else { filename };
        let part_type = headers.lines()
            .find_map(|l| l.strip_prefix("content-type:"))
            .map(|t| t.trim().to_string())
            .unwrap_or_else(|| "audio/webm".to_string());
        best = Some((part[sep + 4..].to_vec(), filename, part_type));
    }
    best.ok_or_else(|| "no audio file part (expected field 'file')".to_string())
}
fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}
fn header_param(headers: &str, prefix: &str) -> Option<String> {
    let i = headers.find(prefix)? + prefix.len();
    let rest = &headers[i..];
    let end = rest.find('"')?;
    Some(rest[..end].to_string())
}
fn read_audio_upload(h: &HeaderMap, body: &Bytes)
    -> Result<(Vec<u8>, String, String, String), Response>
{
    if body.len() > MAX_AUDIO_BYTES + 1024 * 1024 {
        return Err(err(413, "audio upload too large"));
    }
    let ct = h.get(header::CONTENT_TYPE).and_then(|v| v.to_str().ok()).unwrap_or("").to_string();
    let mut audio_format = "auto".to_string();
    let parsed = if ct.starts_with("multipart/form-data") {
        parse_multipart(body, &ct)
    } else if ct.starts_with("audio/") || ct.starts_with("application/x-pcm16") {
        if ct.contains("pcm") || ct.contains("L16") {
            audio_format = "pcm16".into();
        }
        Ok((body.to_vec(), "audio.webm".to_string(), ct.clone()))
    } else if ct.starts_with("application/json") {
        let payload: Value = serde_json::from_slice(if body.is_empty() { b"{}" } else { body })
            .map_err(|_| err(400, "invalid JSON audio upload"))?;
        let b64 = payload["audio_base64"].as_str().unwrap_or("");
        let audio = STANDARD.decode(b64)
            .map_err(|_| err(400, "invalid audio_base64"))?;
        if audio.is_empty() {
            return Err(err(400, "empty audio_base64"));
        }
        let fmt = payload["format"].as_str()
            .or_else(|| payload["audio_format"].as_str()).unwrap_or("auto");
        if fmt == "pcm16" {
            audio_format = "pcm16".into();
        }
        Ok((audio,
            payload["filename"].as_str().unwrap_or("audio.webm").chars().take(120).collect(),
            payload["mime_type"].as_str().unwrap_or("audio/webm").chars().take(80).collect()))
    } else {
        Err("expected multipart or JSON base64 audio upload".to_string())
    };
    match parsed {
        Ok((audio, filename, part_type)) => Ok((audio, filename, part_type, audio_format)),
        Err(e) => Err(err(400, &e)),
    }
}

// ---------------------------------------------------------------------
// Handlers
// ---------------------------------------------------------------------
fn authed(app: &App, h: &HeaderMap, ci: ConnectInfo<SocketAddr>, route: &str, limit: i64)
    -> Result<String, Response>
{
    let ip = client_ip(h, &peer(ci));
    require(app, h, &ip)?;
    rate(app, &ip, route, limit)?;
    Ok(ip)
}
fn authed_csrf(app: &App, h: &HeaderMap, ci: ConnectInfo<SocketAddr>, route: &str, limit: i64)
    -> Result<String, Response>
{
    let ip = authed(app, h, ci, route, limit)?;
    require_csrf(app, h)?;
    Ok(ip)
}

async fn brain_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, uri: Uri) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_brain", 60) { return r; }
    let q = query(&uri);
    let lane = q.get("lane").cloned().unwrap_or_else(|| "planner".into());
    if lane != "voice" && lane != "planner" {
        return err(400, "lane must be voice or planner");
    }
    let pin = q.get("model").cloned().unwrap_or_default().trim().to_string();
    if !pin.is_empty() && parse_pin(&pin).is_none() {
        return err(400, "model must be '' or 'provider/model-id'");
    }
    let cfg = app.cfg.clone();
    let choice = tokio::task::spawn_blocking(move || brain_choose(&cfg, &lane, &pin)).await
        .unwrap_or_else(|_| json!({"available": false, "chain": [], "paid_boundary": null}));
    Json(choice).into_response()
}

async fn status_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_status", 60) { return r; }
    let c = &app.cfg;
    let (kill, forced) = kill_switch_on(c);
    let settings = get_settings(c);
    let mut voice = voice_status(c, &settings);
    if let Some(obj) = voice.as_object_mut() {
        obj.insert("provider".into(), json!(sget(&settings, "atlas_voice_provider")));
        obj.insert("stt_model".into(), json!(sget(&settings, "atlas_stt_model")));
        obj.insert("tts_model".into(), json!(sget(&settings, "atlas_tts_model")));
        obj.insert("tts_voice".into(), json!(sget(&settings, "atlas_tts_voice")));
    }
    let vault_path = sget(&settings, "atlas_vault_path");
    Json(json!({
        "configured": brain_configured(c),
        "kill_switch": kill,
        "kill_switch_env_forced": forced,
        "policy": sget(&settings, "atlas_brain_policy"),
        "settings": settings,
        "voice": voice,
        "vault": {"configured": !vault_path.is_empty()
                      && FsPath::new(&vault_path).is_dir(),
                  "path": vault_path,
                  "inbox": sget(&settings, "atlas_vault_inbox")},
        "memory_count": memory_list(c, 500).len(),
        "undo_count": undo_list(c, 100).iter()
            .filter(|u| u["applied_at"].as_i64().unwrap_or(0) == 0).count(),
        "usage_today": usage_today(c),
        "paid_consents": consent_list(c),
    })).into_response()
}

async fn settings_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    let ip = match authed_csrf(&app, &h, ci, "atlas_settings", 20) { Ok(v) => v, Err(r) => return r };
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    let Some(values) = b["values"].as_object() else {
        return err(422, "values must be an object");
    };
    match set_settings(&app.cfg, values) {
        Ok(settings) => {
            let mut keys: Vec<&String> = values.keys().collect();
            keys.sort();
            audit(&app.cfg, "atlas_settings_changed", "", &ip,
                  &format!("keys={}", keys.iter().map(|k| k.as_str()).collect::<Vec<_>>().join("+")));
            Json(json!({"settings": settings})).into_response()
        }
        Err(e) => err(400, &e),
    }
}

async fn kill_switch_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    let ip = match authed_csrf(&app, &h, ci, "atlas_kill_switch", 20) { Ok(v) => v, Err(r) => return r };
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    let Some(enabled) = b["enabled"].as_bool() else {
        return err(422, "enabled must be a boolean");
    };
    let mut values = Map::new();
    values.insert("atlas_kill_switch".into(), json!(if enabled { "true" } else { "false" }));
    if let Err(e) = set_settings(&app.cfg, &values) {
        return err(400, &e);
    }
    let (on, forced) = kill_switch_on(&app.cfg);
    audit(&app.cfg, "atlas_kill_switch", "", &ip, &format!("enabled={}", enabled));
    Json(json!({"kill_switch": on, "env_forced": forced})).into_response()
}

async fn memory_list_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, uri: Uri) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_memory", 60) { return r; }
    let q = query(&uri);
    let limit = match qlimit(&q, 100) { Ok(v) => v, Err(r) => return r };
    let search = q.get("q").cloned().unwrap_or_default();
    let rows = if search.trim().is_empty() {
        memory_list(&app.cfg, limit)
    } else {
        memory_search(&app.cfg, &search, limit)
    };
    Json(json!({"memories": rows})).into_response()
}

async fn memory_create_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_memory_create", 30) { return r; }
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    let Some(text) = b["text"].as_str() else { return err(422, "text is required") };
    if text.chars().count() > 2000 {
        return err(422, "text exceeds 2000 characters");
    }
    match memory_add(&app.cfg, text,
        b["kind"].as_str().unwrap_or("fact"),
        b["scope"].as_str().unwrap_or("global"),
        "user_explicit",
        1.0,
        b["pinned"].as_bool().unwrap_or(false),
        b["local_only"].as_bool().unwrap_or(false)) {
        Ok(row) => Json(json!({"memory": row})).into_response(),
        Err(e) => err(400, &e),
    }
}

async fn memory_patch_h(State(app): State<App>, Path(mid): Path<String>, h: HeaderMap,
                        ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_memory_patch", 30) { return r; }
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    if let Some(t) = b["text"].as_str() {
        if t.chars().count() > 2000 {
            return err(422, "text exceeds 2000 characters");
        }
    }
    match memory_update(&app.cfg, &mid, b["text"].as_str(), b["kind"].as_str(),
                        b["pinned"].as_bool(), b["local_only"].as_bool()) {
        Ok(Some(row)) => Json(json!({"memory": row})).into_response(),
        Ok(None) => err(404, "unknown memory"),
        Err(e) => err(400, &e),
    }
}

async fn memory_delete_h(State(app): State<App>, Path(mid): Path<String>, h: HeaderMap,
                         ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_memory_delete", 30) { return r; }
    match memory_forget(&app.cfg, &mid) {
        Some(deleted) => Json(json!({"ok": true, "forgotten": deleted})).into_response(),
        None => err(404, "unknown memory"),
    }
}

async fn audit_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, uri: Uri) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_audit", 60) { return r; }
    let limit = match qlimit(&query(&uri), 50) { Ok(v) => v, Err(r) => return r };
    Json(json!({"actions": audit_list(&app.cfg, limit)})).into_response()
}

async fn undo_list_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, uri: Uri) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_undo", 60) { return r; }
    let limit = match qlimit(&query(&uri), 20) { Ok(v) => v, Err(r) => return r };
    Json(json!({"undo": undo_list(&app.cfg, limit)})).into_response()
}

pub(crate) fn undo_apply_native(c: &Cfg, entry: &Value) -> Result<(), String> {
    let kind = entry["kind"].as_str().unwrap_or("");
    let payload = &entry["payload"];
    match kind {
        "appearance" => {
            let before = payload["before"].as_object().cloned().unwrap_or_default();
            let mut cur = match appearance_read(c) {
                Value::Object(m) => m,
                _ => Map::new(),
            };
            for (k, v) in before {
                if cur.contains_key(&k) {
                    cur.insert(k, v);
                }
            }
            let saved = Value::Object(cur);
            conn(c).execute(
                "INSERT INTO appearance_state(id,appearance,updated_at) VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET appearance=excluded.appearance,updated_at=excluded.updated_at",
                params![saved.to_string(), now()]).map_err(|e| e.to_string())?;
            Ok(())
        }
        "memory_add" => {
            memory_forget(c, payload["memory_id"].as_str().unwrap_or(""));
            Ok(())
        }
        "memory_forget" => memory_restore(c, &payload["row"]).map(|_| ()),
        "memory_edit" => {
            let after = payload["after_id"].as_str().unwrap_or("");
            if !after.is_empty() {
                memory_forget(c, after);
            }
            memory_restore(c, &payload["before"]).map(|_| ())
        }
        "session_title" | "session_folder" | "session_mode" | "brain_pin" => {
            let field = match kind {
                "session_title" => "title", "session_folder" => "cwd",
                "session_mode" => "permission_mode", _ => "model",
            };
            conn(c).execute(
                &format!("UPDATE chat_session SET {} = ?, updated_at = ? WHERE id = ?", field),
                params![payload["before"].as_str().unwrap_or(""), now(),
                        payload["session_id"].as_str().unwrap_or("")])
                .map_err(|e| e.to_string())?;
            Ok(())
        }
        "vault" => {
            let settings = get_settings(c);
            let root = sget(&settings, "atlas_vault_path");
            if root.is_empty() || !FsPath::new(&root).is_dir() {
                return Err("vault no longer configured".into());
            }
            let rel = payload["path"].as_str().unwrap_or("");
            if rel.is_empty() || rel.split('/').any(|p| p == "..") || rel.starts_with('/') {
                return Err("invalid vault path".into());
            }
            let target = FsPath::new(&root).join(rel);
            if payload["created"].as_bool() == Some(true) {
                let _ = std::fs::remove_file(&target);
            } else if target.is_file() {
                let text = std::fs::read_to_string(&target).map_err(|e| e.to_string())?;
                let appended = payload["appended"].as_str().unwrap_or("");
                if !appended.is_empty() && text.ends_with(appended) {
                    std::fs::write(&target, &text[..text.len() - appended.len()])
                        .map_err(|e| e.to_string())?;
                }
            }
            Ok(())
        }
        other => Err(format!("undo kind {:?} is not reversible", other)),
    }
}

async fn undo_apply_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_undo_apply", 30) { return r; }
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    let undo_id = b["undo_id"].as_str().unwrap_or("").to_string();
    let Some(entry) = undo_peek(&app.cfg, &undo_id) else {
        let aid = audit_begin(&app.cfg, "atlas.undo.apply", 1, &json!({"undo_id": undo_id}));
        audit_finish(&app.cfg, &aid, "error", "user",
                     &json!({"ok": false, "error": "nothing to undo"}).to_string(), "");
        return err(400, "nothing to undo");
    };
    let kind = entry["kind"].as_str().unwrap_or("").to_string();
    // config/provider undo touches .env / provider switching owned by
    // other lanes: run it through the Python tool executor (which
    // audits) rather than reimplementing those writers here.
    if kind == "config" || kind == "provider" {
        return match bridge_async(app.cfg.clone(),
            json!({"op": "undo_tool", "undo_id": undo_id}), 120).await {
            Ok(v) => {
                let result = v["result"].clone();
                if result["ok"].as_bool() == Some(true) {
                    Json(result).into_response()
                } else {
                    err(400, result["error"].as_str().unwrap_or("undo failed"))
                }
            }
            Err((code, e)) => err(code, &e),
        };
    }
    // Tier-1 tool gate: kill switch blocks mutating tools (tools.py).
    let aid = audit_begin(&app.cfg, "atlas.undo.apply", 1, &json!({"undo_id": undo_id}));
    if kill_switch_on(&app.cfg).0 {
        let msg = "operator kill switch is on — mutating tools are disabled (reads still work)";
        audit_finish(&app.cfg, &aid, "denied", "kill_switch",
                     &json!({"ok": false, "error": msg}).to_string(), "");
        return err(400, msg);
    }
    match undo_apply_native(&app.cfg, &entry) {
        Ok(()) => {
            let _ = conn(&app.cfg).execute(
                "UPDATE atlas_undo SET applied_at = ? WHERE id = ?",
                params![now(), entry["id"].as_str().unwrap_or("")]);
            let result = json!({
                "ok": true, "undone": entry["label"], "undo_id": entry["id"],
                "kind": kind,
                "card": {"kind": "undo", "title": "Undone",
                         "data": {"label": entry["label"]}},
                "tier": 1, "decision": "allowed", "tool": "atlas.undo.apply"});
            audit_finish(&app.cfg, &aid, "allowed", "user", &result.to_string(), "");
            audit(&app.cfg, "atlas_operator_action", "atlas", "",
                  &format!("tool=atlas.undo.apply tier=1 decision=allowed id={}", aid));
            Json(result).into_response()
        }
        Err(e) => {
            audit_finish(&app.cfg, &aid, "error", "user",
                         &json!({"ok": false, "error": e}).to_string(), "");
            err(400, &e)
        }
    }
}

async fn paid_consents_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_paid_consents", 60) { return r; }
    Json(json!({"consents": consent_list(&app.cfg)})).into_response()
}

async fn paid_consent_revoke_h(State(app): State<App>, Path(cid): Path<String>, h: HeaderMap,
                               ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_paid_consent_revoke", 30) { return r; }
    ensure_schema(&app.cfg);
    let n = conn(&app.cfg).execute("DELETE FROM atlas_paid_consent WHERE id = ?", params![cid])
        .unwrap_or(0);
    if n == 0 {
        err(404, "unknown consent")
    } else {
        Json(json!({"ok": true})).into_response()
    }
}

async fn transcribe_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>,
                      body: Bytes, partial: bool) -> Response {
    let route = if partial { "atlas_voice_partial" } else { "atlas_voice_transcribe" };
    if let Err(r) = authed_csrf(&app, &h, ci, route, if partial { 180 } else { 30 }) { return r; }
    let (audio, filename, part_type, audio_format) = match read_audio_upload(&h, &body) {
        Ok(v) => v, Err(r) => return r,
    };
    if !partial {
        let settings = get_settings(&app.cfg);
        if sget(&settings, "atlas_stt_provider") == "openai" {
            let cfg = app.cfg.clone();
            let started = std::time::Instant::now();
            let (audio2, filename2, part_type2) =
                (audio.clone(), filename.clone(), part_type.clone());
            return match tokio::task::spawn_blocking(move || {
                transcribe_openai_native(&cfg, &settings, &audio2,
                    &filename2, &part_type2)
            }).await {
                Ok(Ok(mut v)) => {
                    v["partial"] = json!(false);
                    v["final"] = json!(true);
                    v["latency_ms"] = json!(started.elapsed().as_millis() as i64);
                    Json(v).into_response()
                }
                Ok(Err((code, e))) => voice_fallback(code, &e),
                Err(_) => voice_fallback(502, "voice service task failed"),
            };
        }
    }
    let req = json!({"op": "transcribe", "audio_b64": STANDARD.encode(&audio),
                     "filename": filename, "mime_type": part_type,
                     "partial": partial, "audio_format": audio_format});
    match bridge_async(app.cfg.clone(), req, 120).await {
        Ok(v) => Json(v["result"].clone()).into_response(),
        Err((code, e)) => voice_fallback(code, &e),
    }
}
async fn transcribe_final_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    transcribe_h(State(app), h, ci, body, false).await
}
async fn transcribe_partial_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    transcribe_h(State(app), h, ci, body, true).await
}

async fn voice_warm_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_voice_warm", 20) { return r; }
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    let force = b["force"].as_bool().unwrap_or(false);
    // Native filler warm (same disk cache Python writes); STT model
    // warmup still needs the Python bridge when a local leg is in play.
    let cfg = app.cfg.clone();
    let filler_warm = tokio::task::spawn_blocking(move || {
        let settings = get_settings(&cfg);
        for phrase in FILLER_PHRASES {
            let key = filler_key(phrase, &settings);
            if filler_disk_lookup(&cfg, &key).is_some() { continue; }
            match tts_native(&cfg, &settings, phrase) {
                Some(Ok((audio, ct, provider, _))) => {
                    filler_store_native(&cfg, &key, &audio, &ct, &provider);
                }
                _ => break,
            }
        }
        filler_status(&cfg, &settings)
    }).await.unwrap_or(json!({}));
    let settings = get_settings(&app.cfg);
    let stt_provider = sget(&settings, "atlas_stt_provider");
    if matches!(stt_provider.as_str(), "openai" | "browser") {
        let model_name = sget(&settings, "atlas_whisper_model");
        return Json(json!({"state": "skipped", "model": model_name,
            "moonshine": {"model": format!("moonshine-{}",
                sget(&settings, "atlas_moonshine_model")),
                "state": "skipped", "cached": false},
            "reason": "stt provider pinned away from local whisper",
            "fillers": filler_warm})).into_response();
    }
    match bridge_async(app.cfg.clone(), json!({"op": "warm", "force": force}), 300).await {
        Ok(v) => {
            let mut result = v["result"].clone();
            if result.is_object() {
                result["fillers"] = filler_warm;
            }
            Json(result).into_response()
        }
        Err((code, e)) => voice_fallback(code, &e),
    }
}

async fn voice_fillers_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_voice_fillers", 60) { return r; }
    let settings = get_settings(&app.cfg);
    let info = filler_status(&app.cfg, &settings);
    Json(json!({
        "cached": info["cached"], "total": info["total"],
        "warming": info["warming"], "phrases": info["phrases"],
        "fillers": FILLER_PHRASES.iter().enumerate().map(|(i, text)| json!({
            "index": i, "text": text,
            "url": format!("/api/chat/atlas/voice/filler/{}", i)})).collect::<Vec<_>>(),
    })).into_response()
}

fn audio_response(audio: Vec<u8>, content_type: &str, extra: Vec<(&str, String)>) -> Response {
    let mut r = Response::new(Body::from(audio));
    r.headers_mut().insert(header::CONTENT_TYPE,
        content_type.parse().unwrap_or("application/octet-stream".parse().unwrap()));
    for (k, v) in extra {
        if let (Ok(name), Ok(val)) = (k.parse::<header::HeaderName>(), v.parse()) {
            r.headers_mut().insert(name, val);
        }
    }
    r
}

async fn voice_filler_h(State(app): State<App>, Path(index): Path<String>, h: HeaderMap,
                        ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = authed(&app, &h, ci, "atlas_voice_filler", 120) { return r; }
    let Ok(index) = index.parse::<usize>() else {
        return err(422, "index must be an integer");
    };
    if index >= FILLER_PHRASES.len() {
        return err(404, "unknown filler index");
    }
    let settings = get_settings(&app.cfg);
    let key = filler_key(FILLER_PHRASES[index], &settings);
    if let Some((audio, ct, provider)) = filler_disk_lookup(&app.cfg, &key) {
        return audio_response(audio, &ct, vec![
            ("x-atlas-voice-provider", provider),
            ("x-atlas-filler-cache", "hit".into()),
            ("cache-control", "private, max-age=86400".into()),
        ]);
    }
    {
        let cfg = app.cfg.clone();
        let settings2 = settings.clone();
        let native = tokio::task::spawn_blocking(move || {
            tts_native(&cfg, &settings2, FILLER_PHRASES[index])
                .map(|r| r.map(|(audio, ct, provider, _)| {
                    let key = filler_key(FILLER_PHRASES[index], &settings2);
                    filler_store_native(&cfg, &key, &audio, &ct, &provider);
                    (audio, ct, provider)
                }))
        }).await.ok().flatten();
        if let Some(res) = native {
            return match res {
                Ok((audio, ct, provider)) => audio_response(audio, &ct, vec![
                    ("x-atlas-voice-provider", provider),
                    ("x-atlas-filler-cache", "miss".into()),
                    ("cache-control", "private, max-age=86400".into()),
                ]),
                Err((code, e)) => voice_fallback(code, &e),
            };
        }
    }
    match bridge_async(app.cfg.clone(), json!({"op": "filler", "index": index}), 120).await {
        Ok(v) => {
            let audio = STANDARD.decode(v["audio_b64"].as_str().unwrap_or("")).unwrap_or_default();
            audio_response(audio, v["content_type"].as_str().unwrap_or("audio/mpeg"), vec![
                ("x-atlas-voice-provider", v["provider"].as_str().unwrap_or("").into()),
                ("x-atlas-filler-cache",
                 if v["cache_hit"].as_bool() == Some(true) { "hit" } else { "miss" }.into()),
                ("cache-control", "private, max-age=86400".into()),
            ])
        }
        Err((code, e)) => voice_fallback(code, &e),
    }
}

async fn voice_tts_h(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, body: Bytes) -> Response {
    if let Err(r) = authed_csrf(&app, &h, ci, "atlas_voice_tts", 60) { return r; }
    let b = match body_json(&body) { Ok(v) => v, Err(r) => return r };
    let Some(text) = b["text"].as_str() else { return err(422, "text is required") };
    if text.chars().count() > 4000 {
        return err(422, "text exceeds 4000 characters");
    }
    let overrides = match b["overrides"].as_object() {
        Some(o) if !o.is_empty() => match validate_settings(o) {
            Ok(clean) => Some(clean),
            Err(e) => return err(400, &e),
        },
        _ => None,
    };
    {
        let mut settings = get_settings(&app.cfg);
        if let Some(o) = &overrides {
            for (k, v) in o {
                settings.insert(k.clone(), v.clone());
            }
        }
        let cfg = app.cfg.clone();
        let text_owned = text.to_string();
        let native = tokio::task::spawn_blocking(move || {
            tts_native(&cfg, &settings, &text_owned)
        }).await.ok().flatten();
        if let Some(res) = native {
            return match res {
                Ok((audio, ct, provider, latency)) => {
                    audio_response(audio, &ct, vec![
                        ("x-atlas-voice-provider", provider),
                        ("x-atlas-voice-latency-ms", latency.to_string()),
                    ])
                }
                Err((code, e)) => voice_fallback(code, &e),
            };
        }
    }
    let req = json!({"op": "tts", "text": text,
                     "overrides": overrides.map(Value::Object)});
    match bridge_async(app.cfg.clone(), req, 120).await {
        Ok(v) => {
            let audio = STANDARD.decode(v["audio_b64"].as_str().unwrap_or("")).unwrap_or_default();
            audio_response(audio, v["content_type"].as_str().unwrap_or("audio/mpeg"), vec![
                ("x-atlas-voice-provider", v["provider"].as_str().unwrap_or("").into()),
                ("x-atlas-voice-latency-ms",
                 v["latency_ms"].as_i64().unwrap_or(0).to_string()),
            ])
        }
        Err((code, e)) => voice_fallback(code, &e),
    }
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/api/chat/atlas/brain", get(brain_h))
        .route("/api/chat/atlas/status", get(status_h))
        .route("/api/chat/atlas/settings", post(settings_h))
        .route("/api/chat/atlas/kill-switch", post(kill_switch_h))
        .route("/api/chat/atlas/memory", get(memory_list_h).post(memory_create_h))
        .route("/api/chat/atlas/memory/{memory_id}",
               patch(memory_patch_h).delete(memory_delete_h))
        .route("/api/chat/atlas/audit", get(audit_h))
        .route("/api/chat/atlas/undo", get(undo_list_h).post(undo_apply_h))
        .route("/api/chat/atlas/paid-consents", get(paid_consents_h))
        .route("/api/chat/atlas/paid-consents/{consent_id}", delete(paid_consent_revoke_h))
        .route("/api/chat/atlas/voice/transcribe",
               post(transcribe_final_h).layer(DefaultBodyLimit::max(MAX_AUDIO_BYTES + 1024 * 1024)))
        .route("/api/chat/atlas/voice/transcribe/partial",
               post(transcribe_partial_h).layer(DefaultBodyLimit::max(MAX_AUDIO_BYTES + 1024 * 1024)))
        .route("/api/chat/atlas/voice/warm", post(voice_warm_h))
        .route("/api/chat/atlas/voice/fillers", get(voice_fillers_h))
        .route("/api/chat/atlas/voice/filler/{index}", get(voice_filler_h))
        .route("/api/chat/atlas/voice/tts", post(voice_tts_h))
}


#[cfg(test)]
mod tests {
    use super::*;

    fn settings(pairs: &[(&str, &str)]) -> Map<String, Value> {
        let mut m = Map::new();
        for (k, v) in SETTING_DEFAULTS {
            m.insert(k.to_string(), json!(v));
        }
        for (k, v) in pairs {
            m.insert(k.to_string(), json!(v));
        }
        m
    }

    #[test]
    fn trim_piper_pcm_removes_excess_silence() {
        // Mirrors tests/test_atlas_voice.py TestPiperNaturalness.
        let mut samples: Vec<i16> = vec![0; 22050];
        samples.extend(vec![4000; 2205]);
        samples.extend(vec![0; 22050]);
        let pcm: Vec<u8> =
            samples.iter().flat_map(|v| v.to_le_bytes()).collect();
        let trimmed = trim_piper_pcm(&pcm, 22050);
        assert!(trimmed.len() > 2205 * 2 && trimmed.len() < 5000 * 2,
            "{}", trimmed.len());
        assert!(trim_piper_pcm(&[], 22050).is_empty());
        // All silence: Python first=0/last=end, so untrimmed.
        let silent = trim_piper_pcm(&vec![0u8; 44100], 22050);
        assert_eq!(silent.len(), 44100);
    }

    #[test]
    fn piper_sentences_split_like_python() {
        assert_eq!(piper_sentences("One. Two! Three?"),
                   vec!["One.", "Two!", "Three?"]);
        assert_eq!(piper_sentences("No terminator"),
                   vec!["No terminator"]);
        assert_eq!(piper_sentences("Wait... really?! Yes."),
                   vec!["Wait...", "really?!", "Yes."]);
        assert_eq!(piper_sentences(""), vec![""]);
    }

    #[test]
    fn wav_round_trip() {
        let pcm: Vec<u8> = (0..100i16)
            .flat_map(|v| v.to_le_bytes()).collect();
        let wav = build_wav(22050, &pcm);
        let (rate, back) = wav_pcm(&wav).unwrap();
        assert_eq!(rate, 22050);
        assert_eq!(back, pcm);
        assert!(wav_pcm(b"not a wav").is_none());
    }

    #[test]
    fn filler_key_tracks_chain_order_and_pitch() {
        // Golden vector: voice.py _filler_key over the same
        // default-filled settings with pitch -8 (Ryan butler preset).
        let s = settings(&[("atlas_voice_pitch_hz", "-8")]);
        assert_eq!(filler_key("One moment.", &s),
                   "6828bc9a1b8200be19e4528238956506");
        let s0 = settings(&[]);
        assert_ne!(filler_key("One moment.", &s),
                   filler_key("One moment.", &s0));
        let pinned = settings(&[("atlas_voice_provider", "piper"),
                                 ("atlas_voice_pitch_hz", "-8")]);
        assert_ne!(filler_key("One moment.", &pinned),
                   filler_key("One moment.", &s));
    }

    #[test]
    fn edge_pitch_and_presets_validate() {
        // Ryan -8Hz preset + 24-voice picker ids persist.
        let clean = validate_settings(&settings(&[
            ("atlas_edge_voice", "en-GB-RyanNeural"),
            ("atlas_voice_pitch_hz", "-8"),
            ("atlas_voice_speed", "1"),
        ])).unwrap();
        assert_eq!(clean["atlas_voice_pitch_hz"], json!("-8"));
        for voice in ["en-GB-HollieNeural", "en-GB-OliverNeural",
                      "en-US-AvaMultilingualNeural",
                      "en-US-AndrewMultilingualNeural",
                      "en-US-EmmaMultilingualNeural",
                      "en-US-BrianMultilingualNeural"] {
            let mut m = Map::new();
            m.insert("atlas_edge_voice".into(), json!(voice));
            assert!(validate_settings(&m).is_ok(), "{voice}");
        }
        let mut m = Map::new();
        m.insert("atlas_voice_pitch_hz".into(), json!("-51"));
        assert!(validate_settings(&m).is_err());
        assert_eq!(voice_pitch_hz(&settings(
            &[("atlas_voice_pitch_hz", "-8.9")])), -8);
        assert_eq!(voice_pitch_hz(&settings(
            &[("atlas_voice_pitch_hz", "99")])), 50);
    }

    #[test]
    fn max_steps_default_and_validation_are_100() {
        let s = settings(&[]);
        assert_eq!(sget(&s, "atlas_max_steps"), "100");
        let mut m = Map::new();
        m.insert("atlas_max_steps".into(), json!("100"));
        assert!(validate_settings(&m).is_ok());
        m.insert("atlas_max_steps".into(), json!("101"));
        assert!(validate_settings(&m).is_err());
    }

    #[test]
    fn provider_tiers_regrouped_with_groq_free() {
        let tier = |n: &str| PROVIDERS.iter().find(|p| p.0 == n).map(|p| p.1);
        assert_eq!(tier("inferaft"), Some("paid"));
        assert_eq!(tier("dahl"), Some("paid"));
        assert_eq!(tier("groq"), Some("free"));
        let groq = PROVIDERS.iter().find(|p| p.0 == "groq").unwrap();
        assert_eq!((groq.2, groq.3, groq.4, groq.5),
                   (true, "gsk_", "groq_data/keys.txt", "ATLAS_GROQ_KEYS_FILE"));
    }

    #[test]
    fn cost_class_paid_tier_beats_stale_zero_pricing() {
        let stale_free = json!({"pricing": {"prompt": "0", "completion": "0"}, "raw": {}});
        // Inferaft/Dahl rows from a pre-regrouping cache: still paid.
        assert_eq!(cost_class_for("paid", &stale_free), "paid");
        assert_eq!(cost_class_for("free", &stale_free), "free");
        let dahl = json!({"pricing": {"prompt": "0.00000002", "completion": "0.00000002"},
                          "raw": {"paid": true}});
        assert_eq!(cost_class_for("paid", &dahl), "paid");
        let unknown = json!({"pricing": {}, "raw": {"paid": true}});
        assert_eq!(cost_class_for("paid", &unknown), "paid");
    }
}
