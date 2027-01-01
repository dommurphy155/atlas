// Phase 3: chat runtime lane.
//
// Ports, from the Python dashboard:
//   routers/chat_pkg/{sessions,meta,attachments,folders}.py (the routes
//     main.rs does not already register),
//   services/chat/{runtime,providers,hermes_acp,store,events,attachments,
//     push,approval_rules,folders,discovery*,rewind,agents,native_models}.py
//     (the parts this lane owns).
//
// Integration contract for main.rs (cannot hook its handlers from here):
//   * POST /api/chat/sessions/{sid}/message in main.rs currently only
//     persists + marks queued. Replace its body with a call to
//     `phase3::dispatch_message(&app.cfg, &sid, &body, &owner)` after
//     require/require_csrf, where owner = `phase3::owner_of(&app,&headers)`.
//     It validates, applies mode/cwd/effort/model, resolves attachments,
//     adopts discovered sessions, queues FIFO while busy and spawns the
//     turn. Until then POST /api/chat/sessions/{sid}/dispatch (registered
//     below, same body/response) is the working send path.
//   * POST /api/chat/sessions/{sid}/cancel in main.rs only flips status;
//     it should call `phase3::cancel_turn(&sid).await` (kills the process
//     group, denies pending approvals). Duplicate registration would panic,
//     so no cancel route is registered here.
//   * DELETE session should call `phase3::forget_session(&sid).await`
//     after cancel_and_wait; GET session list/detail should merge
//     `phase3::discover(..)` / `read_history(..)` and report
//     `phase3::queued_count(&sid)` / `busy_ids()`.
//   * The chat WS in main.rs should forward `phase3::subscribe_frames()`
//     (broadcast of sequenced frames, each carrying sid; "__topics__"
//     frames carry t=sessions_changed/notification) and replay from
//     `phase3::frames_since(sid, after)`.
//   * GET /api/chat/settings in main.rs returns only stored chat rows;
//     Python returns defaults merged with atlas_setting. POST below
//     returns the full merged shape; GET should use
//     `phase3::merged_settings(&app.cfg)`.
//   * Agent "atlas" runs the native operator loop (operator.rs):
//     dispatch/edit/retry go through the same queue/rewind paths as
//     harness agents; approvals use atlas_approve below.
//
// Deliberate deviations from Python, all surfaced rather than silent:
//   * Lane C: Claude stream-json, Codex app-server and Hermes ACP
//     processes are kept warm between turns (fingerprint + ref matched,
//     idle-reaped after ATLAS_HARNESS_IDLE_SECONDS, default 2700, as
//     Python), so acceptForSession cache and warm latency survive.
//     OpenCode/Pi remain per-turn one-shot transports (no persistent
//     protocol to keep alive). A failed/cancelled turn is never parked.
//   * Web Push crypto (P-256 ECDSA/ECDH, AES-128-GCM, HKDF) is implemented
//     in-file because Cargo.toml is out of this lane's edit scope; the
//     HTTPS POST goes through the system `curl` when present. VAPID keys
//     are stored in the same PEM/public_b64 shape Python uses, so the two
//     implementations can share one database.
//   * PATCH effort works here; Python's update_session allowlist omits
//     `effort`, so the Python route 500s on it.
use crate::*;
use axum::extract::{DefaultBodyLimit, Query};
use axum::routing::patch;
use base64::engine::general_purpose::STANDARD as B64STD;
use std::collections::{BTreeMap, HashSet, VecDeque};
use std::io::Write as _;
use std::os::unix::fs::PermissionsExt as _;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::OnceLock;
use tokio::io::{AsyncBufReadExt as _, AsyncReadExt as _, AsyncWriteExt as _};

pub(crate) const RUNNABLE: [&str; 6] = ["atlas", "claude", "codex", "hermes", "opencode", "pi"];
pub(crate) const HARNESS: [&str; 5] = ["claude", "codex", "hermes", "opencode", "pi"];
const PERMISSION_MODES: [&str; 3] = ["ask", "approve_for_me", "full"];
const EFFORTS: [&str; 5] = ["low", "medium", "high", "xhigh", "max"];
const MAX_PROMPT_BYTES: usize = 100_000;
const MAX_TEXT_CHUNK: usize = 64 * 1024;
const MAX_TURN_TEXT: usize = 1_000_000;
const QUEUE_MAX: usize = 20;
const APPROVAL_TIMEOUT_S: i64 = 240;
// Proxy ignores this value (providers.ATLAS_DUMMY_KEY); it only satisfies
// harnesses that demand a non-empty env_key / apiKey slot.
const ATLAS_DUMMY_KEY: &str = "atlas-local-dummy";

fn s(v: &Value) -> String { v.as_str().unwrap_or("").to_string() }
fn clip(t: &str, n: usize) -> String {
    if t.len() <= n { return t.to_string(); }
    let mut end = n;
    while end > 0 && !t.is_char_boundary(end) { end -= 1; }
    t[..end].to_string()
}
fn clip_ellipsis(t: &str) -> String {
    if t.len() <= MAX_TEXT_CHUNK { t.to_string() } else { format!("{}\n… [truncated]", clip(t, MAX_TEXT_CHUNK)) }
}
fn now_ms() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_millis() as i64
}
pub(crate) fn uuid_hex() -> String { hash_token(&format!("{}-{}-{}", token(), now_ms(), uid()))[..32].to_string() }
fn uuid_dashed() -> String {
    let h = uuid_hex();
    format!("{}-{}-{}-{}-{}", &h[0..8], &h[8..12], &h[12..16], &h[16..20], &h[20..32])
}
pub(crate) fn home_dir() -> String {
    let h = envs("HOME", "");
    if !h.trim().is_empty() && FsPath::new(h.trim()).is_dir() { return h.trim().to_string(); }
    "/root".into()
}
fn expanduser(p: &str) -> String {
    if p == "~" { home_dir() }
    else if let Some(rest) = p.strip_prefix("~/") { format!("{}/{}", home_dir().trim_end_matches('/'), rest) }
    else { p.to_string() }
}
fn safe_arg(v: &str) -> bool {
    // providers._SAFE_ARG_RE: ^[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]{0,199}$
    let b = v.as_bytes();
    !b.is_empty() && b.len() <= 200 && b[0].is_ascii_alphanumeric()
        && b.iter().all(|c| c.is_ascii_alphanumeric() || b"._:/@+[]-".contains(c))
}
pub(crate) fn valid_atlas_model(raw: &str) -> bool {
    let m = raw.trim();
    if m.is_empty() { return true; }
    let Some((prov, model)) = m.split_once('/') else { return false };
    let prov = prov.trim().to_lowercase();
    let model = model.trim();
    !prov.is_empty() && prov.len() <= 64
        && prov.as_bytes()[0].is_ascii_lowercase()
        && prov.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_' || c == b'-')
        && !model.is_empty() && model.len() <= 200
        && (model.as_bytes()[0].is_ascii_alphanumeric() || model.as_bytes()[0] == b'~')
        && model.bytes().all(|c| c.is_ascii_alphanumeric() || b"._:/@+~[]-".contains(&c))
}
fn parse_native(model: &str) -> Option<(String, String)> {
    let rest = model.trim().strip_prefix("native:")?;
    let (p, m) = rest.split_once('/')?;
    if p.is_empty() || m.is_empty() { None } else { Some((p.into(), m.into())) }
}
fn is_native_for(agent: &str, model: &str) -> bool {
    // native_models.AGENT_PROVIDER: opencode only (Hermes/Pi lanes dropped).
    matches!(parse_native(model), Some((p, _)) if agent == "opencode" && p == "opencode")
}
fn normalize_effort(v: &str) -> String {
    let e = v.trim().to_lowercase();
    if EFFORTS.contains(&e.as_str()) { e } else { String::new() }
}
pub(crate) fn legacy_mode(m: &str) -> &str {
    match m { "workspace" | "readonly" | "manual" => "ask", "auto" => "approve_for_me", x => x }
}
fn valid_mode(raw: &str) -> Result<String, Response> {
    let m = legacy_mode(&raw.trim().to_lowercase()).to_string();
    if PERMISSION_MODES.contains(&m.as_str()) { Ok(m) } else { Err(err(400, "unsupported permission mode")) }
}
fn normalize_mode(raw: &str, default: &str) -> String {
    let lowered = raw.trim().to_lowercase();
    let m = legacy_mode(&lowered);
    if PERMISSION_MODES.contains(&m) { m.to_string() } else { default.to_string() }
}

// ---------------------------------------------------------------------------
// Schema (Python shapes; additive columns when main.rs created its variant)
// ---------------------------------------------------------------------------
fn table_cols(x: &Connection, table: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    if let Ok(mut st) = x.prepare(&format!("PRAGMA table_info({table})")) {
        if let Ok(rows) = st.query_map([], |r| r.get::<_, String>(1)) {
            for r in rows.flatten() { out.insert(r); }
        }
    }
    out
}
fn add_col(x: &Connection, table: &str, col: &str, decl: &str) {
    if !table_cols(x, table).contains(col) {
        let _ = x.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN {col} {decl}"));
    }
}
pub(crate) fn ensure_schema(c: &Cfg) {
    let x = conn(c);
    let _ = x.execute_batch(
        "CREATE TABLE IF NOT EXISTS chat_session(id TEXT PRIMARY KEY,agent TEXT NOT NULL,title TEXT NOT NULL DEFAULT '',model TEXT NOT NULL DEFAULT '',cwd TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'idle',agent_ref TEXT NOT NULL DEFAULT '',turn_id TEXT NOT NULL DEFAULT '',permission_mode TEXT NOT NULL DEFAULT '',effort TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,owner TEXT NOT NULL DEFAULT '');
         CREATE TABLE IF NOT EXISTS chat_message(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,role TEXT NOT NULL,content TEXT NOT NULL,ts INTEGER NOT NULL,turn_id TEXT NOT NULL DEFAULT '');
         CREATE INDEX IF NOT EXISTS idx_chat_message_session ON chat_message(session_id,ts);
         CREATE TABLE IF NOT EXISTS chat_event(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,turn_id TEXT NOT NULL DEFAULT '',kind TEXT NOT NULL,name TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT '',text TEXT NOT NULL DEFAULT '',meta TEXT NOT NULL DEFAULT '',seq INTEGER NOT NULL,ts INTEGER NOT NULL);
         CREATE INDEX IF NOT EXISTS idx_chat_event_session ON chat_event(session_id,seq);
         CREATE TABLE IF NOT EXISTS chat_notification(id TEXT PRIMARY KEY,kind TEXT NOT NULL,agent TEXT NOT NULL DEFAULT '',session_id TEXT NOT NULL DEFAULT '',title TEXT NOT NULL DEFAULT '',body TEXT NOT NULL DEFAULT '',ts INTEGER NOT NULL,read INTEGER NOT NULL DEFAULT 0);
         CREATE TABLE IF NOT EXISTS chat_setting(key TEXT PRIMARY KEY,value TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS chat_discovered(agent TEXT NOT NULL,agent_ref TEXT NOT NULL,title TEXT NOT NULL DEFAULT '',cwd TEXT NOT NULL DEFAULT '',project TEXT NOT NULL DEFAULT '',resumable INTEGER NOT NULL DEFAULT 0,updated_at INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(agent,agent_ref));
         CREATE TABLE IF NOT EXISTS chat_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS chat_push_subscription(endpoint TEXT PRIMARY KEY,p256dh TEXT NOT NULL,auth TEXT NOT NULL,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
         CREATE TABLE IF NOT EXISTS chat_push_vapid(id INTEGER PRIMARY KEY CHECK(id=1),private_pem TEXT NOT NULL,public_b64 TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS chat_recent_folder(owner TEXT NOT NULL,path TEXT NOT NULL,used_at INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(owner,path));
         CREATE TABLE IF NOT EXISTS chat_approval_rule(id TEXT PRIMARY KEY,agent TEXT NOT NULL DEFAULT '',tool TEXT NOT NULL DEFAULT '',pattern TEXT NOT NULL DEFAULT '[]',detail TEXT NOT NULL DEFAULT '',cwd TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL DEFAULT 0,expires_at INTEGER NOT NULL DEFAULT 0,last_used INTEGER NOT NULL DEFAULT 0,use_count INTEGER NOT NULL DEFAULT 0);
         CREATE TABLE IF NOT EXISTS atlas_setting(key TEXT PRIMARY KEY,value TEXT NOT NULL);",
    );
    // main.rs init() creates chat_recent_folder(ts) and
    // chat_approval_rule(action,folder) variants; add the Python columns so
    // both shapes keep working on one database.
    add_col(&x, "chat_session", "owner", "TEXT NOT NULL DEFAULT ''");
    add_col(&x, "chat_session", "effort", "TEXT NOT NULL DEFAULT ''");
    // Databases created by the Python dashboard predate these Rust-era
    // columns. CREATE TABLE IF NOT EXISTS does not migrate them, and a
    // SELECT naming either column then fails wholesale: the session list
    // silently lost every owned row and showed only discovered native
    // ids, which the detail route could not load ("unknown session").
    add_col(&x, "chat_session", "folder", "TEXT NOT NULL DEFAULT ''");
    add_col(&x, "chat_session", "archived", "INTEGER NOT NULL DEFAULT 0");
    add_col(&x, "chat_message", "turn_id", "TEXT NOT NULL DEFAULT ''");
    add_col(&x, "chat_recent_folder", "used_at", "INTEGER NOT NULL DEFAULT 0");
    add_col(&x, "chat_recent_folder", "ts", "INTEGER NOT NULL DEFAULT 0");
    for (col, decl) in [("pattern", "TEXT NOT NULL DEFAULT '[]'"), ("detail", "TEXT NOT NULL DEFAULT ''"),
                        ("cwd", "TEXT NOT NULL DEFAULT ''"), ("last_used", "INTEGER NOT NULL DEFAULT 0"),
                        ("use_count", "INTEGER NOT NULL DEFAULT 0")] {
        add_col(&x, "chat_approval_rule", col, decl);
    }
}

// ---------------------------------------------------------------------------
// Ownership (store.owner_key / _is_owner / may_mutate)
// ---------------------------------------------------------------------------
pub(crate) fn owner_key(c: &Cfg) -> String {
    ensure_schema(c);
    conn(c).query_row("SELECT COALESCE(owner_key,'') FROM admin WHERE id=1", [], |r| r.get::<_, String>(0))
        .optional().ok().flatten().unwrap_or_default().trim().to_string()
}
pub(crate) fn owner_of(app: &App, h: &HeaderMap) -> String {
    // Callers must have validated the session first (require()).
    let stable = owner_key(&app.cfg);
    if !stable.is_empty() { return stable; }
    let raw = cookies(h).get("atlas_session").cloned().unwrap_or_default();
    if raw.is_empty() { String::new() } else { hash_token(&raw) }
}
pub(crate) fn is_owner(c: &Cfg, stored: &str, owner: &str) -> bool {
    if owner.is_empty() { return false; }
    let stored = stored.trim();
    if !stored.is_empty() { return stored == owner; }
    let stable = owner_key(c);
    !stable.is_empty() && owner == stable
}
pub(crate) fn session_row(c: &Cfg, sid: &str) -> Option<Value> {
    ensure_schema(c);
    let x = conn(c);
    let mut st = x.prepare("SELECT * FROM chat_session WHERE id=?").ok()?;
    let cols: Vec<String> = st.column_names().iter().map(|v| v.to_string()).collect();
    st.query_row(params![sid], |r| {
        let mut m = Map::new();
        for (i, k) in cols.iter().enumerate() {
            let v: Value = match r.get_ref(i).unwrap() {
                rusqlite::types::ValueRef::Null => Value::Null,
                rusqlite::types::ValueRef::Integer(n) => json!(n),
                rusqlite::types::ValueRef::Real(n) => json!(n),
                rusqlite::types::ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
                rusqlite::types::ValueRef::Blob(b) => json!(b.len()),
            };
            m.insert(k.clone(), v);
        }
        Ok(Value::Object(m))
    }).optional().ok().flatten()
}
pub(crate) fn may_mutate(c: &Cfg, sid: &str, owner: &str) -> bool {
    if sid.is_empty() || owner.is_empty() { return false; }
    match session_row(c, sid) {
        Some(row) => is_owner(c, row["owner"].as_str().unwrap_or(""), owner),
        None => false,
    }
}
pub(crate) fn update_session(c: &Cfg, sid: &str, fields: &[(&str, Value)]) {
    if fields.is_empty() { return; }
    ensure_schema(c);
    let x = conn(c);
    let sets: Vec<String> = fields.iter().map(|(k, _)| format!("{k}=?")).collect();
    let sql = format!("UPDATE chat_session SET {},updated_at=? WHERE id=?", sets.join(","));
    let mut vals: Vec<rusqlite::types::Value> = fields.iter().map(|(_, v)| match v {
        Value::String(t) => rusqlite::types::Value::Text(t.clone()),
        Value::Number(n) => rusqlite::types::Value::Integer(n.as_i64().unwrap_or(0)),
        _ => rusqlite::types::Value::Text(v.to_string()),
    }).collect();
    vals.push(now().into());
    vals.push(sid.to_string().into());
    let _ = x.execute(&sql, rusqlite::params_from_iter(vals));
}
pub(crate) fn add_message(c: &Cfg, sid: &str, role: &str, content: &str, turn_id: &str) -> String {
    ensure_schema(c);
    let mid = uuid_hex();
    let x = conn(c);
    let _ = x.execute(
        "INSERT INTO chat_message(id,session_id,role,content,ts,turn_id) SELECT ?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM chat_session WHERE id=?)",
        params![mid, sid, role, clip(content, 1_000_000), now(), turn_id, sid]);
    let _ = x.execute("UPDATE chat_session SET updated_at=? WHERE id=?", params![now(), sid]);
    mid
}
fn add_event(c: &Cfg, sid: &str, kind: &str, name: &str, status: &str, text: &str, meta: &str, turn_id: &str, seq: Option<i64>) -> i64 {
    ensure_schema(c);
    let x = conn(c);
    let seq = seq.unwrap_or_else(|| {
        x.query_row("SELECT COALESCE(MAX(seq),0) FROM chat_event WHERE session_id=?", params![sid], |r| r.get::<_, i64>(0)).unwrap_or(0) + 1
    });
    let _ = x.execute(
        "INSERT INTO chat_event(id,session_id,turn_id,kind,name,status,text,meta,seq,ts) SELECT ?,?,?,?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM chat_session WHERE id=?)",
        params![uuid_hex(), sid, turn_id, kind, name, status, clip(text, 65536), clip(meta, 65536), seq, now(), sid]);
    seq
}
pub(crate) fn list_messages(c: &Cfg, sid: &str) -> Vec<Value> {
    ensure_schema(c);
    let x = conn(c);
    let Ok(mut st) = x.prepare("SELECT rowid AS _rowid,* FROM chat_message WHERE session_id=? ORDER BY rowid ASC") else { return vec![] };
    let cols: Vec<String> = st.column_names().iter().map(|v| v.to_string()).collect();
    let Ok(rows) = st.query_map(params![sid], |r| {
        let mut m = Map::new();
        for (i, k) in cols.iter().enumerate() {
            let v: Value = match r.get_ref(i).unwrap() {
                rusqlite::types::ValueRef::Null => Value::Null,
                rusqlite::types::ValueRef::Integer(n) => json!(n),
                rusqlite::types::ValueRef::Real(n) => json!(n),
                rusqlite::types::ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
                rusqlite::types::ValueRef::Blob(b) => json!(b.len()),
            };
            m.insert(k.clone(), v);
        }
        Ok(Value::Object(m))
    }) else { return vec![] };
    rows.flatten().collect()
}
pub(crate) fn add_notification(c: &Cfg, kind: &str, title: &str, body: &str, agent: &str, sid: &str) -> Value {
    ensure_schema(c);
    let x = conn(c);
    let ts = now();
    if let Ok(Some(dup)) = x.query_row(
        "SELECT id,ts FROM chat_notification WHERE kind=? AND agent=? AND session_id=? AND title=? AND body=? AND ts>=? ORDER BY ts DESC LIMIT 1",
        params![kind, agent, sid, clip(title, 300), clip(body, 1000), ts - 600],
        |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))).optional() {
        return json!({"id": dup.0, "kind": kind, "agent": agent, "session_id": sid,
                      "title": clip(title, 300), "body": clip(body, 1000), "ts": dup.1, "read": 0});
    }
    let nid = uuid_hex();
    let _ = x.execute("INSERT INTO chat_notification(id,kind,agent,session_id,title,body,ts,read) VALUES(?,?,?,?,?,?,?,0)",
        params![nid, kind, agent, sid, clip(title, 300), clip(body, 1000), ts]);
    let _ = x.execute("DELETE FROM chat_notification WHERE read=1 AND ts<?", params![ts - 30 * 86400]);
    let _ = x.execute("DELETE FROM chat_notification WHERE id NOT IN (SELECT id FROM chat_notification ORDER BY ts DESC,rowid DESC LIMIT 500)", []);
    json!({"id": nid, "kind": kind, "agent": agent, "session_id": sid,
           "title": clip(title, 300), "body": clip(body, 1000), "ts": ts, "read": 0})
}

// ---------------------------------------------------------------------------
// Settings (chat_setting + atlas_setting, Python defaults/validation)
// ---------------------------------------------------------------------------
fn chat_setting_defaults() -> Vec<(&'static str, &'static str)> {
    vec![("chat_default_agent", "claude"), ("chat_max_active", "8"), ("terminal_max", "6"),
         ("chat_session_retention_days", "30"), ("terminal_shell", ""),
         ("chat_permission_mode", "approve_for_me"), ("notifications_enabled", "true")]
}
fn atlas_setting_defaults() -> Vec<(&'static str, &'static str)> {
    vec![("atlas_brain_policy", "auto_free"), ("atlas_paid_allowlist", ""),
         ("atlas_paid_per_turn_cap_usd", "0.50"), ("atlas_paid_daily_cap_usd", "2.00"),
         ("atlas_daily_token_cap", "0"), ("atlas_max_steps", "100"),
         ("atlas_delegate_wait_seconds", "75"), ("atlas_delegation_watch_timeout_seconds", "7200"),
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
         ("atlas_nvidia_tts_function", ""), ("atlas_nvidia_tts_model", "nvidia/magpie-tts-multilingual"),
         ("atlas_nvidia_voice", "Magpie-Multilingual.EN-US.Aria"), ("atlas_nvidia_tts_voice", ""),
         ("atlas_voice_filler", "true"), ("atlas_edge_voice", "en-GB-RyanNeural"),
         ("atlas_piper_voice", ""), ("atlas_kokoro_voice", "bm_george"),
         ("atlas_kokoro_blend_voice", ""), ("atlas_kokoro_blend_weight", "0"),
         ("atlas_voice_speed", "1"), ("atlas_voice_pitch_hz", "0")]
}
pub(crate) fn chat_settings(c: &Cfg) -> BTreeMap<String, String> {
    ensure_schema(c);
    let mut out: BTreeMap<String, String> = chat_setting_defaults().into_iter()
        .map(|(k, v)| (k.to_string(), v.to_string())).collect();
    for r in rows_json(c, "SELECT key,value FROM chat_setting") {
        let k = s(&r["key"]);
        if k != "terminal_require_reauth" && !k.is_empty() { out.insert(k, s(&r["value"])); }
    }
    out
}
pub(crate) fn atlas_settings(c: &Cfg) -> BTreeMap<String, String> {
    ensure_schema(c);
    let keys: HashSet<&str> = atlas_setting_defaults().iter().map(|(k, _)| *k).collect();
    let mut out: BTreeMap<String, String> = atlas_setting_defaults().into_iter()
        .map(|(k, v)| (k.to_string(), v.to_string())).collect();
    for r in rows_json(c, "SELECT key,value FROM atlas_setting") {
        let k = s(&r["key"]);
        if keys.contains(k.as_str()) { out.insert(k, s(&r["value"])); }
    }
    out
}
pub(crate) fn merged_settings(c: &Cfg) -> Value {
    let mut m = Map::new();
    for (k, v) in chat_settings(c) { m.insert(k, json!(v)); }
    for (k, v) in atlas_settings(c) { m.insert(k, json!(v)); }
    Value::Object(m)
}
pub(crate) fn default_permission_mode(c: &Cfg) -> String {
    normalize_mode(chat_settings(c).get("chat_permission_mode").map(|v| v.as_str()).unwrap_or(""), "approve_for_me")
}
pub(crate) fn session_permission_mode(c: &Cfg, row: &Value) -> String {
    let raw = row["permission_mode"].as_str().unwrap_or("").trim().to_lowercase();
    let m = legacy_mode(&raw);
    if PERMISSION_MODES.contains(&m) { m.to_string() } else { default_permission_mode(c) }
}
fn validate_atlas_setting(key: &str, raw: &str) -> Result<String, String> {
    let v = raw.trim().to_string();
    let out = match key {
        "atlas_brain_policy" => {
            let v = v.to_lowercase().replace('-', "_");
            if !["auto_free", "auto_best"].contains(&v.as_str()) {
                return Err("atlas_brain_policy must be auto_free or auto_best".into());
            }
            v
        }
        "atlas_probe_enabled" | "atlas_kill_switch" | "atlas_voice_filler" => {
            let v = v.to_lowercase();
            if !["true", "false"].contains(&v.as_str()) { return Err(format!("{key} must be true or false")); }
            v
        }
        "atlas_paid_per_turn_cap_usd" | "atlas_paid_daily_cap_usd" | "atlas_voice_speed" => {
            let f: f64 = v.parse().map_err(|_| format!("{key} must be a number"))?;
            let (lo, hi) = if key == "atlas_voice_speed" { (0.5, 2.0) } else { (0.0, 1000.0) };
            if !(lo..=hi).contains(&f) { return Err(format!("{key} must be between {lo} and {hi}")); }
            let t = format!("{f:.4}");
            let t = t.trim_end_matches('0').trim_end_matches('.').to_string();
            if t.is_empty() { "0".into() } else { t }
        }
        "atlas_daily_token_cap" | "atlas_max_steps" | "atlas_delegate_wait_seconds"
        | "atlas_delegation_watch_timeout_seconds" | "atlas_kokoro_blend_weight"
        | "atlas_whisper_beam_size" | "atlas_whisper_vad_min_silence_ms"
        | "atlas_voice_pitch_hz" => {
            let n: i64 = v.parse().map_err(|_| format!("{key} must be an integer"))?;
            let (lo, hi) = match key {
                "atlas_max_steps" => (1, 100),
                "atlas_delegate_wait_seconds" => (0, 300),
                "atlas_delegation_watch_timeout_seconds" => (60, 86400),
                "atlas_kokoro_blend_weight" => (0, 100),
                "atlas_whisper_beam_size" => (1, 5),
                "atlas_whisper_vad_min_silence_ms" => (100, 2000),
                "atlas_voice_pitch_hz" => (-50, 50),
                _ => (0, 100_000_000),
            };
            if !(lo..=hi).contains(&n) { return Err(format!("{key} must be between {lo} and {hi}")); }
            n.to_string()
        }
        "atlas_paid_allowlist" => {
            let mut parts: Vec<String> = vec![];
            for p in v.split(',').map(|p| p.trim().to_lowercase()).filter(|p| !p.is_empty()) {
                if p.len() > 64 || !p.as_bytes()[0].is_ascii_lowercase()
                    || !p.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_' || c == b'-') {
                    return Err(format!("invalid provider in paid allowlist: {p:?}"));
                }
                if !parts.contains(&p) { parts.push(p); }
            }
            parts.join(",")
        }
        "atlas_vault_path" => {
            if !v.is_empty() && (v.contains('\0') || v.len() > 4096) {
                return Err("atlas_vault_path is invalid".into());
            }
            if is_secret_path(&v) { return Err("atlas_vault_path must not be a secret path".into()); }
            v
        }
        "atlas_vault_inbox" => {
            if v.is_empty() || v.contains('/') || v.contains('\\') || v.contains("..") || v.len() > 200 {
                return Err("atlas_vault_inbox must be a plain note filename".into());
            }
            if v.to_lowercase().ends_with(".md") { v } else { format!("{v}.md") }
        }
        "atlas_stt_hotwords" => {
            if v.len() > 200 || (!v.is_empty() && !v.bytes().all(|c| c.is_ascii_alphanumeric() || b" .,_'-".contains(&c))) {
                return Err("atlas_stt_hotwords is invalid".into());
            }
            v
        }
        "atlas_piper_voice" => {
            let ok = v.is_empty()
                || (v.len() <= 100 && v.as_bytes()[0].is_ascii_alphanumeric()
                    && v.bytes().all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c)))
                || (v.starts_with('/') && v.ends_with(".onnx")
                    && v.bytes().all(|c| c.is_ascii_alphanumeric() || b"._/-".contains(&c)));
            if !ok { return Err("atlas_piper_voice is invalid".into()); }
            v
        }
        _ => {
            // Model/voice/provider name keys (atlas store allowlist shape).
            let empty_ok = ["atlas_kokoro_blend_voice", "atlas_nvidia_stt_model", "atlas_nvidia_tts_model",
                            "atlas_nvidia_tts_voice", "atlas_nvidia_voice", "atlas_nvidia_stt_language",
                            "atlas_nvidia_stt_function", "atlas_nvidia_tts_function"].contains(&key);
            let slash_ok = key.starts_with("atlas_nvidia_");
            if !(v.is_empty() && empty_ok) {
                let max = if slash_ok { 150 } else { 100 };
                if v.is_empty() || v.len() > max || !v.as_bytes()[0].is_ascii_alphanumeric()
                    || !v.bytes().all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c) || (slash_ok && c == b'/')) {
                    return Err(format!("{key} is invalid"));
                }
            }
            match key {
                "atlas_voice_provider" if !["auto", "nvidia", "edge", "piper", "kokoro", "openai", "browser"].contains(&v.as_str()) =>
                    return Err("atlas_voice_provider must be auto, nvidia, edge, piper, kokoro, openai or browser".into()),
                "atlas_stt_provider" if !["auto", "moonshine", "nvidia", "whisper", "openai", "browser"].contains(&v.as_str()) =>
                    return Err("atlas_stt_provider must be auto, moonshine, nvidia, whisper, openai or browser".into()),
                "atlas_moonshine_model" if !["tiny", "base"].contains(&v.as_str()) =>
                    return Err("atlas_moonshine_model must be tiny or base".into()),
                "atlas_whisper_model" if !["tiny.en", "base.en", "small.en", "medium.en", "tiny", "base", "small", "medium", "large-v3-turbo"].contains(&v.as_str()) =>
                    return Err("atlas_whisper_model must be tiny.en, base.en, small.en, medium.en, tiny, base, small, medium or large-v3-turbo".into()),
                _ => {}
            }
            v
        }
    };
    if out.len() > 4096 { return Err(format!("{key} too long")); }
    Ok(out)
}
fn resolve_shell(requested: &str) -> String {
    if requested.is_empty() { return String::new(); }
    let mut candidates: Vec<String> = vec![];
    for c in [envs("SHELL", ""), "bash".into(), "zsh".into(), "sh".into(), "fish".into()] {
        if c.is_empty() { continue; }
        let resolved = which(&c).or_else(|| {
            if c.starts_with('/') && FsPath::new(&c).is_file() { Some(c.clone()) } else { None }
        });
        if let Some(r) = resolved {
            let canon = std::fs::canonicalize(&r).map(|p| p.display().to_string()).unwrap_or(r);
            if !candidates.contains(&canon) { candidates.push(canon); }
        }
    }
    let want = if requested.starts_with('/') || requested.starts_with('~') {
        expanduser(requested)
    } else {
        which(requested).unwrap_or_default()
    };
    if want.is_empty() { return String::new(); }
    let canon = std::fs::canonicalize(&want).map(|p| p.display().to_string()).unwrap_or(want);
    if candidates.contains(&canon) { canon } else { String::new() }
}

// ---------------------------------------------------------------------------
// Folders (services/chat/folders.py)
// ---------------------------------------------------------------------------
fn username() -> String {
    let home = home_dir();
    let parts: Vec<&str> = home.split('/').filter(|p| !p.is_empty()).collect();
    if parts.len() == 2 && ["home", "Users"].contains(&parts[0]) { return parts[1].to_string(); }
    if home == "/root" { return "root".into(); }
    envs("USER", "user")
}
fn display_path(path: &str) -> String {
    let home = home_dir();
    if path == home { "~".into() }
    else if let Some(rest) = path.strip_prefix(&format!("{}/", home.trim_end_matches('/'))) {
        format!("~/{rest}")
    } else { path.to_string() }
}
pub(crate) fn folder_info(path: &str) -> Value {
    let name = FsPath::new(path).file_name().map(|n| n.to_string_lossy().to_string())
        .filter(|n| !n.is_empty()).unwrap_or_else(|| path.to_string());
    json!({"path": path, "name": name, "display": display_path(path)})
}
pub(crate) fn validate_folder(raw: &str) -> Result<String, String> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 4096 || raw.contains('\0') { return Err("invalid folder".into()); }
    let expanded = expanduser(raw);
    let p = if FsPath::new(&expanded).is_absolute() { PathBuf::from(&expanded) }
            else { PathBuf::from(home_dir()).join(&expanded) };
    let resolved = std::fs::canonicalize(&p).map_err(|_| "folder does not exist".to_string())?;
    if !resolved.is_dir() { return Err("not a folder".into()); }
    Ok(resolved.display().to_string())
}
pub(crate) fn record_recent(c: &Cfg, owner: &str, path: &str) {
    if path.is_empty() || path == "/" { return; }
    ensure_schema(c);
    let x = conn(c);
    let used = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos() as i64;
    let _ = x.execute(
        "INSERT INTO chat_recent_folder(owner,path,used_at,ts) VALUES(?,?,?,?) ON CONFLICT(owner,path) DO UPDATE SET used_at=excluded.used_at,ts=excluded.ts",
        params![owner, path, used, now()]);
    let _ = x.execute(
        "DELETE FROM chat_recent_folder WHERE owner=? AND path NOT IN (SELECT path FROM chat_recent_folder WHERE owner=? ORDER BY used_at DESC LIMIT 20)",
        params![owner, owner]);
}
pub(crate) fn recent_folders(c: &Cfg, owner: &str, limit: usize) -> Vec<String> {
    ensure_schema(c);
    let x = conn(c);
    let mut out: Vec<String> = vec![];
    if let Ok(mut st) = x.prepare("SELECT path FROM chat_recent_folder WHERE owner=? ORDER BY used_at DESC,ts DESC LIMIT 20") {
        if let Ok(rows) = st.query_map(params![owner], |r| r.get::<_, String>(0)) {
            out = rows.flatten().collect();
        }
    }
    if out.len() < limit {
        if let Ok(mut st) = x.prepare(
            "SELECT cwd FROM chat_session WHERE cwd!='' AND cwd!='/' AND (owner=? OR owner='') GROUP BY cwd ORDER BY MAX(updated_at) DESC LIMIT 20") {
            if let Ok(rows) = st.query_map(params![owner], |r| r.get::<_, String>(0)) {
                for p in rows.flatten() { if !out.contains(&p) { out.push(p); } }
            }
        }
    }
    let mut existing: Vec<String> = vec![];
    for p in out {
        if let Ok(v) = validate_folder(&p) {
            if !existing.contains(&v) { existing.push(v); }
            if existing.len() >= limit { break; }
        }
    }
    existing
}
pub(crate) fn default_folder(c: &Cfg, owner: &str) -> String {
    if let Some(first) = recent_folders(c, owner, 1).into_iter().next() { return first; }
    validate_folder(&home_dir()).unwrap_or_else(|_| home_dir())
}
fn resolve_cwd_notice(c: &Cfg, owner: &str, raw: &str) -> (String, String) {
    let raw = raw.trim();
    if !raw.is_empty() && raw != "/" {
        match validate_folder(raw) {
            Ok(v) => return (v, String::new()),
            Err(_) => {
                let cwd = default_folder(c, owner);
                return (cwd.clone(), format!("Folder {raw} no longer exists — this chat is now working in {cwd}."));
            }
        }
    }
    (default_folder(c, owner), String::new())
}
fn folders_payload(c: &Cfg, owner: &str) -> Value {
    json!({"username": username(), "home": home_dir(),
           "default": default_folder(c, owner),
           "recents": recent_folders(c, owner, 5).iter().map(|p| folder_info(p)).collect::<Vec<_>>()})
}

// ---------------------------------------------------------------------------
// Frame hub (services/chat/events.py, chat half)
// ---------------------------------------------------------------------------
struct Hub {
    seq: HashMap<String, i64>,
    rings: HashMap<String, VecDeque<Value>>,
    order: VecDeque<String>,
}
fn hub() -> &'static Mutex<Hub> {
    static HUB: OnceLock<Mutex<Hub>> = OnceLock::new();
    HUB.get_or_init(|| Mutex::new(Hub { seq: HashMap::new(), rings: HashMap::new(), order: VecDeque::new() }))
}
fn frame_tx() -> &'static tokio::sync::broadcast::Sender<Value> {
    static TX: OnceLock<tokio::sync::broadcast::Sender<Value>> = OnceLock::new();
    TX.get_or_init(|| tokio::sync::broadcast::channel(4096).0)
}
pub(crate) fn subscribe_frames() -> tokio::sync::broadcast::Receiver<Value> { frame_tx().subscribe() }
pub(crate) fn publish_frame(sid: &str, mut frame: Value) -> Value {
    let stored = {
        let mut h = hub().lock().unwrap();
        let n = h.seq.get(sid).copied().unwrap_or(0) + 1;
        h.seq.insert(sid.to_string(), n);
        if let Some(o) = frame.as_object_mut() {
            o.entry("sid").or_insert_with(|| json!(sid));
            o.insert("seq".into(), json!(n));
            o.entry("id").or_insert_with(|| json!(format!("{sid}:{n}")));
        }
        if !h.rings.contains_key(sid) {
            h.order.push_back(sid.to_string());
            while h.order.len() > 256 {
                if let Some(old) = h.order.pop_front() { h.rings.remove(&old); }
            }
        }
        let ring = h.rings.entry(sid.to_string()).or_default();
        ring.push_back(frame.clone());
        while ring.len() > 512 { ring.pop_front(); }
        frame
    };
    let _ = frame_tx().send(stored.clone());
    stored
}
pub(crate) fn publish_global(frame: Value) {
    // Dashboard-wide frames (sessions_changed, notification): no per-session
    // seq, delivered to every WS client by the integration hook.
    let _ = frame_tx().send(frame);
}
pub(crate) fn frames_since(sid: &str, after: i64) -> Vec<Value> {
    let h = hub().lock().unwrap();
    h.rings.get(sid).map(|r| r.iter()
        .filter(|f| f["seq"].as_i64().unwrap_or(0) > after).cloned().collect())
        .unwrap_or_default()
}
fn seed_seq(c: &Cfg, sid: &str) {
    ensure_schema(c);
    let max = conn(c).query_row("SELECT COALESCE(MAX(seq),0) FROM chat_event WHERE session_id=?",
        params![sid], |r| r.get::<_, i64>(0)).unwrap_or(0);
    if max > 0 {
        let mut h = hub().lock().unwrap();
        let cur = h.seq.entry(sid.to_string()).or_insert(0);
        if max > *cur { *cur = max; }
    }
}
pub(crate) fn notify_sessions_changed(sid: &str) {
    publish_global(json!({"t": "sessions_changed", "sid": sid}));
}

// ---------------------------------------------------------------------------
// Approval rules (services/chat/approval_rules.py + room safeguards matcher)
// ---------------------------------------------------------------------------
fn norm_tool(tool: &str) -> String {
    tool.trim().to_lowercase().replace('-', "_").replace(' ', "_")
}
pub(crate) fn is_secret_path(path: &str) -> bool {
    let p = path.replace('\\', "/");
    let seg: Vec<&str> = p.split('/').collect();
    for (i, part) in seg.iter().enumerate() {
        let part = *part;
        if part == ".ssh" || part == ".aws" || part == ".gnupg" { return true; }
        if part == ".env" || part.starts_with(".env.") { return true; }
        if i == seg.len() - 1 {
            if part == ".netrc" || part == "auth.json" || part == ".git-credentials" { return true; }
            for stem in ["id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"] {
                if part == stem || part.starts_with(&format!("{stem}.")) { return true; }
            }
            for ext in [".pem", ".key", ".p12", ".pfx", ".keystore"] {
                if part.ends_with(ext) { return true; }
            }
        }
        for stem in ["credential", "credentials", "secret", "secrets", "token", "tokens"] {
            if part == stem || part.starts_with(&format!("{stem}."))
                || part.starts_with(&format!("{stem}_")) || part.starts_with(&format!("{stem}/")) {
                return true;
            }
        }
    }
    false
}
fn action_args(payload: &Value) -> Value {
    if let Some(inp) = payload.get("input").filter(|v| v.is_object() && !v.as_object().unwrap().is_empty()) {
        return inp.clone();
    }
    let detail = payload["detail"].as_str().unwrap_or("");
    if detail.is_empty() { json!({}) } else { json!({"detail": detail}) }
}
fn action_detail(payload: &Value) -> String {
    let args = action_args(payload);
    for key in ["command", "file_path", "path", "url", "query", "pattern", "detail"] {
        if let Some(v) = args[key].as_str().filter(|v| !v.is_empty()) { return v.to_string(); }
    }
    if args.as_object().map(|o| o.is_empty()).unwrap_or(true) { String::new() }
    else { canonical_json(&args) }
}
fn canonical_json(v: &Value) -> String {
    // json.dumps(..., sort_keys=True) equivalent for the shapes rules store.
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            let parts: Vec<String> = keys.iter()
                .map(|k| format!("{}: {}", serde_json::to_string(k).unwrap(), canonical_json(&m[*k])))
                .collect();
            format!("{{{}}}", parts.join(", "))
        }
        Value::Array(a) => format!("[{}]", a.iter().map(canonical_json).collect::<Vec<_>>().join(", ")),
        other => other.to_string(),
    }
}
fn is_dangerous(payload: &Value) -> bool {
    let detail = action_detail(payload);
    if detail.is_empty() { return true; }
    let d = detail.as_str();
    let has_word = |w: &str| d.split(|c: char| !c.is_ascii_alphanumeric() && c != '_').any(|t| t == w);
    if has_word("rm") && d.split_whitespace().any(|t| {
        t.starts_with('-') && !t.starts_with("--") && t[1..].chars().any(|c| c == 'r' || c == 'f')
            && t[1..].chars().all(|c| c.is_ascii_alphabetic())
    }) { return true; }
    if d.contains("git") && has_word("push") && (d.contains("--force") || d.split_whitespace().any(|t| t == "-f")) { return true; }
    for w in ["mkfs", "fdisk", "wipefs", "shutdown", "reboot", "poweroff", "halt", "killall"] {
        if has_word(w) { return true; }
    }
    if has_word("dd") && d.contains("of=/dev/") { return true; }
    if (d.contains("curl") || d.contains("wget")) && d.contains('|')
        && (d.contains("sh") ) && d.split('|').nth(1).map(|t| {
            let t = t.trim().trim_start_matches("sudo ").trim();
            t.starts_with("sh") || t.starts_with("bash")
        }).unwrap_or(false) { return true; }
    if d.contains("chmod") && d.contains("777") { return true; }
    if d.contains("kill -9 -1") || d.contains("kill -9  -1") { return true; }
    if d.contains("> /dev/sd") || d.contains(">/dev/sd") || d.contains("> /dev/nvme")
        || d.contains(">/dev/nvme") || d.contains("> /dev/hd") || d.contains(">/dev/hd") { return true; }
    for tok in d.split(|c: char| c.is_whitespace() || c == '\'' || c == '"' || c == '=') {
        if !tok.is_empty() && is_secret_path(tok) { return true; }
    }
    false
}
fn command_of(args: &Value) -> String {
    for key in ["command", "cmd", "script", "argv"] {
        match &args[key] {
            Value::String(v) if !v.is_empty() => return v.clone(),
            Value::Array(a) if !a.is_empty() => {
                return a.iter().map(|v| v.as_str().unwrap_or("").to_string()).collect::<Vec<_>>().join(" ");
            }
            _ => {}
        }
    }
    String::new()
}
fn shlex_split(cmd: &str) -> Option<Vec<String>> {
    let mut out: Vec<String> = vec![];
    let mut cur = String::new();
    let mut chars = cmd.chars().peekable();
    let mut quote: Option<char> = None;
    let mut started = false;
    while let Some(ch) = chars.next() {
        match quote {
            Some('\'') => {
                if ch == '\'' { quote = None; } else { cur.push(ch); }
            }
            Some('"') => {
                if ch == '"' { quote = None; }
                else if ch == '\\' && matches!(chars.peek(), Some('"') | Some('\\') | Some('$') | Some('`')) {
                    cur.push(chars.next().unwrap());
                } else { cur.push(ch); }
            }
            _ => {
                if ch == '\'' || ch == '"' { quote = Some(ch); started = true; }
                else if ch == '\\' {
                    match chars.next() { Some(n) => { cur.push(n); started = true; } None => return None }
                } else if ch.is_whitespace() {
                    if started || !cur.is_empty() { out.push(std::mem::take(&mut cur)); started = false; }
                } else { cur.push(ch); started = true; }
            }
        }
    }
    if quote.is_some() { return None; }
    if started || !cur.is_empty() { out.push(cur); }
    Some(out)
}
fn shell_meta(cmd: &str) -> bool {
    cmd.chars().any(|c| ";&|><`$\n\r\\".contains(c))
}
fn rule_pattern(payload: &Value) -> Vec<String> {
    let args = action_args(payload);
    let command = command_of(&args);
    if !command.is_empty() {
        shlex_split(&command).unwrap_or_else(|| vec![command])
    } else {
        vec![canonical_json(&args)]
    }
}
fn create_rule(c: &Cfg, agent: &str, tool: &str, payload: &Value, cwd: &str) -> Option<Value> {
    if is_dangerous(payload) { return None; }
    ensure_schema(c);
    let pattern = rule_pattern(payload);
    let tool = norm_tool(tool);
    let id = format!("ar_{}", &uuid_hex()[..12]);
    let ts = now();
    let expires = ts + 30 * 24 * 3600;
    let detail = clip(&action_detail(payload), 2000);
    let x = conn(c);
    let _ = x.execute("DELETE FROM chat_approval_rule WHERE agent=? AND tool=? AND pattern=? AND cwd=?",
        params![agent, tool, serde_json::to_string(&pattern).unwrap(), cwd]);
    let cols = table_cols(&x, "chat_approval_rule");
    if cols.contains("action") {
        let _ = x.execute(
            "INSERT INTO chat_approval_rule(id,agent,tool,action,folder,pattern,detail,cwd,created_at,expires_at,last_used,use_count) VALUES(?,?,?,?,?,?,?,?,?,?,0,0)",
            params![id, agent, tool, detail, cwd, serde_json::to_string(&pattern).unwrap(), detail, cwd, ts, expires]);
    } else {
        let _ = x.execute(
            "INSERT INTO chat_approval_rule(id,agent,tool,pattern,detail,cwd,created_at,expires_at,last_used,use_count) VALUES(?,?,?,?,?,?,?,?,0,0)",
            params![id, agent, tool, serde_json::to_string(&pattern).unwrap(), detail, cwd, ts, expires]);
    }
    Some(json!({"id": id, "agent": agent, "tool": tool, "pattern": pattern, "detail": detail,
                "cwd": cwd, "created_at": ts, "expires_at": expires, "last_used": 0, "use_count": 0}))
}
fn list_rules(c: &Cfg) -> Vec<Value> {
    ensure_schema(c);
    let x = conn(c);
    let _ = x.execute("DELETE FROM chat_approval_rule WHERE expires_at<=?", params![now()]);
    drop(x);
    rows_json(c, "SELECT id,agent,tool,pattern,detail,cwd,created_at,expires_at,last_used,use_count FROM chat_approval_rule ORDER BY created_at DESC")
        .into_iter().map(|mut r| {
            let parsed: Value = serde_json::from_str(r["pattern"].as_str().unwrap_or("[]")).unwrap_or(json!([]));
            r["pattern"] = parsed;
            r
        }).collect()
}
pub(crate) fn match_rule(c: &Cfg, agent: &str, tool: &str, payload: &Value, cwd: &str) -> Option<Value> {
    if is_dangerous(payload) { return None; }
    let args = action_args(payload);
    let command = command_of(&args);
    let tokens: Vec<String> = if !command.is_empty() {
        if shell_meta(&command) { return None; }
        shlex_split(&command)?
    } else {
        vec![canonical_json(&args)]
    };
    for rule in list_rules(c) {
        if rule["agent"].as_str().unwrap_or("") != agent { continue; }
        if norm_tool(rule["tool"].as_str().unwrap_or("")) != norm_tool(tool) { continue; }
        if rule["expires_at"].as_i64().unwrap_or(0) <= now() { continue; }
        // Lexical resolve compare, like safeguards._resolve.
        let norm = |p: &str| -> String {
            let p = expanduser(p);
            let abs = if p.starts_with('/') { p } else { format!("/{p}") };
            let mut parts: Vec<&str> = vec![];
            for part in abs.split('/') {
                match part { "" | "." => {}, ".." => { parts.pop(); } x => parts.push(x) }
            }
            format!("/{}", parts.join("/"))
        };
        if norm(cwd) != norm(rule["cwd"].as_str().unwrap_or("")) { continue; }
        let pattern: Vec<String> = rule["pattern"].as_array().map(|a| a.iter().map(|v| s(v)).collect()).unwrap_or_default();
        if pattern.len() != tokens.len() { continue; }
        let ok = pattern.iter().zip(&tokens).all(|(want, got)| {
            if want == "*" { !got.is_empty() && !shell_meta(got) && !got.starts_with('-') }
            else { want == got }
        });
        if ok {
            let x = conn(c);
            let _ = x.execute("UPDATE chat_approval_rule SET last_used=?,use_count=use_count+1 WHERE id=?",
                params![now(), rule["id"].as_str().unwrap_or("")]);
            return Some(rule);
        }
    }
    None
}
fn approval_summary(payload: &Value) -> (String, String, String, String) {
    let tool = payload["display_name"].as_str().filter(|v| !v.is_empty())
        .or_else(|| payload["tool_name"].as_str()).unwrap_or("tool").to_string();
    let inp = &payload["input"];
    let mut detail = payload["detail"].as_str().unwrap_or("").to_string();
    if inp.is_object() {
        for key in ["command", "file_path", "path", "url", "query", "pattern"] {
            if let Some(v) = inp[key].as_str().filter(|v| !v.is_empty()) { detail = v.to_string(); break; }
        }
        if detail.is_empty() && !inp.as_object().unwrap().is_empty() {
            detail = clip(&inp.to_string(), 20000);
        }
    }
    let description = payload["description"].as_str().unwrap_or("");
    let title = if description.is_empty() { tool.clone() } else { format!("{tool}: {description}") };
    (tool, clip(&title, 300), clip(&detail, 20000),
     clip(payload["decision_reason"].as_str().unwrap_or(""), 300))
}

// ---------------------------------------------------------------------------
// Attachments (services/chat/attachments.py): JSON base64 in, files under
// DATA_DIR/chat-attachments/<uuid-hex>.<ext> + <id>.json sidecar.
// ---------------------------------------------------------------------------
const MAX_IMAGE_BYTES: usize = 8 * 1024 * 1024;
const MAX_VIDEO_BYTES: usize = 25 * 1024 * 1024;
fn attach_dir(c: &Cfg) -> PathBuf {
    let d = c.data.join("chat-attachments");
    let _ = std::fs::create_dir_all(&d);
    let _ = std::fs::set_permissions(&d, std::fs::Permissions::from_mode(0o700));
    d
}
fn sniff(data: &[u8]) -> Option<(&'static str, &'static str, &'static str)> {
    if data.starts_with(b"\x89PNG\r\n\x1a\n") { return Some(("image", "image/png", "png")); }
    if data.starts_with(b"\xff\xd8\xff") { return Some(("image", "image/jpeg", "jpg")); }
    if data.len() >= 6 && (&data[..6] == b"GIF87a" || &data[..6] == b"GIF89a") { return Some(("image", "image/gif", "gif")); }
    if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WEBP" { return Some(("image", "image/webp", "webp")); }
    if data.starts_with(b"ID3") || data.starts_with(b"\xff\xfb") || data.starts_with(b"\xff\xf3") || data.starts_with(b"\xff\xf2") {
        return Some(("audio", "audio/mpeg", "mp3"));
    }
    if data.len() >= 12 && &data[..4] == b"RIFF" && &data[8..12] == b"WAVE" { return Some(("audio", "audio/wav", "wav")); }
    if data.starts_with(b"OggS") { return Some(("audio", "audio/ogg", "ogg")); }
    if data.starts_with(b"\x1a\x45\xdf\xa3") { return Some(("video", "video/webm", "webm")); }
    if data.len() > 12 && &data[4..8] == b"ftyp" {
        if &data[8..10] == b"qt" { return Some(("video", "video/quicktime", "mov")); }
        return Some(("video", "video/mp4", "mp4"));
    }
    None
}
fn which(name: &str) -> Option<String> {
    if name.contains('/') {
        return if is_executable(FsPath::new(name)) { Some(name.to_string()) } else { None };
    }
    let mut dirs: Vec<String> = envs("PATH", "").split(':').map(|v| v.to_string()).collect();
    let home = home_dir();
    for d in [".local/bin", ".opencode/bin", ".bun/bin", ".npm-global/bin",
              ".hermes/hermes-agent/venv/bin", ".hermes/bin", "bin", ".cargo/bin"] {
        dirs.push(format!("{home}/{d}"));
    }
    dirs.push("/usr/local/bin".into());
    dirs.push("/usr/local/lib/hermes-agent/.hermes/bin".into());
    for d in dirs {
        if d.is_empty() { continue; }
        let cand = PathBuf::from(&d).join(name);
        if is_executable(&cand) { return Some(cand.display().to_string()); }
    }
    None
}
fn is_executable(p: &FsPath) -> bool {
    std::fs::metadata(p).map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0).unwrap_or(false)
}
fn run_cmd(cmd: &[String], timeout_s: u64) -> bool {
    let Some((exe, args)) = cmd.split_first() else { return false };
    let mut child = match std::process::Command::new(exe).args(args)
        .stdout(std::process::Stdio::null()).stderr(std::process::Stdio::null()).spawn() {
        Ok(c) => c, Err(_) => return false,
    };
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    loop {
        match child.try_wait() {
            Ok(Some(st)) => return st.success(),
            Ok(None) => {
                if std::time::Instant::now() > deadline { let _ = child.kill(); return false; }
                std::thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(_) => return false,
        }
    }
}
fn extract_frames(c: &Cfg, path: &FsPath, aid: &str) -> Vec<String> {
    let Some(ffmpeg) = which("ffmpeg") else { return vec![] };
    let dur = which("ffprobe").and_then(|probe| {
        std::process::Command::new(probe)
            .args(["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0"])
            .arg(path).output().ok()
            .and_then(|o| String::from_utf8_lossy(&o.stdout).trim().parse::<f64>().ok())
    }).unwrap_or(0.0).max(0.0);
    let stamps: Vec<f64> = if dur > 1.0 { vec![dur * 0.1, dur * 0.37, dur * 0.63, dur * 0.9] } else { vec![0.0] };
    let mut frames = vec![];
    for (i, ts) in stamps.iter().enumerate() {
        let name = format!("{aid}.frame{i}.jpg");
        let out = attach_dir(c).join(&name);
        let ok = run_cmd(&[ffmpeg.clone(), "-y".into(), "-v".into(), "error".into(),
            "-ss".into(), format!("{ts:.2}"), "-i".into(), path.display().to_string(),
            "-frames:v".into(), "1".into(), "-vf".into(), "scale='min(1024,iw)':-2".into(),
            "-q:v".into(), "4".into(), out.display().to_string()], 60);
        if ok && std::fs::metadata(&out).map(|m| m.len() > 0).unwrap_or(false) {
            frames.push(name);
        } else {
            let _ = std::fs::remove_file(&out);
        }
    }
    frames
}
fn normalise_image(c: &Cfg, path: &FsPath, aid: &str) -> String {
    let Some(ffmpeg) = which("ffmpeg") else { return String::new() };
    let name = format!("{aid}.delivery.jpg");
    let out = attach_dir(c).join(&name);
    let ok = run_cmd(&[ffmpeg, "-y".into(), "-v".into(), "error".into(),
        "-i".into(), path.display().to_string(), "-vf".into(), "scale='min(1568,iw)':-2".into(),
        "-q:v".into(), "5".into(), out.display().to_string()], 60);
    if ok && std::fs::metadata(&out).map(|m| m.len() > 0 && m.len() <= 4_500_000).unwrap_or(false) {
        name
    } else {
        let _ = std::fs::remove_file(&out);
        String::new()
    }
}
fn attachment_public(meta: &Value) -> Value {
    json!({"id": meta["id"], "kind": meta["kind"], "mime": meta["mime"], "name": meta["name"],
           "size": meta["size"], "frames": meta["frames"].as_array().map(|a| a.len()).unwrap_or(0),
           "note": meta["note"], "url": format!("/api/chat/attachments/{}", s(&meta["id"]))})
}
pub(crate) fn store_upload(c: &Cfg, owner: &str, filename: &str, data_b64: &str) -> Result<Value, String> {
    if owner.is_empty() { return Err("not signed in".into()); }
    if data_b64.len() > (MAX_VIDEO_BYTES * 4 / 3) + 1024 {
        return Err(format!("file too large (max {}MB video, {}MB image)",
            MAX_VIDEO_BYTES / (1024 * 1024), MAX_IMAGE_BYTES / (1024 * 1024)));
    }
    let data = B64STD.decode(data_b64).map_err(|_| "upload was not valid base64".to_string())?;
    if data.is_empty() { return Err("empty file".into()); }
    let (kind, mime, ext) = sniff(&data).ok_or_else(|| {
        "unsupported file type — attach a PNG, JPEG, GIF or WebP image, an MP4, MOV or WebM video, or an MP3, WAV or OGG voice note".to_string()
    })?;
    let cap = if kind == "image" { MAX_IMAGE_BYTES } else { MAX_VIDEO_BYTES };
    if data.len() > cap {
        return Err(format!("{kind} too large ({}MB, max {}MB)",
            data.len() / (1024 * 1024), cap / (1024 * 1024)));
    }
    let aid = uuid_hex();
    let dir = attach_dir(c);
    let path = dir.join(format!("{aid}.{ext}"));
    std::fs::write(&path, &data).map_err(|e| e.to_string())?;
    let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
    let name = FsPath::new(filename).file_name().map(|n| n.to_string_lossy().trim().chars().take(120).collect::<String>())
        .filter(|n| !n.is_empty()).unwrap_or_else(|| "attachment".into());
    let mut meta = json!({"id": aid, "owner": owner, "kind": kind, "mime": mime, "ext": ext,
        "name": name, "size": data.len(), "created_at": now(), "frames": [], "delivery": "", "note": ""});
    if kind == "video" {
        let frames = extract_frames(c, &path, &aid);
        if !frames.is_empty() {
            meta["note"] = json!(format!("video: {} frame(s) extracted and sent as images (no harness here takes native video)", frames.len()));
        } else {
            meta["note"] = json!("video stored, but frame extraction failed (ffmpeg unavailable or unreadable video); the agent receives the file path only");
        }
        meta["frames"] = json!(frames);
    } else if data.len() > 4_500_000 {
        let delivery = normalise_image(c, &path, &aid);
        if delivery.is_empty() {
            meta["note"] = json!("large image could not be downscaled; the harness may reject it");
        }
        meta["delivery"] = json!(delivery);
    }
    std::fs::write(dir.join(format!("{aid}.json")), meta.to_string()).map_err(|e| e.to_string())?;
    Ok(attachment_public(&meta))
}
pub(crate) fn load_attachment(c: &Cfg, aid: &str, owner: &str) -> Option<Value> {
    if aid.len() != 32 || !aid.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
        return None;
    }
    let raw = std::fs::read_to_string(attach_dir(c).join(format!("{aid}.json"))).ok()?;
    let meta: Value = serde_json::from_str(&raw).ok()?;
    if !meta.is_object() || meta["owner"].as_str().unwrap_or("") != owner { return None; }
    Some(meta)
}
fn delivery_record(c: &Cfg, meta: &Value) -> Value {
    let dir = attach_dir(c);
    let file = dir.join(format!("{}.{}", s(&meta["id"]), s(&meta["ext"])));
    let mut images: Vec<Value> = vec![];
    if meta["kind"].as_str() == Some("image") {
        let delivery = meta["delivery"].as_str().unwrap_or("");
        if !delivery.is_empty() {
            images.push(json!({"path": dir.join(delivery).display().to_string(), "mime": "image/jpeg"}));
        } else {
            images.push(json!({"path": file.display().to_string(), "mime": meta["mime"]}));
        }
    } else if let Some(frames) = meta["frames"].as_array() {
        for f in frames {
            images.push(json!({"path": dir.join(s(f)).display().to_string(), "mime": "image/jpeg"}));
        }
    }
    json!({"id": meta["id"], "kind": meta["kind"], "name": meta["name"], "mime": meta["mime"],
           "path": file.display().to_string(), "images": images, "note": meta["note"]})
}
pub(crate) fn resolve_attachments(c: &Cfg, ids: &[String], owner: &str) -> Result<Vec<Value>, String> {
    if ids.len() > 4 { return Err("at most 4 attachments per message".into()); }
    let mut out = vec![];
    for aid in ids {
        let meta = load_attachment(c, aid, owner)
            .ok_or_else(|| "unknown attachment (upload it again)".to_string())?;
        out.push(delivery_record(c, &meta));
    }
    Ok(out)
}
fn attachment_marker(rec: &Value) -> String {
    format!("[[attachment:{}:{}:{}]]", s(&rec["id"]), s(&rec["kind"]), s(&rec["name"]))
}
fn harness_note(records: &[Value]) -> String {
    let mut lines = vec![];
    for r in records {
        if r["kind"].as_str() == Some("video") {
            let n = r["images"].as_array().map(|a| a.len()).unwrap_or(0);
            if n > 0 {
                lines.push(format!("[Attached video {:?}: no native video input here, so {n} frame(s) extracted from it are attached as images, in order.]", s(&r["name"])));
            } else {
                lines.push(format!("[Attached video {:?} saved at {}; frame extraction failed, so no frames are attached.]", s(&r["name"]), s(&r["path"])));
            }
        }
    }
    lines.join("\n")
}
fn capabilities() -> Value {
    json!({
        "voice": {"browser_speech": true, "server_transcription": false,
            "reason": "No server transcriber is installed (no whisper, no proxy audio endpoint), so dictation needs a browser with Web Speech recognition (Chrome/Edge) on a secure context (https or localhost)."},
        "image": {"claude": "native base64 image block (stream-json input)",
                  "codex": "native localImage input (app-server); -i on exec fallback",
                  "hermes": "native ACP image block (promptCapabilities.image)",
                  "opencode": "native file attachment (-f)",
                  "pi": "saved file named in the prompt (Pi opens it with its read tool)"},
        "video": {"ffmpeg": which("ffmpeg").is_some(),
                  "claude": "extracted frames as images", "codex": "extracted frames as images",
                  "hermes": "extracted frames as images", "opencode": "extracted frames as images",
                  "pi": "extracted frames named in the prompt"},
        "limits": {"max_image_bytes": MAX_IMAGE_BYTES, "max_video_bytes": MAX_VIDEO_BYTES, "max_per_message": 4}
    })
}

// ---------------------------------------------------------------------------
// Web Push crypto, in-file (no new crates in this lane's scope):
// P-256 (Jacobian, double-and-add field mul), ECDSA sign, ECDH,
// AES-128-GCM, HKDF-HMAC-SHA256. Verified against RFC 8291 §5 in tests.
// ---------------------------------------------------------------------------
type U256 = [u64; 4]; // little-endian limbs
const P256_P: U256 = [0xffffffffffffffff, 0x00000000ffffffff, 0x0000000000000000, 0xffffffff00000001];
const P256_N: U256 = [0xf3b9cac2fc632551, 0xbce6faada7179e84, 0xffffffffffffffff, 0xffffffff00000000];
const P256_B: U256 = [0x3bce3c3e27d2604b, 0x651d06b0cc53b0f6, 0xb3ebbd55769886bc, 0x5ac635d8aa3a93e7];
const P256_GX: U256 = [0xf4a13945d898c296, 0x77037d812deb33a0, 0xf8bce6e563a440f2, 0x6b17d1f2e12c4247];
const P256_GY: U256 = [0xcbb6406837bf51f5, 0x2bce33576b315ece, 0x8ee7eb4a7c0f9e16, 0x4fe342e2fe1a7f9b];
fn u256_from_bytes(b: &[u8]) -> U256 {
    let mut out = [0u64; 4];
    for (i, byte) in b.iter().rev().take(32).enumerate() {
        out[i / 8] |= (*byte as u64) << (8 * (i % 8));
    }
    out
}
fn u256_to_bytes(v: &U256) -> [u8; 32] {
    let mut out = [0u8; 32];
    for i in 0..32 { out[31 - i] = (v[i / 8] >> (8 * (i % 8))) as u8; }
    out
}
fn u256_cmp(a: &U256, b: &U256) -> std::cmp::Ordering {
    for i in (0..4).rev() {
        if a[i] != b[i] { return a[i].cmp(&b[i]); }
    }
    std::cmp::Ordering::Equal
}
fn u256_add_raw(a: &U256, b: &U256) -> (U256, u64) {
    let mut out = [0u64; 4];
    let mut carry = 0u128;
    for i in 0..4 {
        let t = a[i] as u128 + b[i] as u128 + carry;
        out[i] = t as u64;
        carry = t >> 64;
    }
    (out, carry as u64)
}
fn u256_sub_raw(a: &U256, b: &U256) -> (U256, bool) {
    let mut out = [0u64; 4];
    let mut borrow = false;
    for i in 0..4 {
        let (t, b1) = a[i].overflowing_sub(b[i]);
        let (t, b2) = t.overflowing_sub(borrow as u64);
        out[i] = t;
        borrow = b1 || b2;
    }
    (out, borrow)
}
fn addmod(a: &U256, b: &U256, m: &U256) -> U256 {
    let (sum, carry) = u256_add_raw(a, b);
    if carry > 0 || u256_cmp(&sum, m) != std::cmp::Ordering::Less {
        u256_sub_raw(&sum, m).0
    } else { sum }
}
fn submod(a: &U256, b: &U256, m: &U256) -> U256 {
    let (diff, borrow) = u256_sub_raw(a, b);
    if borrow { u256_add_raw(&diff, m).0 } else { diff }
}
fn mulmod(a: &U256, b: &U256, m: &U256) -> U256 {
    // Double-and-add: 256 addmods, plenty fast for push-rate signing.
    let mut result = [0u64; 4];
    let mut cur = *a;
    for i in 0..256 {
        if (b[i / 64] >> (i % 64)) & 1 == 1 { result = addmod(&result, &cur, m); }
        cur = addmod(&cur, &cur, m);
    }
    result
}
fn powmod(base: &U256, exp: &U256, m: &U256) -> U256 {
    let mut result = [1u64, 0, 0, 0];
    let mut cur = *base;
    for i in 0..256 {
        if (exp[i / 64] >> (i % 64)) & 1 == 1 { result = mulmod(&result, &cur, m); }
        cur = mulmod(&cur, &cur, m);
    }
    result
}
fn invmod(a: &U256, m: &U256) -> U256 {
    let exp = u256_sub_raw(m, &[2, 0, 0, 0]).0;
    powmod(a, &exp, m)
}
#[derive(Clone, Copy)]
struct Jac { x: U256, y: U256, z: U256 }
fn jac_double(p: &Jac) -> Jac {
    if p.z == [0; 4] || p.y == [0; 4] { return Jac { x: [0; 4], y: [1, 0, 0, 0], z: [0; 4] }; }
    let m = &P256_P;
    let yy = mulmod(&p.y, &p.y, m);
    let s = mulmod(&[4, 0, 0, 0], &mulmod(&p.x, &yy, m), m);
    let zz = mulmod(&p.z, &p.z, m);
    // M = 3(X - Z^2)(X + Z^2)  (a = -3)
    let mm = mulmod(&[3, 0, 0, 0], &mulmod(&submod(&p.x, &zz, m), &addmod(&p.x, &zz, m), m), m);
    let x = submod(&mulmod(&mm, &mm, m), &addmod(&s, &s, m), m);
    let yyyy = mulmod(&yy, &yy, m);
    let y = submod(&mulmod(&mm, &submod(&s, &x, m), m),
                   &mulmod(&[8, 0, 0, 0], &yyyy, m), m);
    let z = mulmod(&addmod(&p.y, &p.y, m), &p.z, m);
    Jac { x, y, z }
}
fn jac_add(p: &Jac, q: &Jac) -> Jac {
    if p.z == [0; 4] { return *q; }
    if q.z == [0; 4] { return *p; }
    let m = &P256_P;
    let z1z1 = mulmod(&p.z, &p.z, m);
    let z2z2 = mulmod(&q.z, &q.z, m);
    let u1 = mulmod(&p.x, &z2z2, m);
    let u2 = mulmod(&q.x, &z1z1, m);
    let s1 = mulmod(&mulmod(&p.y, &q.z, m), &z2z2, m);
    let s2 = mulmod(&mulmod(&q.y, &p.z, m), &z1z1, m);
    if u1 == u2 {
        if s1 != s2 { return Jac { x: [0; 4], y: [1, 0, 0, 0], z: [0; 4] }; }
        return jac_double(p);
    }
    let h = submod(&u2, &u1, m);
    let r = submod(&s2, &s1, m);
    let hh = mulmod(&h, &h, m);
    let hhh = mulmod(&h, &hh, m);
    let x = submod(&submod(&mulmod(&r, &r, m), &hhh, m),
                   &mulmod(&[2, 0, 0, 0], &mulmod(&u1, &hh, m), m), m);
    let y = submod(&mulmod(&r, &submod(&mulmod(&u1, &hh, m), &x, m), m),
                   &mulmod(&s1, &hhh, m), m);
    let z = mulmod(&mulmod(&h, &p.z, m), &q.z, m);
    Jac { x, y, z }
}
fn jac_mul(k: &U256, p: &Jac) -> Jac {
    let mut result = Jac { x: [0; 4], y: [1, 0, 0, 0], z: [0; 4] };
    for i in (0..256).rev() {
        result = jac_double(&result);
        if (k[i / 64] >> (i % 64)) & 1 == 1 { result = jac_add(&result, p); }
    }
    result
}
fn jac_affine(p: &Jac) -> Option<(U256, U256)> {
    if p.z == [0; 4] { return None; }
    let m = &P256_P;
    let zinv = invmod(&p.z, m);
    let zinv2 = mulmod(&zinv, &zinv, m);
    let zinv3 = mulmod(&zinv2, &zinv, m);
    Some((mulmod(&p.x, &zinv2, m), mulmod(&p.y, &zinv3, m)))
}
fn p256_public(priv_scalar: &U256) -> [u8; 65] {
    let g = Jac { x: P256_GX, y: P256_GY, z: [1, 0, 0, 0] };
    let (x, y) = jac_affine(&jac_mul(priv_scalar, &g)).unwrap();
    let mut out = [0u8; 65];
    out[0] = 4;
    out[1..33].copy_from_slice(&u256_to_bytes(&x));
    out[33..65].copy_from_slice(&u256_to_bytes(&y));
    out
}
fn p256_ecdh(priv_scalar: &U256, peer_public: &[u8]) -> Option<[u8; 32]> {
    if peer_public.len() != 65 || peer_public[0] != 4 { return None; }
    let x = u256_from_bytes(&peer_public[1..33]);
    let y = u256_from_bytes(&peer_public[33..65]);
    if u256_cmp(&x, &P256_P) != std::cmp::Ordering::Less
        || u256_cmp(&y, &P256_P) != std::cmp::Ordering::Less { return None; }
    // On-curve check: y^2 == x^3 - 3x + b (mod p).
    let m = &P256_P;
    let lhs = mulmod(&y, &y, m);
    let rhs = addmod(&submod(&mulmod(&mulmod(&x, &x, m), &x, m),
                             &mulmod(&[3, 0, 0, 0], &x, m), m), &P256_B, m);
    if lhs != rhs { return None; }
    let q = Jac { x, y, z: [1, 0, 0, 0] };
    let (sx, _) = jac_affine(&jac_mul(priv_scalar, &q))?;
    Some(u256_to_bytes(&sx))
}
fn random_scalar() -> U256 {
    loop {
        let raw = URL_SAFE_NO_PAD.decode(token()).unwrap_or_default();
        if raw.len() < 32 { continue; }
        let v = u256_from_bytes(&raw[..32]);
        if v != [0; 4] && u256_cmp(&v, &P256_N) == std::cmp::Ordering::Less { return v; }
    }
}
fn ecdsa_sign(priv_scalar: &U256, digest: &[u8; 32]) -> [u8; 64] {
    let z = u256_from_bytes(digest);
    let z = if u256_cmp(&z, &P256_N) == std::cmp::Ordering::Less { z } else { submod(&z, &P256_N, &P256_N) };
    loop {
        let k = random_scalar();
        let g = Jac { x: P256_GX, y: P256_GY, z: [1, 0, 0, 0] };
        let (x, _) = jac_affine(&jac_mul(&k, &g)).unwrap();
        let r = if u256_cmp(&x, &P256_N) == std::cmp::Ordering::Less { x } else { submod(&x, &P256_N, &P256_N) };
        if r == [0; 4] { continue; }
        let s = mulmod(&invmod(&k, &P256_N),
                       &addmod(&z, &mulmod(&r, priv_scalar, &P256_N), &P256_N), &P256_N);
        if s == [0; 4] { continue; }
        let mut out = [0u8; 64];
        out[..32].copy_from_slice(&u256_to_bytes(&r));
        out[32..].copy_from_slice(&u256_to_bytes(&s));
        return out;
    }
}
fn hmac_sha256(key: &[u8], data: &[u8]) -> [u8; 32] {
    let mut k = [0u8; 64];
    if key.len() > 64 {
        k[..32].copy_from_slice(&Sha256::digest(key));
    } else {
        k[..key.len()].copy_from_slice(key);
    }
    let ipad: Vec<u8> = k.iter().map(|b| b ^ 0x36).collect();
    let opad: Vec<u8> = k.iter().map(|b| b ^ 0x5c).collect();
    let inner = Sha256::digest([ipad.as_slice(), data].concat());
    Sha256::digest([opad.as_slice(), inner.as_slice()].concat()).into()
}
fn hkdf_sha256(salt: &[u8], ikm: &[u8], info: &[u8], len: usize) -> Vec<u8> {
    let prk = hmac_sha256(salt, ikm);
    let mut out: Vec<u8> = vec![];
    let mut t: Vec<u8> = vec![];
    let mut counter = 1u8;
    while out.len() < len {
        let mut data = t.clone();
        data.extend_from_slice(info);
        data.push(counter);
        t = hmac_sha256(&prk, &data).to_vec();
        out.extend_from_slice(&t);
        counter += 1;
    }
    out.truncate(len);
    out
}
// AES-128 block encryption (S-box derived, no table to mistype).
fn gf_mul(mut a: u8, mut b: u8) -> u8 {
    let mut r = 0u8;
    while b > 0 {
        if b & 1 == 1 { r ^= a; }
        a = if a & 0x80 != 0 { (a << 1) ^ 0x1b } else { a << 1 };
        b >>= 1;
    }
    r
}
fn aes_sbox(x: u8) -> u8 {
    let inv = if x == 0 { 0 } else {
        let mut r = 1u8;
        let mut base = x;
        let mut e = 254u16;
        while e > 0 {
            if e & 1 == 1 { r = gf_mul(r, base); }
            base = gf_mul(base, base);
            e >>= 1;
        }
        r
    };
    inv ^ inv.rotate_left(1) ^ inv.rotate_left(2) ^ inv.rotate_left(3) ^ inv.rotate_left(4) ^ 0x63
}
fn aes128_encrypt(key: &[u8; 16], block: &[u8; 16]) -> [u8; 16] {
    let mut w = [[0u8; 4]; 44];
    for i in 0..4 { w[i] = [key[4 * i], key[4 * i + 1], key[4 * i + 2], key[4 * i + 3]]; }
    let mut rcon = 1u8;
    for i in 4..44 {
        let mut t = w[i - 1];
        if i % 4 == 0 {
            t = [aes_sbox(t[1]) ^ rcon, aes_sbox(t[2]), aes_sbox(t[3]), aes_sbox(t[0])];
            rcon = gf_mul(rcon, 2);
        }
        for j in 0..4 { w[i][j] = w[i - 4][j] ^ t[j]; }
    }
    let mut st = *block;
    let add_rk = |st: &mut [u8; 16], round: usize| {
        for i in 0..16 { st[i] ^= w[round * 4 + i / 4][i % 4]; }
    };
    add_rk(&mut st, 0);
    for round in 1..10 {
        for b in st.iter_mut() { *b = aes_sbox(*b); }
        let old = st;
        for r in 0..4 { for c in 0..4 { st[c * 4 + r] = old[((c + r) % 4) * 4 + r]; } }
        for c in 0..4 {
            let a = [st[c * 4], st[c * 4 + 1], st[c * 4 + 2], st[c * 4 + 3]];
            st[c * 4] = gf_mul(a[0], 2) ^ gf_mul(a[1], 3) ^ a[2] ^ a[3];
            st[c * 4 + 1] = a[0] ^ gf_mul(a[1], 2) ^ gf_mul(a[2], 3) ^ a[3];
            st[c * 4 + 2] = a[0] ^ a[1] ^ gf_mul(a[2], 2) ^ gf_mul(a[3], 3);
            st[c * 4 + 3] = gf_mul(a[0], 3) ^ a[1] ^ a[2] ^ gf_mul(a[3], 2);
        }
        add_rk(&mut st, round);
    }
    for b in st.iter_mut() { *b = aes_sbox(*b); }
    let old = st;
    for r in 0..4 { for c in 0..4 { st[c * 4 + r] = old[((c + r) % 4) * 4 + r]; } }
    add_rk(&mut st, 10);
    st
}
fn ghash_mul(x: &[u8; 16], y: &[u8; 16]) -> [u8; 16] {
    // GHASH field multiply (bit-reflected polynomial).
    let mut z = [0u8; 16];
    let mut v = *y;
    for i in 0..128 {
        if (x[i / 8] >> (7 - (i % 8))) & 1 == 1 {
            for j in 0..16 { z[j] ^= v[j]; }
        }
        let lsb = v[15] & 1;
        for j in (1..16).rev() { v[j] = (v[j] >> 1) | (v[j - 1] << 7); }
        v[0] >>= 1;
        if lsb == 1 { v[0] ^= 0xe1; }
    }
    z
}
fn aes128_gcm_encrypt(key: &[u8; 16], nonce: &[u8; 12], plaintext: &[u8]) -> Vec<u8> {
    let h = aes128_encrypt(key, &[0u8; 16]);
    let mut j0 = [0u8; 16];
    j0[..12].copy_from_slice(nonce);
    j0[15] = 1;
    let mut out: Vec<u8> = vec![];
    let mut counter = j0;
    for chunk in plaintext.chunks(16) {
        // inc32
        let n = u32::from_be_bytes([counter[12], counter[13], counter[14], counter[15]]).wrapping_add(1);
        counter[12..16].copy_from_slice(&n.to_be_bytes());
        let ks = aes128_encrypt(key, &counter);
        out.extend(chunk.iter().zip(&ks).map(|(a, b)| a ^ b));
    }
    // GHASH over ciphertext (no AAD) + length block.
    let mut y = [0u8; 16];
    for chunk in out.chunks(16) {
        let mut block = [0u8; 16];
        block[..chunk.len()].copy_from_slice(chunk);
        for j in 0..16 { y[j] ^= block[j]; }
        y = ghash_mul(&y, &h);
    }
    let mut len_block = [0u8; 16];
    len_block[8..16].copy_from_slice(&((plaintext.len() as u64) * 8).to_be_bytes());
    for j in 0..16 { y[j] ^= len_block[j]; }
    y = ghash_mul(&y, &h);
    let s = aes128_encrypt(key, &j0);
    let tag: Vec<u8> = y.iter().zip(&s).map(|(a, b)| a ^ b).collect();
    out.extend_from_slice(&tag);
    out
}
fn b64url_decode(v: &str) -> Option<Vec<u8>> {
    let mut t = v.trim().trim_end_matches('=').replace('-', "+").replace('_', "/");
    while t.len() % 4 != 0 { t.push('='); }
    B64STD.decode(t).ok()
}
fn b64url_encode(b: &[u8]) -> String { URL_SAFE_NO_PAD.encode(b) }
fn encrypt_push_payload(plaintext: &[u8], ua_public: &[u8], auth_secret: &[u8],
                        salt: &[u8; 16], ephemeral: &U256) -> Option<Vec<u8>> {
    // RFC 8291 aes128gcm, single record.
    if plaintext.len() > 3993 { return None; }
    let as_public = p256_public(ephemeral);
    let shared = p256_ecdh(ephemeral, ua_public)?;
    let mut info = b"WebPush: info\x00".to_vec();
    info.extend_from_slice(ua_public);
    info.extend_from_slice(&as_public);
    let ikm = hkdf_sha256(auth_secret, &shared, &info, 32);
    let cek = hkdf_sha256(salt, &ikm, b"Content-Encoding: aes128gcm\x00", 16);
    let nonce = hkdf_sha256(salt, &ikm, b"Content-Encoding: nonce\x00", 12);
    let mut pt = plaintext.to_vec();
    pt.push(2); // last-record delimiter
    let mut cek_arr = [0u8; 16];
    cek_arr.copy_from_slice(&cek);
    let mut nonce_arr = [0u8; 12];
    nonce_arr.copy_from_slice(&nonce);
    let ciphertext = aes128_gcm_encrypt(&cek_arr, &nonce_arr, &pt);
    let mut out = salt.to_vec();
    out.extend_from_slice(&4096u32.to_be_bytes());
    out.push(65);
    out.extend_from_slice(&as_public);
    out.extend_from_slice(&ciphertext);
    Some(out)
}

// ---------------------------------------------------------------------------
// Web Push (services/chat/push.py): subscriptions, VAPID, send.
// ---------------------------------------------------------------------------
const PUSH_HOSTS: [&str; 3] = ["web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com"];
fn validate_subscription(endpoint: &str, p256dh: &str, auth: &str) -> Result<(), String> {
    if endpoint.is_empty() || endpoint.len() > 2048 { return Err("bad endpoint".into()); }
    let Some(rest) = endpoint.strip_prefix("https://") else {
        return Err("endpoint must be https".into());
    };
    let authority = rest.split('/').next().unwrap_or("");
    if authority.contains('@') { return Err("endpoint must be https".into()); }
    let (host, port) = match authority.rsplit_once(':') {
        Some((h, p)) if p.bytes().all(|b| b.is_ascii_digit()) && !p.is_empty() => (h, Some(p)),
        _ => (authority, None),
    };
    if let Some(p) = port { if p != "443" { return Err("endpoint port not allowed".into()); } }
    let host = host.to_lowercase();
    if !PUSH_HOSTS.contains(&host.as_str()) && !host.ends_with(".notify.windows.com") {
        return Err("unknown push service".into());
    }
    let ua = b64url_decode(p256dh).ok_or("bad subscription keys")?;
    let secret = b64url_decode(auth).ok_or("bad subscription keys")?;
    if ua.len() != 65 || ua[0] != 4 { return Err("bad p256dh key".into()); }
    if secret.len() < 16 { return Err("bad auth secret".into()); }
    Ok(())
}
fn vapid_pem(scalar: &U256, public: &[u8; 65]) -> String {
    // PKCS8 DER, same shape cryptography emits for a P-256 key.
    let mut der: Vec<u8> = vec![
        0x30, 0x81, 0x87, 0x02, 0x01, 0x00, 0x30, 0x13, 0x06, 0x07, 0x2a, 0x86, 0x48, 0xce,
        0x3d, 0x02, 0x01, 0x06, 0x08, 0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07,
        0x04, 0x6d, 0x30, 0x6b, 0x02, 0x01, 0x01, 0x04, 0x20,
    ];
    der.extend_from_slice(&u256_to_bytes(scalar));
    der.extend_from_slice(&[0xa1, 0x44, 0x03, 0x42, 0x00]);
    der.extend_from_slice(public);
    let b64 = B64STD.encode(&der);
    let mut pem = String::from("-----BEGIN PRIVATE KEY-----\n");
    for chunk in b64.as_bytes().chunks(64) {
        pem.push_str(std::str::from_utf8(chunk).unwrap());
        pem.push('\n');
    }
    pem.push_str("-----END PRIVATE KEY-----\n");
    pem
}
fn parse_vapid_pem(pem: &str) -> Option<U256> {
    let body: String = pem.lines().filter(|l| !l.starts_with("-----")).collect();
    let der = B64STD.decode(body.trim()).ok()?;
    // ECPrivateKey: SEQUENCE { INTEGER 1, OCTET STRING(32) scalar, ... }
    let marker = [0x02u8, 0x01, 0x01, 0x04, 0x20];
    let pos = der.windows(marker.len()).position(|w| w == marker)?;
    let start = pos + marker.len();
    if start + 32 > der.len() { return None; }
    Some(u256_from_bytes(&der[start..start + 32]))
}
fn vapid_keys(c: &Cfg) -> (U256, String) {
    ensure_schema(c);
    let read = |c: &Cfg| -> Option<(String, String)> {
        conn(c).query_row("SELECT private_pem,public_b64 FROM chat_push_vapid WHERE id=1", [],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))).optional().ok().flatten()
    };
    if let Some((pem, public_b64)) = read(c) {
        if let Some(scalar) = parse_vapid_pem(&pem) { return (scalar, public_b64); }
    }
    let scalar = random_scalar();
    let public = p256_public(&scalar);
    let public_b64 = b64url_encode(&public);
    let x = conn(c);
    let _ = x.execute("INSERT OR IGNORE INTO chat_push_vapid(id,private_pem,public_b64) VALUES(1,?,?)",
        params![vapid_pem(&scalar, &public), public_b64]);
    if let Some((pem, stored_public)) = read(c) {
        if stored_public != public_b64 {
            if let Some(stored_scalar) = parse_vapid_pem(&pem) {
                return (stored_scalar, stored_public);
            }
        }
    }
    (scalar, public_b64)
}
fn push_subscriptions(c: &Cfg) -> Vec<Value> {
    ensure_schema(c);
    rows_json(c, "SELECT endpoint,p256dh,auth FROM chat_push_subscription ORDER BY updated_at DESC")
}
fn vapid_authorization(endpoint: &str, scalar: &U256, public_b64: &str) -> String {
    let authority = endpoint.strip_prefix("https://").unwrap_or(endpoint)
        .split('/').next().unwrap_or("");
    let aud = format!("https://{authority}");
    let subject = envs("ATLAS_PUSH_SUBJECT", "https://github.com/dommurphy155/atlas");
    let header = b64url_encode(b"{\"typ\":\"JWT\",\"alg\":\"ES256\"}");
    let claims = b64url_encode(json!({"aud": aud, "exp": now() + 12 * 3600, "sub": subject})
        .to_string().as_bytes());
    let signing_input = format!("{header}.{claims}");
    let digest: [u8; 32] = Sha256::digest(signing_input.as_bytes()).into();
    let sig = ecdsa_sign(scalar, &digest);
    format!("vapid t={signing_input}.{}, k={public_b64}", b64url_encode(&sig))
}
fn push_send_one(c: &Cfg, sub: &Value, payload: &Value, ttl: i64, urgency: &str, topic: &str) -> Option<i64> {
    let endpoint = s(&sub["endpoint"]);
    // Re-validate stored endpoints before POSTing (SSRF guard, as subscribe).
    validate_subscription(&endpoint, &s(&sub["p256dh"]), &s(&sub["auth"])).ok()?;
    let ua = b64url_decode(&s(&sub["p256dh"]))?;
    let secret = b64url_decode(&s(&sub["auth"]))?;
    let mut plaintext = payload.to_string().into_bytes();
    plaintext.truncate(3000);
    let salt_raw = URL_SAFE_NO_PAD.decode(token()).unwrap_or_default();
    let mut salt = [0u8; 16];
    salt.copy_from_slice(&salt_raw[..16.min(salt_raw.len())]);
    let body = encrypt_push_payload(&plaintext, &ua, &secret, &salt, &random_scalar())?;
    let (scalar, public_b64) = vapid_keys(c);
    let curl = which("curl")?;
    let mut cmd = std::process::Command::new(curl);
    cmd.args(["-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "10",
              "--no-location", "-X", "POST", "--data-binary", "@-"])
        .arg("-H").arg(format!("Authorization: {}", vapid_authorization(&endpoint, &scalar, &public_b64)))
        .arg("-H").arg("Content-Encoding: aes128gcm")
        .arg("-H").arg("Content-Type: application/octet-stream")
        .arg("-H").arg(format!("TTL: {}", ttl.max(0)))
        .arg("-H").arg(format!("Urgency: {urgency}"));
    if !topic.is_empty() { cmd.arg("-H").arg(format!("Topic: {topic}")); }
    cmd.arg("--").arg(&endpoint)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::null());
    let mut child = cmd.spawn().ok()?;
    if let Some(mut stdin) = child.stdin.take() {
        let _ = stdin.write_all(&body);
    }
    let out = child.wait_with_output().ok()?;
    String::from_utf8_lossy(&out.stdout).trim().parse::<i64>().ok()
}
pub(crate) fn push_send_all(c: &Cfg, title: &str, body: &str, tag: &str, urgency: &str, ttl: i64) -> Value {
    let payload = json!({"title": clip(if title.is_empty() { "Atlas" } else { title }, 120),
                         "body": clip(body, 300), "tag": if tag.is_empty() { "atlas" } else { tag },
                         "url": "./#chat", "timestamp": now_ms(), "renotify": true});
    let topic = b64url_encode(&Sha256::digest(payload["tag"].as_str().unwrap_or("atlas").as_bytes()))
        [..22].to_string();
    let (mut sent, mut pruned, mut failed) = (0i64, 0i64, 0i64);
    for sub in push_subscriptions(c) {
        let mut status: Option<i64> = None;
        for attempt in 1..=2 {
            status = push_send_one(c, &sub, &payload, ttl, urgency, &topic);
            let transient = status.is_none() || status == Some(429) || status.map(|v| v >= 500).unwrap_or(false);
            if !transient || attempt == 2 { break; }
            std::thread::sleep(std::time::Duration::from_millis(1500));
        }
        match status {
            Some(404) | Some(410) => {
                let _ = conn(c).execute("DELETE FROM chat_push_subscription WHERE endpoint=?",
                    params![s(&sub["endpoint"])]);
                pruned += 1;
            }
            Some(v) if (200..300).contains(&v) => sent += 1,
            _ => failed += 1,
        }
    }
    json!({"sent": sent, "pruned": pruned, "failed": failed})
}
pub(crate) fn push_notify_async(c: &Cfg, title: String, body: String, tag: String, urgency: &'static str, ttl: i64) {
    if chat_settings(c).get("notifications_enabled").map(|v| v.as_str()) != Some("true") { return; }
    if push_subscriptions(c).is_empty() { return; }
    let cfg = c.clone();
    std::thread::spawn(move || { push_send_all(&cfg, &title, &body, &tag, urgency, ttl); });
}

// ---------------------------------------------------------------------------
// Provider adapters (services/chat/providers.py): argv + line framing.
// ---------------------------------------------------------------------------
#[derive(Clone, Debug, Default)]
pub(crate) struct Ev {
    pub(crate) kind: String,
    pub(crate) text: String,
    pub(crate) name: String,
    pub(crate) status: String,
    pub(crate) meta: String,
    pub(crate) ref_id: String,
}
impl Ev {
    fn new(kind: &str) -> Self { Ev { kind: kind.into(), ..Default::default() } }
    fn text(kind: &str, text: String) -> Self { Ev { kind: kind.into(), text, ..Default::default() } }
}
#[derive(Clone, Default)]
pub(crate) struct Turn {
    pub(crate) prompt: String,
    pub(crate) model: String,
    pub(crate) ref_id: String,
    pub(crate) session_id: String,
    pub(crate) cwd: String,
    pub(crate) fork: bool,
    pub(crate) mode: String,
    pub(crate) effort: String,
    pub(crate) attachments: Vec<Value>,
    pub(crate) session_file: String,
}
fn extra_paths() -> Vec<String> {
    let home = home_dir();
    let mut out: Vec<String> = [".local/bin", ".opencode/bin", ".bun/bin", ".npm-global/bin",
        ".hermes/hermes-agent/venv/bin", ".hermes/bin", "bin", ".cargo/bin"]
        .iter().map(|d| format!("{home}/{d}")).collect();
    out.push("/usr/local/bin".into());
    out.push("/usr/local/lib/hermes-agent/.hermes/bin".into());
    out
}
fn is_root() -> bool {
    std::fs::read_to_string("/proc/self/status").map(|t| {
        t.lines().find(|l| l.starts_with("Uid:"))
            .map(|l| l.split_whitespace().nth(1) == Some("0")).unwrap_or(false)
    }).unwrap_or(false)
}
fn codex_env_key_name() -> String {
    let home = envs("CODEX_HOME", "");
    let base = if home.trim().is_empty() { format!("{}/.codex", home_dir()) } else { expanduser(home.trim()) };
    let Ok(text) = std::fs::read_to_string(PathBuf::from(base).join("config.toml")) else { return String::new() };
    let mut provider = String::new();
    for line in text.lines() {
        let line = line.trim();
        if let Some(rest) = line.strip_prefix("model_provider") {
            if let Some(v) = rest.split('=').nth(1) {
                provider = v.trim().trim_matches('"').to_string();
                break;
            }
        }
    }
    if provider.is_empty() { return String::new(); }
    let header = format!("[model_providers.{provider}]");
    let mut in_table = false;
    for line in text.lines() {
        let line = line.trim();
        if line.starts_with('[') { in_table = line == header; continue; }
        if in_table {
            if let Some(rest) = line.strip_prefix("env_key") {
                if let Some(v) = rest.split('=').nth(1) {
                    return v.trim().trim_matches('"').trim().to_string();
                }
            }
        }
    }
    String::new()
}
fn agent_workspace() -> String {
    let env = envs("ATLAS_AGENT_WORKSPACE", "");
    if !env.trim().is_empty() { expanduser(env.trim()) }
    else { format!("{}/agent-workspace", home_dir()) }
}
fn ensure_hermes_home(c: &Cfg, mode: &str, effort: &str, native_model: &str) -> String {
    // Per-mode HERMES_HOME overlay: symlinks to the real home except a
    // config.yaml copy carrying approvals.mode + show_reasoning=false.
    // Line-based edit (no YAML crate in scope): replaces the mode line
    // inside an existing approvals block, else appends the block; the
    // operator's other config (incl. deny rules) is preserved verbatim.
    let approvals = match mode { "ask" => "manual", "full" => "off", _ => "smart" };
    let real_env = envs("HERMES_HOME", "");
    let real = if real_env.trim().is_empty() {
        PathBuf::from(home_dir()).join(".hermes")
    } else { PathBuf::from(expanduser(real_env.trim())) };
    if !real.is_dir() { return String::new(); }
    let suffix = format!("{}{}", if effort.is_empty() { String::new() } else { format!("-{effort}") },
                         if native_model.is_empty() { String::new() } else { "-nous".into() });
    let overlay = c.data.join("hermes-homes").join(format!("{mode}{suffix}"));
    if std::fs::create_dir_all(&overlay).is_err() { return String::new(); }
    if let Ok(entries) = std::fs::read_dir(&real) {
        for entry in entries.flatten() {
            if entry.file_name() == "config.yaml" { continue; }
            let link = overlay.join(entry.file_name());
            if let Ok(target) = std::fs::read_link(&link) {
                if target == entry.path() { continue; }
                let _ = std::fs::remove_file(&link);
            } else if link.exists() {
                continue;
            }
            let _ = std::os::unix::fs::symlink(entry.path(), &link);
        }
    }
    let src = real.join("config.yaml");
    let dst = overlay.join("config.yaml");
    let stamp = overlay.join(".atlas-config-stamp");
    let sig = std::fs::metadata(&src).map(|m| {
        let mtime = m.modified().ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos()).unwrap_or(0);
        format!("{mtime}:{}:{approvals}:{effort}:{native_model}", m.len())
    }).unwrap_or_else(|_| format!(":{approvals}:{effort}:{native_model}"));
    if !dst.is_file() || std::fs::read_to_string(&stamp).map(|t| t.trim() != sig).unwrap_or(true) {
        let mut text = std::fs::read_to_string(&src).unwrap_or_default();
        text = set_yaml_block_value(&text, "approvals", "mode", approvals);
        if !text.contains("timeout:") {
            text = set_yaml_block_value(&text, "approvals", "timeout", "30");
        }
        text = set_yaml_block_value(&text, "display", "show_reasoning", "false");
        if !native_model.is_empty() {
            text = set_yaml_block_value(&text, "model", "provider", "nous");
            text = set_yaml_block_value(&text, "model", "default", native_model);
        }
        if EFFORTS.contains(&effort) {
            text = set_yaml_block_value(&text, "agent", "reasoning_effort", effort);
        }
        if std::fs::write(&dst, &text).is_err() { return String::new(); }
        let _ = std::fs::set_permissions(&dst, std::fs::Permissions::from_mode(0o600));
        let _ = std::fs::write(&stamp, &sig);
    }
    overlay.display().to_string()
}
fn set_yaml_block_value(text: &str, block: &str, key: &str, value: &str) -> String {
    let mut lines: Vec<String> = text.lines().map(|l| l.to_string()).collect();
    let header = format!("{block}:");
    let Some(start) = lines.iter().position(|l| l.trim_end() == header) else {
        let mut out = text.to_string();
        if !out.is_empty() && !out.ends_with('\n') { out.push('\n'); }
        out.push_str(&format!("{block}:\n  {key}: {value}\n"));
        return out;
    };
    let mut end = start + 1;
    while end < lines.len() && (lines[end].starts_with(' ') || lines[end].starts_with('\t') || lines[end].trim().is_empty()) {
        if lines[end].trim_start().starts_with(&format!("{key}:")) {
            lines[end] = format!("  {key}: {value}");
            return lines.join("\n") + "\n";
        }
        end += 1;
    }
    lines.insert(start + 1, format!("  {key}: {value}"));
    lines.join("\n") + "\n"
}
pub(crate) fn child_env(c: &Cfg, agent: &str, mode: &str, effort: &str, model: &str, cwd: &str)
    -> Vec<(String, String)> {
    let mut env: BTreeMap<String, String> = std::env::vars().collect();
    if cwd.is_empty() { env.remove("PWD"); } else { env.insert("PWD".into(), cwd.into()); }
    let mut path = env.get("PATH").cloned().unwrap_or_default();
    for d in extra_paths() {
        if !path.split(':').any(|p| p == d) { path = format!("{d}:{path}"); }
    }
    env.insert("PATH".into(), path);
    env.insert("TERM".into(), "xterm-256color".into());
    for key in ["no_proxy", "NO_PROXY"] {
        if let Some(v) = env.get(key).cloned() {
            let kept: Vec<&str> = v.split(',')
                .filter(|e| !e.trim().is_empty() && !e.contains('[') && !e.contains(']')).collect();
            if kept.is_empty() { env.remove(key); }
            else { env.insert(key.into(), kept.join(",")); }
        }
    }
    if agent == "hermes" {
        let native = parse_native(model)
            .filter(|(p, _)| p == "nous").map(|(_, m)| m).unwrap_or_default();
        let home = ensure_hermes_home(c, mode, effort, &native);
        if !home.is_empty() { env.insert("HERMES_HOME".into(), home); }
    }
    env.insert("CODEX_NON_INTERACTIVE".into(), "1".into());
    if is_root() { env.insert("IS_SANDBOX".into(), "1".into()); }
    const STRIPPED: [&str; 14] = ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DASHBOARD_AUDIT_HMAC_KEY",
        "DASHBOARD_TOTP_KEY", "ATLAS_PROXY_KEY", "ATLAS_API_KEY", "OPENROUTER_API_KEY", "NVIDIA_API_KEY",
        "NV_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN"];
    for k in STRIPPED { env.remove(k); }
    const SUFFIXES: [&str; 14] = ["_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD", "_KEY",
        "_CREDENTIAL", "_CREDENTIALS", "_DSN", "_CONNECTION_STRING", "_COOKIE", "_SESSION",
        "_SESSION_ID", "_SESSION_TOKEN"];
    const EXACT: [&str; 8] = ["DATABASE_URL", "REDIS_URL", "MONGODB_URI", "MONGO_URL", "AMQP_URL",
        "COOKIE", "SESSION_COOKIE", "ATLAS_SESSION"];
    let doomed: Vec<String> = env.keys().filter(|k| {
        EXACT.contains(&k.as_str()) || SUFFIXES.iter().any(|sfx| k.ends_with(sfx))
            || k.ends_with("_AUTH") || k.contains("COOKIE") || k.ends_with("_DATABASE_URL")
    }).cloned().collect();
    for k in doomed { env.remove(&k); }
    if agent == "codex" {
        let key_name = codex_env_key_name();
        if !key_name.is_empty() {
            env.insert(key_name, ATLAS_DUMMY_KEY.into());
        } else {
            env.remove("OPENAI_API_KEY");
        }
    } else {
        env.remove("OPENAI_API_KEY");
    }
    if agent == "opencode" {
        let base = envs("ATLAS_PROXY_URL", "");
        let base = if base.trim().is_empty() { "http://127.0.0.1:8788".to_string() }
                   else { base.trim().trim_end_matches('/').to_string() };
        env.remove("OPENCODE_DISABLE_FREE_MODELS");
        let mut mid = model.trim().to_string();
        if mid.starts_with("native:") { mid = String::new(); }
        if let Some(rest) = mid.strip_prefix("atlas/") { mid = rest.to_string(); }
        let models = if mid.is_empty() { json!({}) } else { json!({mid.clone(): {"name": mid}}) };
        env.insert("OPENCODE_CONFIG_CONTENT".into(), json!({
            "provider": {"atlas": {"npm": "@ai-sdk/openai-compatible", "name": "Atlas",
                "options": {"baseURL": format!("{base}/v1"), "apiKey": ATLAS_DUMMY_KEY},
                "models": models}}}).to_string());
    }
    env.into_iter().collect()
}
fn claude_classifier_available() -> bool { envs("ATLAS_CLAUDE_AUTO_MODE", "").trim() == "1" }
fn adapter_exe(agent: &str) -> Option<String> { which(agent) }
fn display_name(agent: &str) -> &'static str {
    match agent {
        "claude" => "Claude Code", "codex" => "Codex", "hermes" => "Hermes",
        "opencode" => "OpenCode", "pi" => "Pi", "atlas" => "Atlas", _ => "Agent",
    }
}
pub(crate) fn agent_label(agent: &str) -> &'static str {
    match agent { "room" => "Multi-Chat", other => display_name(other) }
}
fn opencode_supports_dir(exe: &str) -> bool {
    // OpenCode v2 removed `run --dir` (v1 has it); passing it to v2
    // fails the whole turn with "Unrecognized flag: --dir". Probe the
    // help text once per binary+mtime, like hermes_acp_available.
    // Without --dir the spawn cwd still applies to a new session and
    // opencode_relocate_session moves a resumed one.
    static CACHE: OnceLock<Mutex<HashMap<(String, i64), bool>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    let mtime = std::fs::metadata(exe).ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i64).unwrap_or(0);
    let key = (exe.to_string(), mtime);
    if let Some(v) = cache.lock().unwrap().get(&key) { return *v; }
    let ok = std::process::Command::new(exe).args(["run", "--help"])
        .output().map(|o| {
            let text = format!("{}{}", String::from_utf8_lossy(&o.stdout),
                               String::from_utf8_lossy(&o.stderr));
            text.contains("--dir")
        }).unwrap_or(false);
    cache.lock().unwrap().insert(key, ok);
    ok
}
fn hermes_acp_available(exe: &str) -> bool {
    // Probe once per binary+mtime (`hermes acp --check`).
    static CACHE: OnceLock<Mutex<HashMap<(String, i64), bool>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    let mtime = std::fs::metadata(exe).ok()
        .and_then(|m| m.modified().ok())
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as i64).unwrap_or(0);
    let key = (exe.to_string(), mtime);
    if let Some(v) = cache.lock().unwrap().get(&key) { return *v; }
    let ok = std::process::Command::new(exe).args(["acp", "--check"])
        .env("NO_PROXY", "127.0.0.1,localhost").env("no_proxy", "127.0.0.1,localhost")
        .output().map(|o| o.status.success() && String::from_utf8_lossy(&o.stdout).contains("OK"))
        .unwrap_or(false);
    cache.lock().unwrap().insert(key, ok);
    ok
}
fn pi_session_file(ref_id: &str) -> String {
    if ref_id.is_empty() || !safe_arg(ref_id) { return String::new(); }
    let base = PathBuf::from(home_dir()).join(".pi/agent/sessions");
    let mut hits: Vec<PathBuf> = vec![];
    if let Ok(dirs) = std::fs::read_dir(&base) {
        for dir in dirs.flatten() {
            if let Ok(files) = std::fs::read_dir(dir.path()) {
                for f in files.flatten() {
                    let name = f.file_name().to_string_lossy().to_string();
                    if name == format!("{ref_id}.jsonl") || name.ends_with(&format!("_{ref_id}.jsonl")) {
                        hits.push(f.path());
                    }
                }
            }
        }
    }
    hits.sort_by_key(|p| std::fs::metadata(p).and_then(|m| m.modified()).ok());
    hits.last().map(|p| p.display().to_string()).unwrap_or_default()
}
fn opencode_relocate_session(ref_id: &str, cwd: &str) {
    if ref_id.is_empty() || cwd.is_empty() || !safe_arg(ref_id) { return; }
    let xdg = envs("XDG_DATA_HOME", "");
    let base = if xdg.trim().is_empty() {
        PathBuf::from(home_dir()).join(".local/share")
    } else { PathBuf::from(expanduser(xdg.trim())) };
    let db = base.join("opencode/opencode.db");
    if !db.is_file() { return; }
    if let Ok(x) = Connection::open(&db) {
        let _ = x.busy_timeout(std::time::Duration::from_secs(5));
        for table in ["session", "session_v2"] {
            let _ = x.execute(&format!("UPDATE {table} SET directory=?,path=? WHERE id=? AND directory!=?"),
                params![cwd, cwd.trim_start_matches('/'), ref_id, cwd]);
        }
    }
}
/// Argv for one turn. `transport` selects codex app-server vs exec and
/// hermes ACP vs one-shot; empty = the agent's primary transport.
pub(crate) fn turn_argv(agent: &str, turn: &Turn, transport: &str) -> Option<Vec<String>> {
    let exe = adapter_exe(agent)?;
    if !turn.ref_id.is_empty() && !safe_arg(&turn.ref_id) { return None; }
    if !turn.model.is_empty() && !safe_arg(&turn.model) { return None; }
    let mode = normalize_mode(&turn.mode, "approve_for_me");
    let cmd: Vec<String> = match agent {
        "claude" => {
            let mut cmd: Vec<String> = [exe, "-p".into(), "--input-format".into(), "stream-json".into(),
                "--output-format".into(), "stream-json".into(), "--verbose".into(),
                "--include-partial-messages".into(), "--replay-user-messages".into()].to_vec();
            if mode == "full" {
                cmd.push("--dangerously-skip-permissions".into());
            } else if mode == "approve_for_me" && claude_classifier_available() {
                cmd.extend(["--permission-mode".into(), "auto".into(), "--permission-prompt-tool".into(), "stdio".into()]);
            } else {
                cmd.extend(["--permission-mode".into(), "acceptEdits".into(), "--permission-prompt-tool".into(), "stdio".into()]);
            }
            if !turn.ref_id.is_empty() {
                cmd.extend(["--resume".into(), turn.ref_id.clone()]);
            } else if !turn.session_id.is_empty() {
                if !safe_arg(&turn.session_id) { return None; }
                cmd.extend(["--session-id".into(), turn.session_id.clone()]);
            }
            if turn.fork && !turn.ref_id.is_empty() { cmd.push("--fork-session".into()); }
            if !turn.model.is_empty() { cmd.extend(["--model".into(), turn.model.clone()]); }
            if EFFORTS.contains(&turn.effort.as_str()) { cmd.extend(["--effort".into(), turn.effort.clone()]); }
            cmd
        }
        "codex" if transport == "app-server" => {
            vec![exe, "app-server".into(), "--listen".into(), "stdio://".into()]
        }
        "codex" => {
            let mut image_argv: Vec<String> = vec![];
            for att in &turn.attachments {
                if let Some(images) = att["images"].as_array() {
                    for img in images { image_argv.extend(["-i".into(), s(&img["path"])]); }
                }
            }
            let prompt_argv: Vec<String> = if turn.prompt.starts_with('-') {
                vec!["--".into(), turn.prompt.clone()]
            } else { vec![turn.prompt.clone()] };
            let mut cmd = if !turn.ref_id.is_empty() {
                let mut c = vec![exe, "exec".into(), "resume".into(), turn.ref_id.clone()];
                c.extend(image_argv); c.extend(prompt_argv); c
            } else {
                let mut c = vec![exe, "exec".into()];
                c.extend(image_argv); c.extend(prompt_argv); c
            };
            cmd.extend(["--json".into(), "--skip-git-repo-check".into()]);
            if EFFORTS.contains(&turn.effort.as_str()) {
                cmd.extend(["-c".into(), format!("model_reasoning_effort=\"{}\"", turn.effort)]);
            }
            if mode == "full" {
                cmd.push("--dangerously-bypass-approvals-and-sandbox".into());
            } else if !turn.ref_id.is_empty() {
                let reviewer = if mode == "approve_for_me" { "auto_review" } else { "user" };
                cmd.extend(["-c".into(), "sandbox_mode=\"workspace-write\"".into(),
                            "-c".into(), "approval_policy=\"on-request\"".into(),
                            "-c".into(), format!("approvals_reviewer=\"{reviewer}\"")]);
            } else if mode == "approve_for_me" {
                cmd.push("--approve-for-me".into());
            } else {
                cmd.extend(["--sandbox".into(), "workspace-write".into(),
                            "-c".into(), "approval_policy=\"on-request\"".into(),
                            "-c".into(), "approvals_reviewer=\"user\"".into()]);
            }
            if !turn.model.is_empty() { cmd.extend(["-m".into(), turn.model.clone()]); }
            cmd
        }
        "hermes" if transport == "acp" => {
            if !hermes_acp_available(&exe) { return None; }
            vec![exe, "acp".into()]
        }
        "hermes" => {
            let mut prompt = turn.prompt.clone();
            if !turn.attachments.is_empty() {
                let paths: Vec<String> = turn.attachments.iter()
                    .map(|a| format!("[Attached {} {:?} saved at {}]", s(&a["kind"]), s(&a["name"]), s(&a["path"])))
                    .collect();
                prompt = if prompt.is_empty() { paths.join("\n") } else { format!("{prompt}\n{}", paths.join("\n")) };
            }
            let q: Vec<String> = if prompt.starts_with('-') {
                vec![format!("-q={prompt}")]
            } else { vec!["-q".into(), prompt] };
            let mut cmd = vec![exe, "chat".into()];
            cmd.extend(q);
            cmd.push("-Q".into());
            if mode == "full" { cmd.push("--yolo".into()); }
            if !turn.ref_id.is_empty() {
                cmd.extend(["--resume".into(), turn.ref_id.clone(), "--no-restore-cwd".into()]);
            }
            if !turn.model.is_empty() {
                let m = parse_native(&turn.model).map(|(_, m)| m).unwrap_or_else(|| turn.model.clone());
                cmd.extend(["-m".into(), m]);
            }
            cmd
        }
        "opencode" => {
            let supports_dir = opencode_supports_dir(&exe);
            let mut cmd = vec![exe, "run".into(), "--format".into(), "json".into(), "--thinking".into()];
            if !turn.cwd.is_empty() && supports_dir {
                cmd.extend(["--dir".into(), turn.cwd.clone()]);
            }
            if mode == "approve_for_me" || mode == "full" { cmd.push("--auto".into()); }
            let model = turn.model.trim();
            if !model.is_empty() {
                match parse_native(model) {
                    Some((p, m)) if p == "opencode" => cmd.extend(["-m".into(), format!("opencode/{m}")]),
                    _ => cmd.extend(["-m".into(),
                        if model.starts_with("atlas/") { model.to_string() } else { format!("atlas/{model}") }]),
                }
            }
            if !turn.ref_id.is_empty() {
                cmd.extend(["-s".into(), turn.ref_id.clone()]);
                if turn.fork { cmd.push("--fork".into()); }
            }
            for att in &turn.attachments {
                let path = s(&att["path"]);
                if !path.is_empty() && FsPath::new(&path).is_file() {
                    cmd.extend(["-f".into(), path]);
                }
            }
            cmd
        }
        "pi" => {
            let mut prompt = turn.prompt.clone();
            if !turn.attachments.is_empty() {
                let paths: Vec<String> = turn.attachments.iter()
                    .map(|a| format!("[Attached {} {:?} saved at {}]", s(&a["kind"]), s(&a["name"]), s(&a["path"])))
                    .collect();
                prompt = if prompt.is_empty() { paths.join("\n") } else { format!("{prompt}\n{}", paths.join("\n")) };
            }
            let mut cmd = match parse_native(&turn.model) {
                Some((p, m)) if p == "radius" => vec![exe, "--mode".into(), "json".into(), "-p".into(),
                    "--model".into(), format!("radius/{m}")],
                _ => vec![exe, "--offline".into(), "--mode".into(), "json".into(), "-p".into(),
                    "--model".into(), "atlas/atlas".into()],
            };
            if !turn.session_file.is_empty() && FsPath::new(&turn.session_file).is_file() {
                cmd.extend(["--session".into(), turn.session_file.clone()]);
            } else {
                let ref_id = if turn.ref_id.is_empty() { &turn.session_id } else { &turn.ref_id };
                if !ref_id.is_empty() {
                    if !safe_arg(ref_id) { return None; }
                    cmd.extend(["--session-id".into(), ref_id.clone()]);
                }
            }
            if mode == "ask" { cmd.push("--no-tools".into()); }
            if EFFORTS.contains(&turn.effort.as_str()) {
                cmd.extend(["--thinking".into(), turn.effort.clone()]);
            }
            cmd.push(if prompt.starts_with('-') { format!(" {prompt}") } else { prompt });
            cmd
        }
        _ => return None,
    };
    Some(cmd)
}
fn codex_policy(mode: &str) -> (&'static str, &'static str, &'static str) {
    match mode {
        "ask" => ("untrusted", "user", "workspace-write"),
        "full" => ("never", "user", "danger-full-access"),
        _ => ("on-request", "auto_review", "workspace-write"),
    }
}
fn codex_thread_params(turn: &Turn, mode: &str) -> Value {
    let (policy, reviewer, sandbox) = codex_policy(mode);
    let mut p = json!({"approvalPolicy": policy, "approvalsReviewer": reviewer, "sandbox": sandbox});
    if !turn.cwd.is_empty() { p["cwd"] = json!(turn.cwd); }
    if !turn.model.is_empty() && safe_arg(&turn.model) { p["model"] = json!(turn.model); }
    if EFFORTS.contains(&turn.effort.as_str()) { p["effort"] = json!(turn.effort); }
    p
}
fn codex_turn_params(turn: &Turn, mode: &str, thread_id: &str) -> Value {
    let (policy, reviewer, sandbox) = codex_policy(mode);
    let mut inputs = vec![json!({"type": "text", "text": turn.prompt})];
    for att in &turn.attachments {
        if let Some(images) = att["images"].as_array() {
            for img in images { inputs.push(json!({"type": "localImage", "path": img["path"]})); }
        }
    }
    let sandbox_policy = if sandbox == "danger-full-access" {
        json!({"type": "dangerFullAccess"})
    } else {
        json!({"type": "workspaceWrite",
               "writableRoots": if turn.cwd.is_empty() { json!([]) } else { json!([turn.cwd]) },
               "networkAccess": false})
    };
    let mut p = json!({"threadId": thread_id, "input": inputs, "approvalPolicy": policy,
                       "approvalsReviewer": reviewer, "sandboxPolicy": sandbox_policy});
    if !turn.cwd.is_empty() { p["cwd"] = json!(turn.cwd); }
    if !turn.model.is_empty() && safe_arg(&turn.model) { p["model"] = json!(turn.model); }
    p
}
pub(crate) fn codex_approval_result(payload: &Value, decision: &str) -> Value {
    let method = payload["method"].as_str().unwrap_or("");
    let allow = decision == "allow" || decision == "always";
    if method == "item/permissions/requestApproval" {
        return json!({"permissions": if allow { payload["permissions"].clone() } else { json!({}) },
                      "scope": if decision == "always" { "session" } else { "turn" }});
    }
    if method == "execCommandApproval" || method == "applyPatchApproval" {
        if decision == "always" { return json!({"decision": "approved_for_session"}); }
        if allow { return json!({"decision": "approved"}); }
        return json!({"decision": {"denied": {"rejection": "User denied this action."}}});
    }
    if decision == "always" { return json!({"decision": "acceptForSession"}); }
    json!({"decision": if allow { "accept" } else { "decline" }})
}
fn input_summary(name: &str, args: &Value) -> String {
    let Some(obj) = args.as_object() else { return String::new() };
    let mut path = String::new();
    for key in ["file_path", "path", "notebook_path"] {
        if let Some(v) = obj.get(key).and_then(|v| v.as_str()).filter(|v| !v.is_empty()) {
            path = v.to_string();
            break;
        }
    }
    let mut edits: Vec<Value> = vec![];
    if obj.contains_key("old_string") || obj.contains_key("new_string") {
        edits.push(json!({"old": clip(obj["old_string"].as_str().unwrap_or(""), 12000),
                          "new": clip(obj["new_string"].as_str().unwrap_or(""), 12000)}));
    } else if let Some(list) = obj.get("edits").and_then(|v| v.as_array()) {
        for e in list.iter().take(20) {
            edits.push(json!({"old": clip(e["old_string"].as_str().or_else(|| e["old"].as_str()).unwrap_or(""), 12000),
                              "new": clip(e["new_string"].as_str().or_else(|| e["new"].as_str()).unwrap_or(""), 12000)}));
        }
    } else if let Some(content) = obj.get("content").and_then(|v| v.as_str()) {
        if !path.is_empty() {
            edits.push(json!({"old": "", "new": clip(content, 12000)}));
        }
    } else if let Some(src) = obj.get("new_source").and_then(|v| v.as_str()) {
        edits.push(json!({"old": clip(obj["old_source"].as_str().unwrap_or(""), 12000),
                          "new": clip(src, 12000)}));
    }
    if !edits.is_empty() && (!path.is_empty()
        || !edits[0]["old"].as_str().unwrap_or("").is_empty()
        || !edits[0]["new"].as_str().unwrap_or("").is_empty()) {
        return json!({"diff": 1, "path": path, "edits": edits}).to_string();
    }
    let _ = name;
    for key in ["file_path", "path", "command", "pattern", "query", "url"] {
        if let Some(v) = obj.get(key).and_then(|v| v.as_str()).filter(|v| !v.is_empty()) {
            return v.to_string();
        }
    }
    String::new()
}
fn usage_meta(usage: &Value, cost_usd: Option<f64>, cache_in_input: bool) -> String {
    if !usage.is_object() { return String::new(); }
    let n = |keys: &[&str]| -> i64 {
        for k in keys {
            if let Some(v) = usage[*k].as_f64() { if v > 0.0 { return v as i64; } }
        }
        0
    };
    let cache_read = n(&["cache_read_input_tokens", "cached_input_tokens", "cachedInputTokens"]);
    let cache_write = n(&["cache_creation_input_tokens"]);
    let mut inp = n(&["input_tokens", "prompt_tokens", "inputTokens"]);
    if !cache_in_input { inp += cache_read + cache_write; }
    let out = n(&["output_tokens", "completion_tokens", "outputTokens"]);
    if inp == 0 && out == 0 { return String::new(); }
    let mut payload = json!({"usage": {"input_tokens": inp, "output_tokens": out,
        "cache_read_tokens": cache_read, "cache_creation_tokens": cache_write}});
    if let Some(cost) = cost_usd.filter(|v| *v > 0.0) { payload["cost_usd"] = json!(cost); }
    payload.to_string()
}

fn parse_json_line(line: &str) -> Option<Value> {
    let t = line.trim();
    if !t.starts_with('{') { return None; }
    serde_json::from_str::<Value>(t).ok().filter(|v| v.is_object())
}
fn blocks(content: &Value) -> Vec<Value> {
    content.as_array().map(|a| a.iter().filter(|b| b.is_object()).cloned().collect()).unwrap_or_default()
}
pub(crate) fn parse_claude(line: &str) -> Vec<Ev> {
    let Some(obj) = parse_json_line(line) else {
        let text = line.trim_end_matches('\n');
        if text.trim().is_empty() { return vec![]; }
        return vec![Ev::text("raw", text.to_string())];
    };
    let t = obj["type"].as_str().unwrap_or("");
    let ref_id = obj["session_id"].as_str().or_else(|| obj["sessionId"].as_str()).unwrap_or("").to_string();
    match t {
        "control_request" => {
            let req = &obj["request"];
            if req["subtype"].as_str() != Some("can_use_tool") {
                return vec![Ev::text("raw", clip(line.trim_end_matches('\n'), 2000))];
            }
            let payload = json!({
                "request_id": s(&obj["request_id"]),
                "tool_name": req["tool_name"].as_str().unwrap_or("tool"),
                "display_name": req["display_name"].as_str()
                    .or_else(|| req["tool_name"].as_str()).unwrap_or("tool"),
                "description": s(&req["description"]),
                "decision_reason": s(&req["decision_reason"]),
                "tool_use_id": s(&req["tool_use_id"]),
                "input": if req["input"].is_object() { req["input"].clone() } else { json!({}) },
                "permission_suggestions": req["permission_suggestions"].clone(),
            });
            vec![Ev { kind: "approval_request".into(), name: s(&payload["tool_name"]),
                      text: s(&payload["request_id"]), meta: payload.to_string(),
                      ref_id, ..Default::default() }]
        }
        "stream_event" => {
            let inner = &obj["event"];
            if inner["type"].as_str() == Some("content_block_delta") {
                let delta = &inner["delta"];
                match delta["type"].as_str() {
                    Some("text_delta") if !s(&delta["text"]).is_empty() =>
                        return vec![Ev { kind: "text_delta".into(), text: s(&delta["text"]), ref_id, ..Default::default() }],
                    Some("thinking_delta") if !s(&delta["thinking"]).is_empty() =>
                        return vec![Ev { kind: "thinking".into(), text: s(&delta["thinking"]), ref_id, ..Default::default() }],
                    _ => {}
                }
            }
            vec![]
        }
        "assistant" => {
            let mut out = vec![];
            for block in blocks(&obj["message"]["content"]) {
                match block["type"].as_str() {
                    Some("thinking") if !s(&block["thinking"]).is_empty() =>
                        out.push(Ev { kind: "thinking".into(), text: s(&block["thinking"]), ref_id: ref_id.clone(), ..Default::default() }),
                    Some("text") if !s(&block["text"]).is_empty() =>
                        out.push(Ev { kind: "text".into(), text: s(&block["text"]), ref_id: ref_id.clone(), ..Default::default() }),
                    Some("tool_use") => out.push(Ev {
                        kind: "tool_use".into(),
                        name: block["name"].as_str().unwrap_or("tool").into(),
                        text: s(&block["id"]),
                        meta: input_summary(block["name"].as_str().unwrap_or(""), &block["input"]),
                        ref_id: ref_id.clone(), ..Default::default() }),
                    _ => {}
                }
            }
            out
        }
        "user" => {
            let mut out = vec![];
            for block in blocks(&obj["message"]["content"]) {
                if block["type"].as_str() == Some("tool_result") {
                    let content = match &block["content"] {
                        Value::String(v) => v.clone(),
                        Value::Null => String::new(),
                        other => clip(&other.to_string(), MAX_TEXT_CHUNK),
                    };
                    out.push(Ev { kind: "tool_result".into(), text: s(&block["tool_use_id"]),
                        status: if block["is_error"].as_bool() == Some(true) { "error".into() } else { "ok".into() },
                        meta: clip_ellipsis(&content), ref_id: ref_id.clone(), ..Default::default() });
                }
            }
            out
        }
        "result" => {
            let failed = obj["is_error"].as_bool() == Some(true);
            vec![Ev { kind: "done".into(),
                      text: if failed { s(&obj["result"]) } else { String::new() },
                      status: if failed { "failed".into() } else { "done".into() },
                      meta: usage_meta(&obj["usage"], obj["total_cost_usd"].as_f64(), false),
                      ref_id, ..Default::default() }]
        }
        "system" => match obj["subtype"].as_str() {
            Some("init") => vec![Ev { kind: "status".into(), status: "active".into(),
                                      meta: s(&obj["model"]), ref_id, ..Default::default() }],
            Some(sub @ ("api_retry" | "status")) => vec![Ev {
                kind: "status".into(),
                status: obj["status"].as_str().unwrap_or("active").into(),
                meta: sub.into(), ref_id, ..Default::default() }],
            _ => vec![],
        },
        _ => vec![],
    }
}
const CODEX_APPROVAL_METHODS: [&str; 5] = ["item/commandExecution/requestApproval",
    "item/fileChange/requestApproval", "item/permissions/requestApproval",
    "execCommandApproval", "applyPatchApproval"];
fn codex_approval_event(method: &str, rpc_id: &Value, params: &Value,
                        file_changes: &HashMap<String, String>) -> Ev {
    let item_id = params["itemId"].as_str().or_else(|| params["callId"].as_str()).unwrap_or("").to_string();
    let approval_id = s(&params["approvalId"]);
    let request_id = format!("codex:{}", if !approval_id.is_empty() { approval_id }
        else if !item_id.is_empty() { item_id.clone() } else { uuid_hex() });
    let (tool, display, inp) = match method {
        "item/commandExecution/requestApproval" =>
            ("command_execution", "Shell command", json!({"command": s(&params["command"])})),
        "execCommandApproval" => {
            let cmd = match &params["command"] {
                Value::Array(a) => a.iter().map(|v| s(v)).collect::<Vec<_>>().join(" "),
                other => s(other),
            };
            ("command_execution", "Shell command", json!({"command": cmd}))
        }
        "item/fileChange/requestApproval" => {
            let mut detail = file_changes.get(&item_id).cloned().unwrap_or_default();
            if let Some(root) = params["grantRoot"].as_str().filter(|v| !v.is_empty()) {
                detail = format!("{detail}\nWrite access under {root}").trim().to_string();
            }
            ("file_change", "File change", json!({"path": detail}))
        }
        "applyPatchApproval" => {
            let mut paths: Vec<String> = params["fileChanges"].as_object()
                .map(|o| o.keys().cloned().collect()).unwrap_or_default();
            paths.sort();
            ("file_change", "File change", json!({"path": paths.join(", ")}))
        }
        _ => ("permissions", "Extra permissions",
              json!({"path": clip_ellipsis(&params["permissions"].to_string())})),
    };
    let suggestions = if params["proposedExecpolicyAmendment"].is_null() {
        json!(["acceptForSession"])
    } else { params["proposedExecpolicyAmendment"].clone() };
    let payload = json!({"provider": "codex", "method": method, "rpc_id": rpc_id,
        "request_id": request_id, "tool_name": tool, "display_name": display,
        "description": "", "decision_reason": s(&params["reason"]),
        "tool_use_id": item_id, "input": inp,
        "permission_suggestions": suggestions,
        "permissions": if params["permissions"].is_null() { json!({}) } else { params["permissions"].clone() }});
    Ev { kind: "approval_request".into(), name: tool.into(), text: request_id,
         meta: payload.to_string(),
         ref_id: params["threadId"].as_str().or_else(|| params["conversationId"].as_str()).unwrap_or("").into(),
         ..Default::default() }
}
fn codex_item_events(item: &Value, completed: bool, ref_id: &str,
                     file_changes: &mut HashMap<String, String>) -> Vec<Ev> {
    let kind = item["type"].as_str().unwrap_or("");
    let item_id = s(&item["id"]);
    match kind {
        "agentMessage" => {
            let piece = s(&item["text"]);
            if completed && !piece.is_empty() {
                vec![Ev { kind: "text".into(), text: piece, ref_id: ref_id.into(), ..Default::default() }]
            } else { vec![] }
        }
        "userMessage" | "reasoning" | "plan" | "hookPrompt" => vec![],
        "commandExecution" => {
            if !completed {
                vec![Ev { kind: "tool_use".into(), name: "command_execution".into(), text: item_id,
                          meta: s(&item["command"]), ref_id: ref_id.into(), ..Default::default() }]
            } else {
                let failed = !matches!(item["exitCode"], Value::Null)
                    && item["exitCode"].as_i64() != Some(0)
                    || ["failed", "declined"].contains(&item["status"].as_str().unwrap_or(""));
                vec![Ev { kind: "tool_result".into(), text: item_id, name: "command_execution".into(),
                          status: if failed { "error".into() } else { "ok".into() },
                          meta: clip_ellipsis(&s(&item["aggregatedOutput"])),
                          ref_id: ref_id.into(), ..Default::default() }]
            }
        }
        "fileChange" => {
            let changes: Vec<Value> = item["changes"].as_array().cloned().unwrap_or_default();
            let paths: Vec<String> = changes.iter().map(|c| s(&c["path"])).filter(|p| !p.is_empty()).collect();
            let summary = paths.join(", ");
            if !item_id.is_empty() && !summary.is_empty() {
                if file_changes.len() > 200 { file_changes.clear(); }
                file_changes.insert(item_id.clone(), summary.clone());
            }
            if !completed {
                vec![Ev { kind: "tool_use".into(), name: "file_change".into(), text: item_id,
                          meta: summary, ref_id: ref_id.into(), ..Default::default() }]
            } else {
                let failed = ["failed", "declined"].contains(&item["status"].as_str().unwrap_or(""));
                let payload = json!({"changes": changes.iter().filter(|c| c.is_object())
                    .map(|c| json!({"path": s(&c["path"]), "diff": clip(&s(&c["diff"]), 24000)}))
                    .collect::<Vec<_>>()});
                let meta = if payload["changes"].as_array().map(|a| !a.is_empty()).unwrap_or(false) {
                    clip_ellipsis(&payload.to_string())
                } else { clip_ellipsis(&summary) };
                vec![Ev { kind: "tool_result".into(), text: item_id, name: "file_change".into(),
                          status: if failed { "error".into() } else { "ok".into() },
                          meta, ref_id: ref_id.into(), ..Default::default() }]
            }
        }
        _ => {
            if !completed {
                let mut meta = input_summary(kind, item);
                if meta.is_empty() {
                    meta = item["tool"].as_str().or_else(|| item["query"].as_str()).unwrap_or("").into();
                }
                vec![Ev { kind: "tool_use".into(),
                          name: if kind.is_empty() { "tool".into() } else { kind.into() },
                          text: item_id, meta, ref_id: ref_id.into(), ..Default::default() }]
            } else {
                let failed = ["failed", "declined"].contains(&item["status"].as_str().unwrap_or(""))
                    || item["success"].as_bool() == Some(false);
                vec![Ev { kind: "tool_result".into(), text: item_id, name: kind.into(),
                          status: if failed { "error".into() } else { "ok".into() },
                          meta: clip_ellipsis(&clip(&item.to_string(), MAX_TEXT_CHUNK)),
                          ref_id: ref_id.into(), ..Default::default() }]
            }
        }
    }
}
pub(crate) fn parse_codex(line: &str, file_changes: &mut HashMap<String, String>) -> Vec<Ev> {
    let Some(obj) = parse_json_line(line) else {
        return vec![Ev::text("raw", line.trim_end_matches('\n').to_string())];
    };
    if let Some(method) = obj["method"].as_str() {
        let params = if obj["params"].is_object() { &obj["params"] } else { &Value::Null };
        let ref_id = s(&params["threadId"]);
        if CODEX_APPROVAL_METHODS.contains(&method) {
            return vec![codex_approval_event(method, &obj["id"], params, file_changes)];
        }
        if obj.get("id").is_some() {
            let payload = json!({"provider": "codex", "method": method,
                                 "rpc_id": obj["id"], "params": params});
            return vec![Ev { kind: "server_request".into(), name: method.into(),
                             meta: payload.to_string(), ref_id, ..Default::default() }];
        }
        return match method {
            "item/reasoning/textDelta" | "item/reasoning/summaryTextDelta" | "item/plan/delta" => {
                let piece = s(&params["delta"]);
                if piece.is_empty() { vec![] }
                else { vec![Ev { kind: "thinking".into(), text: piece, ref_id, ..Default::default() }] }
            }
            "item/agentMessage/delta" => {
                let piece = s(&params["delta"]);
                if piece.is_empty() { vec![] }
                else { vec![Ev { kind: "text_delta".into(), text: piece, ref_id, ..Default::default() }] }
            }
            "item/started" | "item/completed" => {
                if params["item"].is_object() {
                    codex_item_events(&params["item"], method == "item/completed", &ref_id, file_changes)
                } else { vec![] }
            }
            "turn/completed" => {
                let turn = &params["turn"];
                let status = turn["status"].as_str().unwrap_or("");
                if status == "completed" {
                    vec![Ev { kind: "done".into(), status: "done".into(), ref_id, ..Default::default() }]
                } else {
                    let msg = s(&turn["error"]["message"]);
                    vec![Ev { kind: "done".into(), status: "failed".into(), ref_id,
                              text: if msg.is_empty() {
                                  format!("Codex turn {}", if status.is_empty() { "failed" } else { status })
                              } else { msg }, ..Default::default() }]
                }
            }
            "thread/started" => vec![Ev { kind: "status".into(), status: "active".into(),
                ref_id: params["thread"]["id"].as_str().unwrap_or(&ref_id).into(), ..Default::default() }],
            "turn/started" => vec![Ev { kind: "status".into(), status: "active".into(), ref_id, ..Default::default() }],
            "error" => {
                let msg = s(&params["error"]["message"]);
                vec![Ev { kind: "status".into(), status: "active".into(), ref_id,
                          meta: clip(&(if params["willRetry"].as_bool() == Some(true) {
                              format!("retrying: {msg}")
                          } else { msg }), 300), ..Default::default() }]
            }
            "warning" | "guardianWarning" | "configWarning" | "deprecationNotice" =>
                vec![Ev { kind: "raw".into(),
                          text: clip(params["message"].as_str().unwrap_or(method), 2000),
                          ref_id, ..Default::default() }],
            "model/rerouted" => vec![Ev { kind: "status".into(), status: "active".into(),
                                          meta: "model rerouted".into(), ref_id, ..Default::default() }],
            "thread/tokenUsage/updated" => {
                let tu = &params["tokenUsage"];
                if tu.is_object() && (!tu["total"].is_null() || !tu["last"].is_null()) {
                    vec![Ev { kind: "usage".into(), ref_id,
                              meta: json!({"total": tu["total"], "last": tu["last"]}).to_string(),
                              ..Default::default() }]
                } else { vec![] }
            }
            m if m.starts_with("item/autoApprovalReview/") => vec![Ev {
                kind: "status".into(), status: "active".into(), ref_id,
                meta: format!("auto-review {}", m.rsplit('/').next().unwrap_or("")), ..Default::default() }],
            _ => vec![],
        };
    }
    if obj.get("id").is_some() && (obj.get("result").is_some() || obj.get("error").is_some()) {
        if obj["error"].is_object() {
            return vec![Ev { kind: "done".into(), status: "failed".into(),
                text: obj["error"]["message"].as_str().unwrap_or("Codex request failed").into(),
                ..Default::default() }];
        }
        return vec![Ev { kind: "status".into(), status: "active".into(),
                         ref_id: s(&obj["result"]["thread"]["id"]), ..Default::default() }];
    }
    // codex exec --json fallback shapes.
    let t = obj["type"].as_str().unwrap_or("");
    let ref_id = s(&obj["thread_id"]);
    match t {
        "thread.started" | "turn.started" =>
            vec![Ev { kind: "status".into(), status: "active".into(), ref_id, ..Default::default() }],
        "turn.completed" => vec![Ev { kind: "done".into(), status: "done".into(), ref_id,
            meta: usage_meta(&obj["usage"], None, true), ..Default::default() }],
        "turn.failed" => vec![Ev { kind: "done".into(), status: "failed".into(), ref_id,
            text: s(&obj["error"]["message"]), ..Default::default() }],
        "error" => vec![Ev { kind: "error".into(), ref_id,
            text: obj["message"].as_str().map(|v| v.to_string()).unwrap_or_else(|| obj.to_string()),
            ..Default::default() }],
        "item.started" => {
            let item = &obj["item"];
            if item["type"].as_str() == Some("command_execution") {
                vec![Ev { kind: "tool_use".into(), name: "command_execution".into(),
                          text: s(&item["id"]), meta: s(&item["command"]), ref_id, ..Default::default() }]
            } else { vec![] }
        }
        "item.completed" => {
            let item = &obj["item"];
            match item["type"].as_str() {
                Some("agent_message") => {
                    let piece = s(&item["text"]);
                    if piece.is_empty() { vec![] }
                    else { vec![Ev { kind: "text".into(), text: piece, ref_id, ..Default::default() }] }
                }
                Some("command_execution") => vec![Ev { kind: "tool_result".into(),
                    text: s(&item["id"]),
                    status: if !matches!(item["exit_code"], Value::Null)
                        && item["exit_code"].as_i64() != Some(0) { "error".into() } else { "ok".into() },
                    meta: clip_ellipsis(&s(&item["aggregated_output"])), ref_id, ..Default::default() }],
                Some("reasoning") => {
                    let piece = s(&item["text"]);
                    if piece.is_empty() { vec![] }
                    else { vec![Ev { kind: "thinking".into(), text: piece, ref_id, ..Default::default() }] }
                }
                Some(kind @ ("file_change" | "patch_apply" | "mcp_tool_call" | "web_search")) =>
                    vec![Ev { kind: "tool_result".into(), text: s(&item["id"]), name: kind.into(),
                              status: "ok".into(),
                              meta: clip_ellipsis(&clip(&item.to_string(), MAX_TEXT_CHUNK)),
                              ref_id, ..Default::default() }],
                _ => vec![],
            }
        }
        _ => vec![],
    }
}
fn parse_hermes_oneshot(line: &str) -> Vec<Ev> {
    if let Some(obj) = parse_json_line(line) {
        let t = obj["type"].as_str().unwrap_or("");
        let ref_id = s(&obj["session_id"]);
        return match t {
            "system" if obj["subtype"].as_str() == Some("init") =>
                vec![Ev { kind: "status".into(), status: "active".into(), ref_id, ..Default::default() }],
            "text" => {
                let piece = s(&obj["text"]);
                if piece.is_empty() { vec![] }
                else { vec![Ev { kind: "text_delta".into(), text: piece, ref_id, ..Default::default() }] }
            }
            "tool_use" => vec![Ev { kind: "tool_use".into(),
                name: obj["name"].as_str().unwrap_or("tool").into(), text: s(&obj["tool_call_id"]),
                meta: input_summary(obj["name"].as_str().unwrap_or(""), &obj["input"]),
                ref_id, ..Default::default() }],
            "tool_result" => {
                let out = match &obj["output"] {
                    Value::String(v) => v.clone(),
                    Value::Null => String::new(),
                    other => clip(&other.to_string(), MAX_TEXT_CHUNK),
                };
                vec![Ev { kind: "tool_result".into(), text: s(&obj["tool_call_id"]),
                    name: s(&obj["name"]),
                    status: if obj["is_error"].as_bool() == Some(true) { "error".into() } else { "ok".into() },
                    meta: clip_ellipsis(&out), ref_id, ..Default::default() }]
            }
            "result" => vec![Ev { kind: "done".into(), ref_id,
                status: if !matches!(obj["exit_code"], Value::Null)
                    && obj["exit_code"].as_i64() != Some(0) { "failed".into() } else { "done".into() },
                meta: usage_meta(&obj["usage"], obj["cost_usd"].as_f64(), false), ..Default::default() }],
            _ => vec![Ev::text("raw", clip(line.trim_end_matches('\n'), 2000))],
        };
    }
    let text = line.trim_end_matches('\n');
    let stripped = text.trim();
    if stripped.is_empty() { return vec![]; }
    if let Some(rest) = stripped.strip_prefix("session_id:") {
        return vec![Ev { kind: "status".into(), status: "active".into(),
                         ref_id: rest.trim().into(), ..Default::default() }];
    }
    if let Some(rest) = stripped.strip_prefix("Session: ") {
        return vec![Ev { kind: "status".into(), status: "active".into(),
                         ref_id: rest.trim().into(), ..Default::default() }];
    }
    if stripped.contains("security scanner")
        || stripped.chars().next().map(|c| "┌└│─".contains(c)).unwrap_or(false)
        || stripped.starts_with("Reading additional input")
        || stripped.to_lowercase().starts_with("warning:") {
        return vec![Ev::text("raw", clip(text, 2000))];
    }
    if stripped.starts_with("Failed to initialize") || stripped.starts_with("API call failed")
        || stripped.starts_with("Error:") || stripped.starts_with("error:") {
        return vec![Ev::text("error", clip(stripped, 2000))];
    }
    vec![Ev::text("text_delta", format!("{text}\n"))]
}
fn parse_opencode(line: &str) -> Vec<Ev> {
    let Some(obj) = parse_json_line(line) else {
        let text = line.trim();
        return if text.is_empty() { vec![] } else { vec![Ev::text("raw", clip(text, 2000))] };
    };
    let ref_id = s(&obj["sessionID"]);
    let part = if obj["part"].is_object() { &obj["part"] } else { &Value::Null };
    match obj["type"].as_str() {
        Some("step_start") => vec![Ev { kind: "status".into(), status: "active".into(), ref_id, ..Default::default() }],
        Some("reasoning") => {
            let piece = s(&part["text"]);
            if piece.is_empty() { vec![] }
            else { vec![Ev { kind: "thinking".into(), text: piece, ref_id, ..Default::default() }] }
        }
        Some("text") => {
            let piece = s(&part["text"]);
            if piece.is_empty() { vec![] }
            else { vec![Ev { kind: "text_delta".into(), text: piece, ref_id, ..Default::default() }] }
        }
        Some("tool_use") => {
            let state = if part["state"].is_object() { &part["state"] } else { &Value::Null };
            let tool = part["tool"].as_str().unwrap_or("tool").to_string();
            let call_id = part["callID"].as_str().or_else(|| part["id"].as_str())
                .unwrap_or(&tool).to_string();
            let mut out = vec![Ev { kind: "tool_use".into(), name: tool.clone(), text: call_id.clone(),
                meta: input_summary(&tool, &state["input"]), ref_id: ref_id.clone(), ..Default::default() }];
            let status = state["status"].as_str().unwrap_or("");
            if status == "completed" || status == "error" {
                let output = match if state["output"].is_null() { &state["error"] } else { &state["output"] } {
                    Value::String(v) => v.clone(),
                    Value::Null => String::new(),
                    other => clip(&other.to_string(), MAX_TEXT_CHUNK),
                };
                out.push(Ev { kind: "tool_result".into(), text: call_id, name: tool,
                    status: if status == "error" { "error".into() } else { "ok".into() },
                    meta: clip_ellipsis(&output), ref_id, ..Default::default() });
            }
            out
        }
        Some("step_finish") => {
            let tokens = &part["tokens"];
            let usage = json!({"input_tokens": tokens["input"], "output_tokens": tokens["output"],
                "cache_read_input_tokens": tokens["cache"]["read"],
                "cache_creation_input_tokens": tokens["cache"]["write"]});
            let reason = part["reason"].as_str().unwrap_or("");
            if !reason.is_empty() && reason != "stop" && reason != "tool-calls" {
                vec![Ev { kind: "done".into(), status: "failed".into(), ref_id,
                          text: format!("OpenCode step finished: {reason}"),
                          meta: usage_meta(&usage, part["cost"].as_f64(), false), ..Default::default() }]
            } else if reason == "tool-calls" {
                vec![Ev { kind: "status".into(), status: "active".into(), ref_id, ..Default::default() }]
            } else {
                vec![Ev { kind: "done".into(), status: "done".into(), ref_id,
                          meta: usage_meta(&usage, part["cost"].as_f64(), false), ..Default::default() }]
            }
        }
        Some(kind @ ("error" | "retry")) => {
            let err = &obj["error"];
            let mut msg = match err {
                Value::Object(_) => err["message"].as_str()
                    .or_else(|| err["data"]["message"].as_str())
                    .or_else(|| err["name"].as_str())
                    .or_else(|| err["type"].as_str()).unwrap_or("").to_string(),
                Value::Null => String::new(),
                other => s(other),
            };
            if err.is_object() {
                if let Some(status) = err["status"].as_i64() {
                    if !msg.is_empty() && !msg.contains(&status.to_string()) {
                        msg = format!("{msg} (HTTP {status})");
                    }
                }
            }
            if msg.is_empty() { msg = "OpenCode error".into(); }
            if kind == "retry" {
                let attempt = &obj["attempt"];
                let label = if attempt.is_null() { format!("OpenCode retrying: {msg}") }
                            else { format!("OpenCode retrying (attempt {attempt}): {msg}") };
                vec![Ev { kind: "thinking".into(), text: clip(&label, 2000), ref_id: ref_id.clone(), ..Default::default() },
                     Ev { kind: "status".into(), status: "active".into(), ref_id, ..Default::default() }]
            } else {
                vec![Ev { kind: "error".into(), text: clip(&msg, 2000), ref_id: ref_id.clone(), ..Default::default() },
                     Ev { kind: "done".into(), status: "failed".into(), text: clip(&msg, 2000), ref_id, ..Default::default() }]
            }
        }
        _ => vec![Ev { kind: "raw".into(), text: clip(line.trim_end_matches('\n'), 2000), ref_id, ..Default::default() }],
    }
}
fn parse_pi(line: &str) -> Vec<Ev> {
    let Some(obj) = parse_json_line(line) else {
        let text = line.trim();
        if text.is_empty() { return vec![]; }
        let low = text.to_lowercase();
        if low.starts_with("error") || low.starts_with("fatal")
            || low.contains("no models matching") || low.contains("not logged in")
            || (low.contains("login") && (low.contains("radius") || low.contains("auth"))) {
            return vec![Ev::text("error", clip(text, 2000))];
        }
        return vec![Ev::text("raw", clip(text, 2000))];
    };
    match obj["type"].as_str() {
        Some("session") => vec![Ev { kind: "status".into(), status: "active".into(),
                                     ref_id: s(&obj["id"]), ..Default::default() }],
        Some("message_update") => {
            let ev = &obj["assistantMessageEvent"];
            let delta = s(&ev["delta"]);
            match ev["type"].as_str() {
                Some("text_delta") if !delta.is_empty() => vec![Ev::text("text_delta", delta)],
                Some("thinking_delta") if !delta.is_empty() => vec![Ev::text("thinking", delta)],
                _ => vec![],
            }
        }
        Some("tool_execution_start") => vec![Ev { kind: "tool_use".into(),
            name: obj["toolName"].as_str().unwrap_or("tool").into(), text: s(&obj["toolCallId"]),
            meta: input_summary(obj["toolName"].as_str().unwrap_or(""), &obj["args"]), ..Default::default() }],
        Some("tool_execution_end") => {
            let parts: Vec<String> = blocks(&obj["result"]["content"]).iter()
                .filter(|b| b["type"].as_str() == Some("text"))
                .map(|b| s(&b["text"])).collect();
            vec![Ev { kind: "tool_result".into(), text: s(&obj["toolCallId"]),
                name: s(&obj["toolName"]),
                status: if obj["isError"].as_bool() == Some(true) { "error".into() } else { "ok".into() },
                meta: clip_ellipsis(&parts.join("\n")), ..Default::default() }]
        }
        Some("message_end") => {
            let msg = &obj["message"];
            if msg["role"].as_str() == Some("assistant") && msg["stopReason"].as_str() == Some("error") {
                vec![Ev::text("error", clip(msg["errorMessage"].as_str().unwrap_or("Pi model call failed"), 2000))]
            } else { vec![] }
        }
        Some("auto_retry_end") if obj["success"].as_bool() == Some(false) =>
            vec![Ev { kind: "done".into(), status: "failed".into(),
                      text: clip(obj["finalError"].as_str().unwrap_or("Pi model call failed"), 2000),
                      ..Default::default() }],
        Some("agent_settled") => {
            if obj["aborted"].as_bool() == Some(true) {
                vec![Ev { kind: "done".into(), status: "failed".into(), text: "Pi run aborted".into(), ..Default::default() }]
            } else {
                vec![Ev { kind: "done".into(), status: "done".into(), ..Default::default() }]
            }
        }
        Some("auto_retry_start") => vec![Ev::text("raw", "pi auto-retry".into())],
        _ => vec![Ev::text("raw", clip(line.trim_end_matches('\n'), 2000))],
    }
}

// ---------------------------------------------------------------------------
// Hermes ACP state machine (services/chat/hermes_acp.py)
// ---------------------------------------------------------------------------
struct AcpCtx {
    stage: String,
    next_id: i64,
    pending: HashMap<i64, String>,
    session_id: String,
    replay: bool,
    outbox: Vec<String>,
    prompt: String,
    attachments: Vec<Value>,
    model: String,
    ref_id: String,
    cwd: String,
    acp_mode: String,
    tried_new: bool,
}
impl AcpCtx {
    fn new(turn: &Turn, mode: &str) -> Self {
        let model = if turn.model.starts_with("native:nous/") {
            turn.model.split_once('/').map(|(_, m)| m.to_string()).unwrap_or_default()
        } else { turn.model.clone() };
        AcpCtx { stage: "init".into(), next_id: 0, pending: HashMap::new(),
            session_id: String::new(), replay: false, outbox: vec![],
            prompt: turn.prompt.clone(), attachments: turn.attachments.clone(),
            model, ref_id: turn.ref_id.clone(), cwd: turn.cwd.clone(),
            acp_mode: match mode { "ask" => "default", "full" => "dont_ask", _ => "accept_edits" }.into(),
            tried_new: false }
    }
    fn send(&mut self, method: &str, params: Value) {
        self.next_id += 1;
        self.pending.insert(self.next_id, method.to_string());
        self.outbox.push(json!({"jsonrpc": "2.0", "id": self.next_id,
                                "method": method, "params": params}).to_string());
    }
    fn drain(&mut self) -> Vec<String> { std::mem::take(&mut self.outbox) }
    fn start(&mut self) -> Vec<String> {
        self.send("initialize", json!({"protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false},
                                   "terminal": false},
            "clientInfo": {"name": "atlas-dashboard", "version": "1"}}));
        self.drain()
    }
    fn prompt_blocks(&self) -> Vec<Value> {
        let mut blocks: Vec<Value> = vec![];
        if !self.prompt.is_empty() { blocks.push(json!({"type": "text", "text": self.prompt})); }
        for att in &self.attachments {
            let images = att["images"].as_array().cloned().unwrap_or_default();
            for img in &images {
                match std::fs::read(s(&img["path"])) {
                    Ok(data) => blocks.push(json!({"type": "image",
                        "data": B64STD.encode(&data), "mimeType": img["mime"]})),
                    Err(_) => blocks.push(json!({"type": "text",
                        "text": format!("[Attached {} {:?} saved at {}]",
                            s(&att["kind"]), s(&att["name"]), s(&att["path"]))})),
                }
            }
            if att["kind"].as_str() == Some("video") && images.is_empty() {
                blocks.push(json!({"type": "text",
                    "text": format!("[Attached video {:?} saved at {}; no frames could be extracted.]",
                        s(&att["name"]), s(&att["path"]))}));
            }
        }
        if blocks.is_empty() { blocks.push(json!({"type": "text", "text": ""})); }
        blocks
    }
    fn queue_prompt(&mut self) {
        self.stage = "prompt".into();
        let blocks = self.prompt_blocks();
        self.send("session/prompt", json!({"sessionId": self.session_id, "prompt": blocks}));
    }
    fn after_session(&mut self) {
        self.stage = "mode".into();
        self.send("session/set_mode", json!({"sessionId": self.session_id, "modeId": self.acp_mode}));
    }
    fn after_mode(&mut self) {
        if !self.model.is_empty() {
            self.stage = "model".into();
            self.send("session/set_model", json!({"sessionId": self.session_id, "modelId": self.model}));
        } else {
            self.queue_prompt();
        }
    }
    fn fail(&mut self, message: String) -> Vec<Ev> {
        self.stage = "failed".into();
        vec![Ev::text("error", message.clone()),
             Ev { kind: "done".into(), status: "failed".into(), text: message, ..Default::default() }]
    }
    fn parse(&mut self, line: &str) -> Vec<Ev> {
        let text = line.trim();
        if text.is_empty() { return vec![]; }
        let Ok(obj) = serde_json::from_str::<Value>(text) else {
            return vec![Ev::text("raw", clip(text, 2000))];
        };
        if !obj.is_object() { return vec![Ev::text("raw", clip(text, 2000))]; }
        if let Some(method) = obj["method"].as_str() {
            if obj.get("id").is_some() {
                if method == "session/request_permission" {
                    return vec![self.permission_event(&obj)];
                }
                self.outbox.push(json!({"jsonrpc": "2.0", "id": obj["id"],
                    "error": {"code": -32601,
                              "message": format!("atlas dashboard does not implement {method}")}}).to_string());
                return vec![Ev::text("raw", format!("unsupported ACP client method {method}"))];
            }
            return self.notification(&obj);
        }
        if obj.get("id").is_some() { return self.response(&obj); }
        vec![Ev::text("raw", clip(text, 2000))]
    }
    fn response(&mut self, obj: &Value) -> Vec<Ev> {
        let Some(id) = obj["id"].as_i64() else {
            return vec![Ev::text("raw", clip(&obj.to_string(), 2000))];
        };
        let Some(method) = self.pending.remove(&id) else {
            return vec![Ev::text("raw", clip(&obj.to_string(), 2000))];
        };
        let error = &obj["error"];
        let result = if obj["result"].is_object() { &obj["result"] } else { &Value::Null };
        let err_text = |e: &Value| clip(e["message"].as_str().unwrap_or(&e.to_string()), 500);
        match method.as_str() {
            "initialize" => {
                if !error.is_null() {
                    return self.fail(format!("Hermes ACP initialize failed: {}", err_text(error)));
                }
                self.stage = "session".into();
                if !self.ref_id.is_empty() {
                    self.replay = true;
                    self.send("session/resume", json!({"sessionId": self.ref_id,
                        "cwd": self.cwd, "mcpServers": []}));
                } else {
                    self.tried_new = true;
                    self.send("session/new", json!({"cwd": self.cwd, "mcpServers": []}));
                }
                vec![]
            }
            "session/new" | "session/resume" => {
                self.replay = false;
                if !error.is_null() {
                    if method == "session/resume" && !self.tried_new {
                        self.tried_new = true;
                        self.ref_id = String::new();
                        self.send("session/new", json!({"cwd": self.cwd, "mcpServers": []}));
                        return vec![Ev::text("raw", "ACP resume failed; new session".into())];
                    }
                    return self.fail(format!("Hermes ACP {method} failed: {}", err_text(error)));
                }
                self.session_id = result["sessionId"].as_str()
                    .filter(|v| !v.is_empty()).unwrap_or(&self.ref_id).to_string();
                if self.session_id.is_empty() {
                    return self.fail("Hermes ACP returned no session id".into());
                }
                let sid = self.session_id.clone();
                self.after_session();
                vec![Ev { kind: "status".into(), status: "active".into(), ref_id: sid, ..Default::default() }]
            }
            "session/set_mode" => {
                self.after_mode();
                if error.is_null() { vec![] }
                else { vec![Ev::text("raw", format!("ACP set_mode error: {}", err_text(error)))] }
            }
            "session/set_model" => {
                self.queue_prompt();
                if error.is_null() { vec![] }
                else { vec![Ev::text("raw", format!("ACP set_model error: {}", err_text(error)))] }
            }
            "session/prompt" => {
                self.stage = "ready".into();
                if !error.is_null() {
                    return vec![Ev { kind: "done".into(), status: "failed".into(),
                        text: format!("Hermes ACP prompt failed: {}", err_text(error)),
                        ref_id: self.session_id.clone(), ..Default::default() }];
                }
                let stop = result["stopReason"].as_str().unwrap_or("end_turn");
                if stop == "end_turn" {
                    vec![Ev { kind: "done".into(), status: "done".into(),
                              ref_id: self.session_id.clone(), ..Default::default() }]
                } else {
                    vec![Ev { kind: "done".into(), status: "failed".into(),
                              text: format!("Hermes stopped: {stop}"),
                              ref_id: self.session_id.clone(), ..Default::default() }]
                }
            }
            _ => vec![Ev::text("raw", clip(&obj.to_string(), 2000))],
        }
    }
    fn notification(&mut self, obj: &Value) -> Vec<Ev> {
        if obj["method"].as_str() != Some("session/update") {
            return vec![Ev::text("raw", clip(&obj.to_string(), 2000))];
        }
        let params = &obj["params"];
        let update = &params["update"];
        let kind = update["sessionUpdate"].as_str().unwrap_or("");
        let ref_id = params["sessionId"].as_str()
            .filter(|v| !v.is_empty()).unwrap_or(&self.session_id).to_string();
        if kind == "agent_thought_chunk" && !self.replay {
            let piece = s(&update["content"]["text"]);
            return if piece.is_empty() { vec![] }
                   else { vec![Ev { kind: "thinking".into(), text: piece, ref_id, ..Default::default() }] };
        }
        if self.replay || ["user_message_chunk", "available_commands_update", "usage_update",
                           "plan", "current_mode_update", "session_info_update",
                           "config_option_update"].contains(&kind) {
            return vec![];
        }
        match kind {
            "agent_message_chunk" => {
                let piece = s(&update["content"]["text"]);
                if piece.is_empty() { vec![] }
                else { vec![Ev { kind: "text_delta".into(), text: piece, ref_id, ..Default::default() }] }
            }
            "tool_call" => vec![Ev { kind: "tool_use".into(), name: acp_tool_name(update),
                text: s(&update["toolCallId"]),
                meta: clip_ellipsis(update["title"].as_str()
                    .or_else(|| update["kind"].as_str()).unwrap_or("tool")),
                ref_id, ..Default::default() }],
            "tool_call_update" => {
                let status = update["status"].as_str().unwrap_or("");
                if status != "completed" && status != "failed" { return vec![]; }
                vec![Ev { kind: "tool_result".into(), text: s(&update["toolCallId"]),
                    name: acp_tool_name(update),
                    status: if status == "failed" { "error".into() } else { "ok".into() },
                    meta: clip_ellipsis(&acp_content_text(&update["content"])),
                    ref_id, ..Default::default() }]
            }
            _ => vec![Ev::text("raw", clip(&obj.to_string(), 2000))],
        }
    }
    fn permission_event(&self, obj: &Value) -> Ev {
        let params = &obj["params"];
        let tool_call = &params["toolCall"];
        let options: Vec<Value> = params["options"].as_array().cloned().unwrap_or_default()
            .into_iter().filter(|o| o.is_object() && !s(&o["optionId"]).is_empty()).collect();
        let raw = &tool_call["rawInput"];
        let title = tool_call["title"].as_str().unwrap_or("Approval requested").to_string();
        let tool = acp_tool_name(tool_call);
        let mut inp = json!({});
        let mut detail = String::new();
        if raw["arguments"].is_object() { inp = raw["arguments"].clone(); }
        if let Some(cmd) = raw["command"].as_str().filter(|v| !v.is_empty()) {
            inp = json!({"command": cmd});
            detail = cmd.to_string();
        }
        if detail.is_empty() {
            detail = acp_diff_detail(tool_call);
            if detail.is_empty() {
                detail = inp["path"].as_str().or_else(|| inp["file_path"].as_str())
                    .unwrap_or(&title).to_string();
            }
        }
        let option_ids: Vec<String> = options.iter().map(|o| s(&o["optionId"])).collect();
        let request_id = format!("hermes-acp-{}", uuid_hex());
        let payload = json!({
            "request_id": request_id, "provider": "hermes", "transport": "acp",
            "rpc_id": obj["id"], "tool_name": tool, "display_name": tool,
            "description": title,
            "decision_reason": raw["description"].as_str().unwrap_or(""),
            "input": inp, "detail": clip(&detail, 20000),
            "options": options.iter().map(|o| json!({"optionId": o["optionId"],
                "kind": s(&o["kind"]), "name": s(&o["name"])})).collect::<Vec<_>>(),
            "can_always": option_ids.iter().any(|i| i == "allow_always" || i == "allow_session"),
            "timeout_s": 50.0,
        });
        Ev { kind: "approval_request".into(), name: tool, text: request_id,
             meta: payload.to_string(),
             ref_id: params["sessionId"].as_str()
                 .filter(|v| !v.is_empty()).unwrap_or(&self.session_id).into(),
             ..Default::default() }
    }
}
fn acp_tool_name(update: &Value) -> String {
    if let Some(t) = update["rawInput"]["tool"].as_str().filter(|v| !v.is_empty()) {
        return t.to_string();
    }
    match update["kind"].as_str() {
        Some("execute") => "terminal", Some("edit") => "edit", Some("read") => "read",
        Some("search") => "search", Some("fetch") => "fetch", Some("think") => "think",
        Some("delete") => "delete", Some("move") => "move", _ => "tool",
    }.into()
}
fn acp_content_text(content: &Value) -> String {
    let mut parts: Vec<String> = vec![];
    if let Some(items) = content.as_array() {
        for item in items {
            if !item.is_object() { continue; }
            if let Some(t) = item["content"]["text"].as_str().filter(|v| !v.is_empty()) {
                parts.push(t.to_string());
            } else if item["type"].as_str() == Some("diff") {
                parts.push(format!("diff: {}", s(&item["path"])));
            } else if let Some(t) = item["text"].as_str().filter(|v| !v.is_empty()) {
                parts.push(t.to_string());
            }
        }
    }
    parts.join("\n")
}
fn acp_diff_detail(tool_call: &Value) -> String {
    if let Some(items) = tool_call["content"].as_array() {
        for item in items {
            if item["type"].as_str() == Some("diff") {
                return clip(&format!("{}\n{}", s(&item["path"]), s(&item["newText"])), 20000);
            }
        }
    }
    String::new()
}
fn hermes_approval_record(payload: &Value, decision: &str) -> Value {
    let ids: Vec<String> = payload["options"].as_array().cloned().unwrap_or_default()
        .iter().map(|o| s(&o["optionId"])).collect();
    let want: String = match decision {
        "allow" => "allow_once".into(),
        "always" => ["allow_always", "allow_session", "allow_once"].iter()
            .find(|i| ids.iter().any(|x| x == *i)).map(|i| i.to_string()).unwrap_or_default(),
        _ => if ids.iter().any(|i| i == "deny") { "deny".into() } else { String::new() },
    };
    let outcome = if !want.is_empty() && ids.contains(&want) {
        json!({"outcome": "selected", "optionId": want})
    } else if (decision == "allow" || decision == "always") && !ids.is_empty() {
        json!({"outcome": "selected", "optionId": ids[0]})
    } else {
        json!({"outcome": "cancelled"})
    };
    json!({"jsonrpc": "2.0", "id": payload["rpc_id"], "result": {"outcome": outcome}})
}

// ---------------------------------------------------------------------------
// Runtime registry (services/chat/runtime.py)
// ---------------------------------------------------------------------------
struct Approval {
    payload: Value,
    turn_id: String,
    agent: String,
    cwd: String,
    tool: String,
    rule_id: String,
    expires_at: i64,
    future: Option<tokio::sync::oneshot::Sender<String>>,
}
#[derive(Clone)]
struct Queued {
    prompt: String,
    attachments: Vec<Value>,
    lane: String,
    message_id: String,
    display: Option<String>,
    harness_prompt: Option<String>,
}
struct Live {
    busy: AtomicBool,
    cancel: AtomicBool,
    deleting: AtomicBool,
    pid: Mutex<Option<u32>>,
    stdin: tokio::sync::Mutex<Option<tokio::process::ChildStdin>>,
    approvals: Mutex<HashMap<String, Approval>>,
    queue: Mutex<VecDeque<Queued>>,
}
impl Live {
    fn new() -> Self {
        Live { busy: AtomicBool::new(false), cancel: AtomicBool::new(false),
               deleting: AtomicBool::new(false), pid: Mutex::new(None),
               stdin: tokio::sync::Mutex::new(None),
               approvals: Mutex::new(HashMap::new()), queue: Mutex::new(VecDeque::new()) }
    }
}
fn registry() -> &'static Mutex<HashMap<String, Arc<Live>>> {
    static REG: OnceLock<Mutex<HashMap<String, Arc<Live>>>> = OnceLock::new();
    REG.get_or_init(|| Mutex::new(HashMap::new()))
}
fn live(sid: &str) -> Arc<Live> {
    registry().lock().unwrap().entry(sid.to_string())
        .or_insert_with(|| Arc::new(Live::new())).clone()
}
fn live_existing(sid: &str) -> Option<Arc<Live>> {
    registry().lock().unwrap().get(sid).cloned()
}
pub(crate) fn busy_ids() -> Vec<String> {
    registry().lock().unwrap().iter()
        .filter(|(_, l)| l.busy.load(Ordering::SeqCst))
        .map(|(k, _)| k.clone()).collect()
}
pub(crate) fn is_busy(sid: &str) -> bool {
    live_existing(sid).map(|l| l.busy.load(Ordering::SeqCst)).unwrap_or(false)
}
pub(crate) fn queued_count(sid: &str) -> usize {
    live_existing(sid).map(|l| l.queue.lock().unwrap().len()).unwrap_or(0)
}
pub(crate) fn pending_approvals(sid: &str) -> Vec<String> {
    live_existing(sid).map(|l| l.approvals.lock().unwrap().keys().cloned().collect())
        .unwrap_or_default()
}
pub(crate) fn is_cancelled(sid: &str) -> bool {
    live_existing(sid).map(|l| l.cancel.load(Ordering::SeqCst)).unwrap_or(false)
}
pub(crate) fn pending_approval_details(sid: &str) -> Vec<Value> {
    let Some(l) = live_existing(sid) else { return vec![] };
    let guard = l.approvals.lock().unwrap();
    guard.iter().map(|(id, entry)| {
        let (tool, title, detail, _reason) = approval_summary(&entry.payload);
        json!({"session_id": sid, "approval_id": id,
               "tool": if entry.tool.is_empty() { tool } else { entry.tool.clone() },
               "title": title, "detail": detail,
               "expires_at": entry.expires_at})
    }).collect()
}
pub(crate) fn pending_approval_details_all() -> Vec<Value> {
    let sids: Vec<String> = registry().lock().unwrap().keys().cloned().collect();
    sids.iter().flat_map(|sid| pending_approval_details(sid)).collect()
}
fn kill_group(pid: u32, sig: &str) {
    // No libc in this lane's deps; the system kill(1) signals the group
    // (spawn uses process_group(0), so pgid == pid).
    let _ = std::process::Command::new("kill").arg(format!("-{sig}"))
        .arg(format!("-{pid}")).stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null()).status();
}
pub(crate) async fn cancel_turn(c: &Cfg, sid: &str) -> bool {
    evict_warm(sid);
    let Some(l) = live_existing(sid) else { return false };
    for request_id in pending_approvals(sid) {
        resolve_approval(c, sid, &request_id, "deny").await;
    }
    let pid = *l.pid.lock().unwrap();
    if let Some(pid) = pid {
        l.cancel.store(true, Ordering::SeqCst);
        kill_group(pid, "TERM");
        return true;
    }
    if l.busy.load(Ordering::SeqCst) {
        l.cancel.store(true, Ordering::SeqCst);
    }
    false
}
pub(crate) async fn cancel_and_wait(c: &Cfg, sid: &str, timeout_s: u64) -> bool {
    cancel_turn(c, sid).await;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    let start = std::time::Instant::now();
    while std::time::Instant::now() < deadline {
        let Some(l) = live_existing(sid) else { return true };
        if !l.busy.load(Ordering::SeqCst) { return true; }
        if start.elapsed().as_secs() >= 5 {
            if let Some(pid) = *l.pid.lock().unwrap() { kill_group(pid, "KILL"); }
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    !is_busy(sid)
}
pub(crate) async fn forget_session(c: &Cfg, sid: &str) {
    evict_warm(sid);
    cancel_and_wait(c, sid, 30).await;
    registry().lock().unwrap().remove(sid);
    let mut h = hub().lock().unwrap();
    h.rings.remove(sid);
    h.seq.remove(sid);
}
async fn write_stdin(sid: &str, record: &str) {
    if let Some(l) = live_existing(sid) {
        let mut guard = l.stdin.lock().await;
        if let Some(stdin) = guard.as_mut() {
            let _ = stdin.write_all(record.as_bytes()).await;
            let _ = stdin.write_all(b"\n").await;
            let _ = stdin.flush().await;
        }
    }
}
pub(crate) async fn resolve_approval(c: &Cfg, sid: &str, request_id: &str, decision: &str) -> bool {
    let Some(l) = live_existing(sid) else { return false };
    let Some(entry) = l.approvals.lock().unwrap().remove(request_id) else { return false };
    let mut rule_id = entry.rule_id.clone();
    if decision == "always" {
        if let Some(rule) = create_rule(c, &entry.agent, &entry.tool, &entry.payload, &entry.cwd) {
            rule_id = s(&rule["id"]);
        }
    }
    let harness_decision = if decision == "always" || decision == "remembered" { "allow" } else { decision };
    let provider = entry.payload["provider"].as_str().unwrap_or("").to_string();
    let mut recorded = decision.to_string();
    if provider == "atlas" {
        if harness_decision != "allow" {
            recorded = if decision == "timeout" { "timeout".into() } else { "deny".into() };
        }
        if let Some(fut) = entry.future { let _ = fut.send(recorded.clone()); }
    } else if provider == "hermes" {
        if harness_decision != "allow" && harness_decision != "always" {
            recorded = if decision == "timeout" { "timeout".into() } else { "deny".into() };
        }
        let record = hermes_approval_record(&entry.payload, harness_decision);
        write_stdin(sid, &record.to_string()).await;
    } else if provider == "codex" {
        if harness_decision != "allow" && harness_decision != "always" {
            recorded = if decision == "timeout" { "timeout".into() } else { "deny".into() };
        }
        let record = json!({"id": entry.payload["rpc_id"],
                            "result": codex_approval_result(&entry.payload, harness_decision)});
        write_stdin(sid, &record.to_string()).await;
    } else {
        // Claude control_response.
        let response = if harness_decision == "allow" {
            json!({"behavior": "allow",
                   "updatedInput": if entry.payload["input"].is_object() {
                       entry.payload["input"].clone() } else { json!({}) }})
        } else {
            recorded = if decision == "timeout" { "timeout".into() } else { "deny".into() };
            json!({"behavior": "deny",
                   "message": if decision == "timeout" {
                       "Approval timed out; action denied."
                   } else { "User denied this action." }})
        };
        let record = json!({"type": "control_response",
            "response": {"subtype": "success", "request_id": request_id, "response": response}});
        write_stdin(sid, &record.to_string()).await;
    }
    let frame = publish_frame(sid, json!({"t": "approval_decision", "sid": sid,
        "turn": entry.turn_id, "approval_id": request_id, "decision": recorded}));
    add_event(c, sid, "approval_decision",
        entry.payload["tool_name"].as_str().unwrap_or(""), &recorded, request_id,
        &json!({"approval_id": request_id, "decision": recorded, "rule_id": rule_id}).to_string(),
        &entry.turn_id, frame["seq"].as_i64());
    true
}
pub(crate) struct TurnCtx {
    cfg: Cfg,
    sid: String,
    turn_id: String,
    agent: String,
    cwd: String,
    text_parts: Vec<String>,
    text_len: usize,
    streamed: bool,
    thinking_buf: String,
    last_error: String,
    last_raw: String,
    last_seq: i64,
    ref_seen: String,
    usage_baseline: Option<(i64, i64, i64)>,
    usage_latest: Option<(i64, i64, i64)>,
}
impl TurnCtx {
    fn emit(&mut self, kind: &str, mut fields: Value) -> Value {
        if let Some(o) = fields.as_object_mut() {
            o.insert("t".into(), json!(kind));
            o.insert("sid".into(), json!(self.sid));
            o.insert("turn".into(), json!(self.turn_id));
        }
        let frame = publish_frame(&self.sid, fields);
        self.last_seq = frame["seq"].as_i64().unwrap_or(0);
        frame
    }
    fn register_approval(&mut self, ev: &Ev) {
        let payload: Value = serde_json::from_str(&ev.meta).unwrap_or(json!({}));
        let request_id = payload["request_id"].as_str()
            .filter(|v| !v.is_empty()).unwrap_or(&ev.text).to_string();
        if request_id.is_empty() { return; }
        let timeout = payload["timeout_s"].as_f64()
            .unwrap_or(APPROVAL_TIMEOUT_S as f64).clamp(5.0, APPROVAL_TIMEOUT_S as f64);
        let expires_at = now() + timeout as i64;
        let (tool, title, detail, reason) = approval_summary(&payload);
        let dangerous = is_dangerous(&payload);
        let mut can_always = !dangerous;
        if payload["can_always"].as_bool() == Some(false) { can_always = false; }
        let scope = format!("Remembers this exact action for {} · {} · {} · 30 days. Revoke in Security → Remembered approvals.",
            self.agent, tool, if self.cwd.is_empty() { "this folder" } else { &self.cwd });
        let matched = if !dangerous && payload["no_remembered"].as_bool() != Some(true) {
            match_rule(&self.cfg, &self.agent, &tool, &payload, &self.cwd)
        } else { None };
        let rule_id = matched.as_ref().map(|r| s(&r["id"])).unwrap_or_default();
        let l = live(&self.sid);
        l.approvals.lock().unwrap().insert(request_id.clone(), Approval {
            payload, turn_id: self.turn_id.clone(), agent: self.agent.clone(),
            cwd: self.cwd.clone(), tool: tool.clone(), rule_id,
            expires_at, future: None,
        });
        let frame = self.emit("approval_request", json!({
            "approval_id": request_id, "tool": tool, "title": title,
            "detail": detail, "reason": reason, "can_always": can_always,
            "scope": scope, "expires_at": expires_at}));
        add_event(&self.cfg, &self.sid, "approval_request", &tool, "pending", &request_id,
            &json!({"tool": tool, "title": title, "detail": detail, "reason": reason,
                    "approval_id": request_id, "can_always": can_always, "scope": scope,
                    "expires_at": expires_at}).to_string(),
            &self.turn_id, frame["seq"].as_i64());
        if matched.is_some() {
            let cfg = self.cfg.clone();
            let sid = self.sid.clone();
            tokio::spawn(async move { resolve_approval(&cfg, &sid, &request_id, "remembered").await; });
            return;
        }
        {
            let cfg = self.cfg.clone();
            let sid = self.sid.clone();
            let rid = request_id.clone();
            tokio::spawn(async move {
                tokio::time::sleep(std::time::Duration::from_secs_f64(timeout)).await;
                resolve_approval(&cfg, &sid, &rid, "timeout").await;
            });
        }
        push_notify_async(&self.cfg,
            format!("{} needs approval", agent_label(&self.agent)),
            if title.is_empty() { detail } else { title },
            format!("atlas-approval-{}-{request_id}", self.sid),
            "high", (timeout as i64).max(30));
    }
    pub(crate) fn handle(&mut self, ev: Ev) {
        if !ev.ref_id.is_empty() && ev.ref_id != self.ref_seen {
            self.ref_seen = ev.ref_id.clone();
            update_session(&self.cfg, &self.sid, &[("agent_ref", json!(self.ref_seen))]);
        }
        match ev.kind.as_str() {
            "thinking" => {
                let mut piece = ev.text.clone();
                if !self.thinking_buf.is_empty() && piece.starts_with(&self.thinking_buf) {
                    piece = piece[self.thinking_buf.len()..].to_string();
                }
                if !piece.is_empty() {
                    self.thinking_buf.push_str(&piece);
                    // Keep the tail like Python's [-8000:].
                    if self.thinking_buf.len() > 8000 {
                        let mut start = self.thinking_buf.len() - 8000;
                        while start < self.thinking_buf.len()
                            && !self.thinking_buf.is_char_boundary(start) {
                            start += 1;
                        }
                        self.thinking_buf.drain(..start);
                    }
                    self.emit("thinking_delta", json!({"delta": clip(&piece, MAX_TEXT_CHUNK)}));
                }
            }
            "text_delta" => {
                self.streamed = true;
                let mut piece = clip(&ev.text, MAX_TEXT_CHUNK);
                if self.text_len < MAX_TURN_TEXT {
                    piece = clip(&piece, MAX_TURN_TEXT - self.text_len);
                    self.text_len += piece.len();
                    self.text_parts.push(piece.clone());
                    self.emit("text_delta", json!({"delta": piece}));
                }
            }
            "text" => {
                if self.streamed { return; }
                self.streamed = true;
                let piece = clip(&ev.text, MAX_TURN_TEXT);
                self.text_len += piece.len();
                self.text_parts.push(piece.clone());
                self.emit("text_delta", json!({"delta": clip(&piece, MAX_TEXT_CHUNK)}));
            }
            "tool_use" => {
                let frame = self.emit("tool_use", json!({"name": ev.name, "id": ev.text,
                    "arg": clip(&ev.meta, MAX_TEXT_CHUNK), "status": "running"}));
                add_event(&self.cfg, &self.sid, "tool_use", &ev.name, "",
                    &ev.text, &clip(&ev.meta, MAX_TEXT_CHUNK), &self.turn_id, frame["seq"].as_i64());
            }
            "tool_result" => {
                let frame = self.emit("tool_result", json!({"id": ev.text, "name": ev.name,
                    "status": ev.status, "output": clip(&ev.meta, MAX_TEXT_CHUNK)}));
                add_event(&self.cfg, &self.sid, "tool_result", &ev.name, &ev.status,
                    &ev.text, &clip(&ev.meta, MAX_TEXT_CHUNK), &self.turn_id, frame["seq"].as_i64());
            }
            "approval_request" => self.register_approval(&ev),
            "server_request" => {
                let payload: Value = serde_json::from_str(&ev.meta).unwrap_or(json!({}));
                let method = payload["method"].as_str().unwrap_or(&ev.name).to_string();
                let record = match method.as_str() {
                    "item/tool/requestUserInput" =>
                        json!({"id": payload["rpc_id"], "result": {"answers": {}}}),
                    "mcpServer/elicitation/request" =>
                        json!({"id": payload["rpc_id"],
                               "result": {"action": "decline", "content": null}}),
                    _ => json!({"id": payload["rpc_id"],
                        "error": {"code": -32601,
                                  "message": format!("{method} is not supported by the Atlas dashboard")}}),
                };
                let sid = self.sid.clone();
                tokio::spawn(async move { write_stdin(&sid, &record.to_string()).await; });
                add_event(&self.cfg, &self.sid, "raw", "", "",
                    &format!("codex server request {method} declined"), "", &self.turn_id, None);
            }
            "notice" => {
                let frame = self.emit("notice", json!({"message": ev.text}));
                add_event(&self.cfg, &self.sid, "notice", "", "", &ev.text, "",
                    &self.turn_id, frame["seq"].as_i64());
            }
            "error" => {
                if !ev.text.is_empty() { self.last_error = clip(&ev.text, 2000); }
                let frame = self.emit("error", json!({"message": ev.text}));
                add_event(&self.cfg, &self.sid, "error", "", "", &ev.text, "",
                    &self.turn_id, frame["seq"].as_i64());
            }
            "status" => { self.emit("agent_status", json!({"status": ev.status, "meta": ev.meta})); }
            "usage" => {
                let payload: Value = serde_json::from_str(&ev.meta).unwrap_or(json!({}));
                let f = |d: &Value, keys: &[&str]| -> i64 {
                    for k in keys { if let Some(v) = d[*k].as_i64() { return v; } }
                    0
                };
                let cur = (f(&payload["total"], &["inputTokens", "input_tokens"]),
                           f(&payload["total"], &["outputTokens", "output_tokens"]),
                           f(&payload["total"], &["cachedInputTokens", "cached_input_tokens"]));
                if self.usage_baseline.is_none() {
                    self.usage_baseline = Some((
                        cur.0 - f(&payload["last"], &["inputTokens", "input_tokens"]),
                        cur.1 - f(&payload["last"], &["outputTokens", "output_tokens"]),
                        cur.2 - f(&payload["last"], &["cachedInputTokens", "cached_input_tokens"])));
                }
                self.usage_latest = Some(cur);
            }
            "done" => {
                let mut meta = ev.meta.clone();
                if meta.is_empty() {
                    if let (Some(base), Some(latest)) = (self.usage_baseline, self.usage_latest) {
                        let delta = ((latest.0 - base.0).max(0), (latest.1 - base.1).max(0),
                                     (latest.2 - base.2).max(0));
                        if delta.0 > 0 || delta.1 > 0 {
                            meta = json!({"usage": {"input_tokens": delta.0,
                                "output_tokens": delta.1, "cache_read_tokens": delta.2,
                                "cache_creation_tokens": 0}}).to_string();
                        }
                    }
                }
                self.usage_baseline = None;
                self.usage_latest = None;
                add_event(&self.cfg, &self.sid, "done", "", &ev.status, "", &meta,
                    &self.turn_id, Some(self.last_seq));
            }
            _ => {
                if !ev.text.trim().is_empty() { self.last_raw = clip(ev.text.trim(), 2000); }
                add_event(&self.cfg, &self.sid, "raw", "", "", &clip(&ev.text, 2000), "",
                    &self.turn_id, None);
            }
        }
    }
}
/// Operator-lane hook: register an approval card and await the decision,
/// through the same registry the harness approvals use.
pub(crate) async fn atlas_approve(c: &Cfg, sid: &str, turn_id: &str, mut payload: Value) -> String {
    let request_id = format!("atlas-{}", &uuid_hex()[..16]);
    payload["request_id"] = json!(request_id);
    payload["provider"] = json!("atlas");
    let (tx, rx) = tokio::sync::oneshot::channel::<String>();
    let row = session_row(c, sid).unwrap_or(json!({}));
    let mut ctx = TurnCtx { cfg: c.clone(), sid: sid.into(), turn_id: turn_id.into(),
        agent: "atlas".into(), cwd: s(&row["cwd"]), text_parts: vec![], text_len: 0,
        streamed: false, thinking_buf: String::new(), last_error: String::new(),
        last_raw: String::new(), last_seq: 0, ref_seen: String::new(),
        usage_baseline: None, usage_latest: None };
    ctx.register_approval(&Ev { kind: "approval_request".into(), text: request_id.clone(),
        meta: payload.to_string(), ..Default::default() });
    if let Some(entry) = live(sid).approvals.lock().unwrap().get_mut(&request_id) {
        entry.future = Some(tx);
    } else {
        return "deny".into();
    }
    rx.await.unwrap_or_else(|_| "deny".into())
}

struct Spawned {
    child: tokio::process::Child,
    lines: tokio::sync::mpsc::Receiver<String>,
}
fn spawn_agent(c: &Cfg, sid: &str, agent: &str, argv: &[String], turn: &Turn,
               merge_stderr: bool) -> std::io::Result<Spawned> {
    let cwd = if turn.cwd.is_empty() || !FsPath::new(&turn.cwd).is_dir() {
        home_dir()
    } else { turn.cwd.clone() };
    let mut cmd = tokio::process::Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .current_dir(&cwd)
        .env_clear()
        .envs(child_env(c, agent, &normalize_mode(&turn.mode, "approve_for_me"),
                        &turn.effort, &turn.model, &cwd))
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .process_group(0)
        .kill_on_drop(false);
    let mut child = cmd.spawn()?;
    let pid = child.id().unwrap_or(0);
    let l = live(sid);
    *l.pid.lock().unwrap() = Some(pid);
    if l.cancel.load(Ordering::SeqCst) { kill_group(pid, "TERM"); }
    let (tx, rx) = tokio::sync::mpsc::channel::<String>(1024);
    if let Some(stdout) = child.stdout.take() {
        let tx = tx.clone();
        tokio::spawn(async move {
            let mut reader = tokio::io::BufReader::new(stdout);
            loop {
                let mut buf: Vec<u8> = vec![];
                match reader.read_until(b'\n', &mut buf).await {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        if tx.send(String::from_utf8_lossy(&buf).to_string()).await.is_err() { break; }
                    }
                }
            }
        });
    }
    if let Some(stderr) = child.stderr.take() {
        if merge_stderr {
            tokio::spawn(async move {
                let mut reader = tokio::io::BufReader::new(stderr);
                loop {
                    let mut buf: Vec<u8> = vec![];
                    match reader.read_until(b'\n', &mut buf).await {
                        Ok(0) | Err(_) => break,
                        Ok(_) => {
                            if tx.send(String::from_utf8_lossy(&buf).to_string()).await.is_err() { break; }
                        }
                    }
                }
            });
        } else {
            // ACP: stdout is JSON-RPC; drain stderr so the pipe never fills.
            tokio::spawn(async move {
                let mut reader = tokio::io::BufReader::new(stderr);
                let mut sink: Vec<u8> = vec![];
                let _ = reader.read_to_end(&mut sink).await;
            });
        }
    }
    Ok(Spawned { child, lines: rx })
}
async fn set_stdin(sid: &str, stdin: Option<tokio::process::ChildStdin>) {
    *live(sid).stdin.lock().await = stdin;
}
async fn close_stdin(sid: &str) {
    let live_ref = live(sid);
    let mut guard = live_ref.stdin.lock().await;
    if let Some(mut stdin) = guard.take() {
        let _ = stdin.shutdown().await;
    }
}
pub(crate) fn claude_user_record(prompt: &str, attachments: &[Value]) -> String {
    let mut content: Vec<Value> = vec![];
    if !prompt.is_empty() { content.push(json!({"type": "text", "text": prompt})); }
    for att in attachments {
        let images = att["images"].as_array().cloned().unwrap_or_default();
        for img in &images {
            match std::fs::read(s(&img["path"])) {
                Ok(data) => content.push(json!({"type": "image",
                    "source": {"type": "base64", "media_type": img["mime"],
                               "data": B64STD.encode(&data)}})),
                Err(_) => content.push(json!({"type": "text",
                    "text": format!("[Attached {} {:?} saved at {}]",
                        s(&att["kind"]), s(&att["name"]), s(&att["path"]))})),
            }
        }
        if att["kind"].as_str() == Some("video") && images.is_empty() {
            content.push(json!({"type": "text",
                "text": format!("[Attached video {:?} saved at {}; no frames extracted.]",
                    s(&att["name"]), s(&att["path"]))}));
        }
    }
    if content.is_empty() { content.push(json!({"type": "text", "text": prompt})); }
    json!({"type": "user", "message": {"role": "user", "content": content}}).to_string()
}

// ---------------------------------------------------------------------------
// Warm harness processes (lane C): Claude/Codex/Hermes kept alive
// between turns, fingerprint+ref matched, idle reaped. Python parity:
// ATLAS_HARNESS_IDLE_SECONDS default 2700.
// ---------------------------------------------------------------------------
struct Warm {
    agent: String,
    transport: String,
    fingerprint: String,
    ref_id: String,
    spawned: Spawned,
    stdin: Option<tokio::process::ChildStdin>,
    acp: Option<AcpCtx>,
    codex_thread: String,
    codex_seq: i64,
    last_used: i64,
}
fn warm_registry() -> &'static Mutex<HashMap<String, Warm>> {
    static REG: OnceLock<Mutex<HashMap<String, Warm>>> = OnceLock::new();
    REG.get_or_init(|| Mutex::new(HashMap::new()))
}
fn warm_fingerprint(agent: &str, transport: &str, turn: &Turn, mode: &str) -> String {
    format!("{agent}|{transport}|{mode}|{}|{}|{}|fork={}|classifier={}",
        turn.effort, turn.model, turn.cwd, turn.fork,
        claude_classifier_available())
}
fn warm_idle_seconds() -> i64 {
    envi("ATLAS_HARNESS_IDLE_SECONDS", 2700).max(0)
}
fn warm_expired(last_used: i64, now_ts: i64, idle_s: i64) -> bool {
    idle_s >= 0 && now_ts - last_used > idle_s
}
fn kill_warm(mut warm: Warm) {
    if let Some(pid) = warm.spawned.child.id() {
        kill_group(pid, "TERM");
    }
    drop(warm.stdin.take());
    tokio::spawn(async move {
        if tokio::time::timeout(std::time::Duration::from_secs(2),
            warm.spawned.child.wait()).await.is_err() {
            if let Some(pid) = warm.spawned.child.id() {
                kill_group(pid, "KILL");
            }
            let _ = warm.spawned.child.wait().await;
        }
    });
}
fn evict_warm(sid: &str) {
    if let Some(warm) = warm_registry().lock().unwrap().remove(sid) {
        kill_warm(warm);
    }
}
fn start_warm_reaper() {
    static STARTED: OnceLock<()> = OnceLock::new();
    if STARTED.set(()).is_err() { return; }
    tokio::spawn(async move {
        loop {
            tokio::time::sleep(std::time::Duration::from_secs(60)).await;
            let idle = warm_idle_seconds();
            let now_ts = now();
            let expired: Vec<String> = warm_registry().lock().unwrap().iter()
                .filter(|(sid, w)| warm_expired(w.last_used, now_ts, idle)
                    && !is_busy(sid))
                .map(|(sid, _)| sid.clone()).collect();
            for sid in expired {
                evict_warm(&sid);
                if let Some(l) = live_existing(&sid) {
                    *l.pid.lock().unwrap() = None;
                }
            }
        }
    });
}
/// Take a matching warm process for this turn, evicting a mismatched or
/// dead one. Never crosses session/agent/transport/fingerprint/ref.
fn take_warm(sid: &str, agent: &str, transport: &str, turn: &Turn,
             mode: &str) -> Option<Warm> {
    let warm = warm_registry().lock().unwrap().remove(sid)?;
    let fingerprint = warm_fingerprint(agent, transport, turn, mode);
    let ref_ok = warm.ref_id == turn.ref_id
        || (!turn.session_id.is_empty() && warm.ref_id == turn.session_id)
        || (turn.ref_id.is_empty() && agent == "claude");
    let mut warm = warm;
    let alive = warm.spawned.child.try_wait()
        .map(|s| s.is_none()).unwrap_or(false);
    if warm.agent != agent || warm.transport != transport
        || warm.fingerprint != fingerprint || !ref_ok || !alive
        || warm_expired(warm.last_used, now(), warm_idle_seconds()) {
        kill_warm(warm);
        return None;
    }
    // Drain stale idle output so it cannot contaminate this turn.
    while warm.spawned.lines.try_recv().is_ok() {}
    Some(warm)
}
async fn park_warm(sid: &str, warm: Warm) {
    start_warm_reaper();
    let stdin = {
        let l = live(sid);
        let mut guard = l.stdin.lock().await;
        guard.take()
    };
    let mut warm = warm;
    warm.stdin = stdin;
    warm.last_used = now();
    if let Some(old) = warm_registry().lock().unwrap()
        .insert(sid.to_string(), warm) {
        kill_warm(old);
    }
}
struct Outcome {
    status: String,
    error_text: String,
    rc: Option<i64>,
    saw_done: bool,
}
async fn recv_line(lines: &mut tokio::sync::mpsc::Receiver<String>, budget_s: f64)
    -> Result<Option<String>, ()> {
    match tokio::time::timeout(std::time::Duration::from_secs_f64(budget_s.max(0.0)), lines.recv()).await {
        Ok(v) => Ok(v),
        Err(_) => Err(()),
    }
}
async fn codex_begin(sid: &str, spawned: &mut Spawned, turn: &Turn, mode: &str,
                     ctx: &mut TurnCtx, file_changes: &mut HashMap<String, String>)
    -> Result<(String, i64), String> {
    let mut seq = 0i64;
    let mut rpc = |method: &str, params: Value| {
        seq += 1;
        (seq, json!({"id": seq, "method": method, "params": params}).to_string())
    };
    let (rid, record) = rpc("initialize", json!({"clientInfo": {
        "name": "atlas-dashboard", "title": "Atlas Dashboard", "version": "1"}}));
    write_stdin(sid, &record).await;
    let init = codex_rpc_wait(spawned, rid, ctx, file_changes).await?;
    let _ = init;
    write_stdin(sid, &json!({"method": "initialized"}).to_string()).await;
    let params = codex_thread_params(turn, mode);
    let mut result: Option<Value> = None;
    if !turn.ref_id.is_empty() {
        let mut p = params.clone();
        p["threadId"] = json!(turn.ref_id);
        let (rid, record) = rpc("thread/resume", p);
        write_stdin(sid, &record).await;
        match codex_rpc_wait(spawned, rid, ctx, file_changes).await {
            Ok(v) => result = Some(v),
            Err(e) => {
                ctx.handle(Ev::text("error", format!(
                    "Previous Codex thread could not be resumed ({e}); started a new thread.")));
            }
        }
    }
    let result = match result {
        Some(v) => v,
        None => {
            let (rid, record) = rpc("thread/start", params);
            write_stdin(sid, &record).await;
            codex_rpc_wait(spawned, rid, ctx, file_changes).await?
        }
    };
    let tid = s(&result["thread"]["id"]);
    if tid.is_empty() { return Err("codex app-server returned no thread id".into()); }
    update_session(&ctx.cfg, sid, &[("agent_ref", json!(tid))]);
    ctx.ref_seen = tid.clone();
    let (_rid, record) = rpc("turn/start", codex_turn_params(turn, mode, &tid));
    write_stdin(sid, &record).await;
    Ok((tid, seq))
}
async fn codex_begin_warm(sid: &str, turn: &Turn, mode: &str,
                          thread: &str, seq: &mut i64) {
    *seq += 1;
    let record = json!({"id": *seq, "method": "turn/start",
        "params": codex_turn_params(turn, mode, thread)}).to_string();
    write_stdin(sid, &record).await;
}
async fn codex_rpc_wait(spawned: &mut Spawned, rid: i64, ctx: &mut TurnCtx,
                        file_changes: &mut HashMap<String, String>) -> Result<Value, String> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
    loop {
        let remaining = deadline.saturating_duration_since(std::time::Instant::now()).as_secs_f64();
        if remaining <= 0.0 { return Err("codex app-server timed out".into()); }
        let line = recv_line(&mut spawned.lines, remaining).await
            .map_err(|_| "codex app-server timed out".to_string())?
            .ok_or_else(|| "codex app-server exited during handshake".to_string())?;
        if let Some(obj) = parse_json_line(&line) {
            if obj["id"].as_i64() == Some(rid) && (obj.get("result").is_some() || obj.get("error").is_some()) {
                if obj["error"].is_object() {
                    return Err(obj["error"]["message"].as_str().unwrap_or("codex request failed").into());
                }
                return Ok(if obj["result"].is_object() { obj["result"].clone() } else { json!({}) });
            }
        }
        for ev in parse_codex(&line, file_changes) { ctx.handle(ev); }
    }
}
async fn hermes_begin(sid: &str, spawned: &mut Spawned, acp: &mut AcpCtx,
                      ctx: &mut TurnCtx) -> Result<(), String> {
    for record in acp.start() { write_stdin(sid, &record).await; }
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(90);
    while acp.stage != "prompt" {
        let remaining = deadline.saturating_duration_since(std::time::Instant::now()).as_secs_f64();
        if remaining <= 0.0 { return Err("Hermes ACP handshake timed out".into()); }
        let line = recv_line(&mut spawned.lines, remaining).await
            .map_err(|_| "Hermes ACP handshake timed out".to_string())?
            .ok_or_else(|| "Hermes ACP exited during handshake".to_string())?;
        for ev in acp.parse(&line) {
            if ev.kind == "done" {
                return Err(if ev.text.is_empty() { "Hermes ACP failed".into() } else { ev.text });
            }
            ctx.handle(ev);
        }
        for record in acp.drain() { write_stdin(sid, &record).await; }
        if acp.stage == "failed" { return Err("Hermes ACP handshake failed".into()); }
    }
    Ok(())
}
async fn reap_spawned(sid: &str, spawned: &mut Spawned) {
    close_stdin(sid).await;
    if let Some(pid) = spawned.child.id() { kill_group(pid, "TERM"); }
    if tokio::time::timeout(std::time::Duration::from_secs(2),
                            spawned.child.wait()).await.is_err() {
        if let Some(pid) = spawned.child.id() { kill_group(pid, "KILL"); }
        let _ = spawned.child.wait().await;
    }
    *live(sid).pid.lock().unwrap() = None;
}
async fn run_harness_turn(c: &Cfg, sid: &str, agent: &str, turn: &Turn,
                          ctx: &mut TurnCtx) -> Result<Outcome, String> {
    let mode = normalize_mode(&turn.mode, "approve_for_me");
    let mut transport = match agent {
        "codex" => "app-server",
        "hermes" => "acp",
        _ => "",
    };
    let argv = turn_argv(agent, turn, transport)
        .or_else(|| {
            // Hermes without the ACP extra: one-shot fallback transport.
            if agent == "hermes" {
                transport = "hermes-oneshot";
                turn_argv(agent, turn, transport)
            } else { None }
        })
        .ok_or_else(|| format!("{} binary not found — install it in Agent setup (or run `atlas setup {agent}`), then retry",
                               display_name(agent)))?;
    let warmable = matches!((agent, transport),
        ("claude", _) | ("codex", "app-server") | ("hermes", "acp"));
    let warm = if warmable {
        take_warm(sid, agent, transport, turn, &mode)
    } else {
        evict_warm(sid);
        None
    };
    let reused = warm.is_some();
    let mut codex_thread = String::new();
    let mut codex_seq: i64 = 0;
    let (mut spawned, warm_acp, warm_stdin) = match warm {
        Some(w) => {
            codex_thread = w.codex_thread.clone();
            codex_seq = w.codex_seq;
            (w.spawned, w.acp, w.stdin)
        }
        None => (spawn_agent(c, sid, agent, &argv, turn, transport != "acp")
            .map_err(|e| format!("{} failed to start: {e}", display_name(agent)))?,
            None, None),
    };
    if reused {
        if let Some(pid) = spawned.child.id() {
            *live(sid).pid.lock().unwrap() = Some(pid);
        }
        set_stdin(sid, warm_stdin).await;
    } else {
        set_stdin(sid, spawned.child.stdin.take()).await;
    }
    let mut file_changes: HashMap<String, String> = HashMap::new();
    let mut acp: Option<AcpCtx> = warm_acp;
    let mut handshake_error: Option<String> = None;
    if reused && agent == "codex" {
        codex_begin_warm(sid, turn, &mode, &codex_thread, &mut codex_seq).await;
    } else if reused && agent == "hermes" {
        if let Some(a) = acp.as_mut() {
            a.prompt = turn.prompt.clone();
            a.attachments = turn.attachments.clone();
            a.replay = false;
            a.queue_prompt();
            for record in a.drain() { write_stdin(sid, &record).await; }
        }
    } else if agent == "codex" && transport == "app-server" {
        match codex_begin(sid, &mut spawned, turn, &mode, ctx, &mut file_changes).await {
            Ok((tid, seq)) => {
                codex_thread = tid;
                codex_seq = seq;
            }
            Err(e) => handshake_error = Some(e),
        }
    } else if agent == "hermes" && transport == "acp" {
        let mut a = AcpCtx::new(turn, &mode);
        match hermes_begin(sid, &mut spawned, &mut a, ctx).await {
            Ok(()) => acp = Some(a),
            Err(e) => handshake_error = Some(e),
        }
    }
    if let Some(e) = handshake_error {
        // Failed BEFORE the prompt was sent: safe one-shot fallback.
        let note = if agent == "codex" {
            format!("Codex app-server unavailable ({e}); fell back to codex exec for this turn — no mid-turn approval prompts.")
        } else {
            format!("Hermes ACP unavailable ({e}); fell back to one-shot for this turn — no mid-turn approval prompts.")
        };
        ctx.handle(Ev::text("error", note));
        close_stdin(sid).await;
        if let Some(pid) = spawned.child.id() { kill_group(pid, "TERM"); }
        let _ = tokio::time::timeout(std::time::Duration::from_secs(2), spawned.child.wait()).await;
        transport = if agent == "codex" { "exec" } else { "hermes-oneshot" };
        acp = None;
        let argv = turn_argv(agent, turn, transport)
            .ok_or_else(|| format!("{} binary not found — install it in Agent setup (or run `atlas setup {agent}`), then retry",
                                   display_name(agent)))?;
        spawned = spawn_agent(c, sid, agent, &argv, turn, true)
            .map_err(|e| format!("{} failed to start: {e}", display_name(agent)))?;
        set_stdin(sid, spawned.child.stdin.take()).await;
        close_stdin(sid).await;
    } else if agent == "claude" {
        write_stdin(sid, &claude_user_record(&turn.prompt, &turn.attachments)).await;
    } else if agent == "opencode" {
        write_stdin(sid, &turn.prompt).await;
        close_stdin(sid).await;
    } else if agent != "codex" && agent != "hermes" {
        close_stdin(sid).await;
    } else if transport == "hermes-oneshot" {
        close_stdin(sid).await;
    }
    let started = std::time::Instant::now();
    let deadline = started + std::time::Duration::from_secs(1800);
    let mut status = "done".to_string();
    let mut error_text = String::new();
    let mut saw_done = false;
    let mut got_any = false;
    while !saw_done {
        let remaining = deadline.saturating_duration_since(std::time::Instant::now()).as_secs_f64();
        if remaining <= 0.0 {
            let e = format!("{} turn exceeded 1800s deadline", display_name(agent));
            reap_spawned(sid, &mut spawned).await;
            return Err(e);
        }
        let mut budget: f64 = (if got_any { 600.0_f64 } else { 180.0_f64 }).min(remaining);
        if let Some(l) = live_existing(sid) {
            let approvals = l.approvals.lock().unwrap();
            if !approvals.is_empty() {
                let latest = approvals.values().map(|a| a.expires_at).max().unwrap_or(0);
                budget = budget.max(((latest - now()) as f64 + 60.0).min(remaining));
            }
        }
        let line = match recv_line(&mut spawned.lines, budget).await {
            Ok(v) => v,
            Err(()) => {
                let e = if std::time::Instant::now() >= deadline {
                    format!("{} turn exceeded 1800s deadline", display_name(agent))
                } else if got_any {
                    format!("{} turn did not complete", display_name(agent))
                } else {
                    format!("{} produced no output for 180s", display_name(agent))
                };
                reap_spawned(sid, &mut spawned).await;
                return Err(e);
            }
        };
        let Some(line) = line else { break };
        got_any = true;
        let events = if let Some(a) = acp.as_mut() {
            let evs = a.parse(&line);
            for record in a.drain() { write_stdin(sid, &record).await; }
            evs
        } else {
            match agent {
                "claude" => parse_claude(&line),
                "codex" => parse_codex(&line, &mut file_changes),
                "hermes" => parse_hermes_oneshot(&line),
                "opencode" => parse_opencode(&line),
                "pi" => parse_pi(&line),
                _ => vec![],
            }
        };
        for ev in events {
            let is_done = ev.kind == "done";
            if is_done {
                saw_done = true;
                if !ev.status.is_empty() { status = ev.status.clone(); }
                if !ev.text.is_empty() { error_text = ev.text.clone(); }
            }
            ctx.handle(ev);
        }
    }
    // Warm park: clean terminal done on a persistent transport keeps
    // the process for the next turn (stdin stays open, pid stays
    // registered so cancel/delete still reach it).
    let cancelled = live_existing(sid)
        .map(|l| l.cancel.load(Ordering::SeqCst)).unwrap_or(false);
    let parkable = warmable && saw_done && status == "done" && !cancelled
        && matches!((agent, transport), ("claude", _) | ("codex", "app-server") | ("hermes", "acp"))
        && spawned.child.try_wait().map(|s| s.is_none()).unwrap_or(false);
    if parkable {
        let ref_id = if !ctx.ref_seen.is_empty() {
            ctx.ref_seen.clone()
        } else if !turn.ref_id.is_empty() {
            turn.ref_id.clone()
        } else {
            turn.session_id.clone()
        };
        park_warm(sid, Warm {
            agent: agent.to_string(),
            transport: transport.to_string(),
            fingerprint: warm_fingerprint(agent, transport, turn, &mode),
            ref_id,
            spawned,
            stdin: None,
            acp,
            codex_thread,
            codex_seq,
            last_used: now(),
        }).await;
        return Ok(Outcome { status, error_text, rc: None, saw_done });
    }
    close_stdin(sid).await;
    let mut rc: Option<i64> = None;
    match tokio::time::timeout(std::time::Duration::from_secs(5), spawned.child.wait()).await {
        Ok(Ok(st)) => {
            use std::os::unix::process::ExitStatusExt as _;
            rc = st.code().map(|v| v as i64)
                .or_else(|| st.signal().map(|sig| -(sig as i64)));
        }
        _ => {
            if !saw_done {
                status = "failed".into();
                if error_text.is_empty() {
                    error_text = format!("{} exited without a terminal event", display_name(agent));
                }
            }
            if let Some(pid) = spawned.child.id() { kill_group(pid, "TERM"); }
            match tokio::time::timeout(std::time::Duration::from_secs(2), spawned.child.wait()).await {
                Ok(Ok(st)) => {
                    use std::os::unix::process::ExitStatusExt as _;
                    rc = st.code().map(|v| v as i64)
                        .or_else(|| st.signal().map(|sig| -(sig as i64)));
                }
                _ => {
                    if let Some(pid) = spawned.child.id() { kill_group(pid, "KILL"); }
                    if let Ok(st) = spawned.child.wait().await {
                        use std::os::unix::process::ExitStatusExt as _;
                        rc = st.code().map(|v| v as i64)
                            .or_else(|| st.signal().map(|sig| -(sig as i64)));
                    }
                }
            }
        }
    }
    *live(sid).pid.lock().unwrap() = None;
    Ok(Outcome { status, error_text, rc, saw_done })
}
async fn run_turn(c: &Cfg, sid: &str, queued: Queued) -> Value {
    let l = live(sid);
    l.cancel.store(false, Ordering::SeqCst);
    let Some(row) = session_row(c, sid) else {
        return json!({"ok": false, "error": "unknown session"});
    };
    let agent = s(&row["agent"]);
    if queued.prompt.len() > MAX_PROMPT_BYTES
        || queued.harness_prompt.as_ref().map(|p| p.len() > MAX_PROMPT_BYTES).unwrap_or(false) {
        return json!({"ok": false, "error": "message too long"});
    }
    let turn_id = format!("{sid}-{}", now_ms());
    update_session(c, sid, &[("status", json!("active")), ("turn_id", json!(turn_id))]);
    seed_seq(c, sid);
    publish_frame(sid, json!({"t": "status", "sid": sid, "status": "active", "turn": turn_id}));
    notify_sessions_changed(sid);
    let display = if let Some(d) = &queued.display {
        d.clone()
    } else if queued.attachments.is_empty() {
        queued.prompt.clone()
    } else {
        let markers: Vec<String> = queued.attachments.iter().map(attachment_marker).collect();
        if queued.prompt.is_empty() { markers.join("\n") }
        else { format!("{}\n\n{}", queued.prompt, markers.join("\n")) }
    };
    if !queued.message_id.is_empty() {
        let x = conn(c);
        let _ = x.execute("UPDATE chat_message SET content=?,turn_id=?,ts=? WHERE session_id=? AND id=?",
            params![clip(&display, 1_000_000), turn_id, now(), sid, queued.message_id]);
    } else {
        add_message(c, sid, "user", &display, &turn_id);
    }
    let note = harness_note(&queued.attachments);
    let harness_prompt = match &queued.harness_prompt {
        Some(p) => if note.is_empty() { p.clone() } else { format!("{p}\n{note}") },
        None => if note.is_empty() { queued.prompt.clone() }
                else if queued.prompt.is_empty() { note.clone() }
                else { format!("{}\n{note}", queued.prompt) },
    };
    let owner = s(&row["owner"]);
    let (cwd, folder_note) = resolve_cwd_notice(c, &owner, &s(&row["cwd"]));
    if cwd != s(&row["cwd"]) {
        update_session(c, sid, &[("cwd", json!(cwd))]);
    }
    record_recent(c, &owner, &cwd);
    let mut ctx = TurnCtx { cfg: c.clone(), sid: sid.into(), turn_id: turn_id.clone(),
        agent: agent.clone(), cwd: cwd.clone(), text_parts: vec![], text_len: 0,
        streamed: false, thinking_buf: String::new(), last_error: String::new(),
        last_raw: String::new(), last_seq: 0,
        ref_seen: s(&row["agent_ref"]), usage_baseline: None, usage_latest: None };
    if !folder_note.is_empty() {
        ctx.handle(Ev::text("notice", folder_note));
    }
    let mut turn = Turn {
        prompt: harness_prompt,
        model: s(&row["model"]),
        ref_id: s(&row["agent_ref"]),
        session_id: sid.into(),
        cwd: cwd.clone(),
        fork: false,
        mode: session_permission_mode(c, &row),
        effort: normalize_effort(&s(&row["effort"])),
        attachments: queued.attachments.clone(),
        session_file: if agent == "pi" {
            let agent_ref = s(&row["agent_ref"]);
            pi_session_file(if agent_ref.is_empty() { sid } else { &agent_ref })
        } else { String::new() },
    };
    if agent == "opencode" && !turn.ref_id.is_empty() {
        opencode_relocate_session(&turn.ref_id, &cwd);
    }
    if agent == "claude" && turn.ref_id.is_empty() {
        let new_ref = uuid_dashed();
        turn.session_id = new_ref.clone();
        update_session(c, sid, &[("agent_ref", json!(new_ref))]);
        ctx.ref_seen = new_ref;
    }
    let outcome = if agent == "atlas" {
        let op_turn = crate::operator::OperatorTurn {
            session_id: sid.into(), turn_id: turn_id.clone(),
            prompt: queued.prompt.clone(), cwd: cwd.clone(),
            permission_mode: turn.mode.clone(),
            model_pin: s(&row["model"]), lane: queued.lane.clone(),
            owner: owner.clone(), attachments: queued.attachments.clone(),
        };
        let (status, error_text) =
            crate::operator::run_operator_turn(c, &op_turn, &mut ctx).await;
        Ok(Outcome { status, error_text, rc: None, saw_done: true })
    } else if !HARNESS.contains(&agent.as_str()) {
        Err(format!("unknown agent {agent}"))
    } else {
        run_harness_turn(c, sid, &agent, &turn, &mut ctx).await
    };
    let (mut status, mut error_text, rc) = match outcome {
        Ok(o) => (o.status, o.error_text, o.rc),
        Err(e) => {
            add_event(c, sid, "error", "", "", &e, "", &turn_id, None);
            publish_frame(sid, json!({"t": "error", "sid": sid, "turn": turn_id, "message": e}));
            ("failed".to_string(), e, None)
        }
    };
    // Deny anything still pending so cards never outlive the turn.
    for request_id in pending_approvals(sid) {
        resolve_approval(c, sid, &request_id, "deny").await;
    }
    if l.cancel.load(Ordering::SeqCst) && status != "failed" {
        status = "failed".into();
        if error_text.is_empty() { error_text = "cancelled".into(); }
    }
    if rc.map(|v| v != 0).unwrap_or(false) && status == "done" { status = "failed".into(); }
    if status == "done" && !error_text.is_empty() { status = "failed".into(); }
    if status == "failed" && error_text.is_empty() {
        error_text = if !ctx.last_error.is_empty() { ctx.last_error.clone() }
            else if !ctx.last_raw.is_empty() { ctx.last_raw.clone() }
            else { format!("provider exited with code {}", rc.unwrap_or(-1)) };
        add_event(c, sid, "error", "", "", &error_text, "", &turn_id, None);
    }
    let assistant = clip(ctx.text_parts.concat().trim(), MAX_TURN_TEXT);
    if !assistant.is_empty() {
        add_message(c, sid, "assistant", &assistant, &turn_id);
    }
    dedupe_messages(c, sid);
    update_session(c, sid, &[("status", json!(status)),
                             ("agent_ref", json!(ctx.ref_seen)),
                             ("turn_id", json!(""))]);
    publish_frame(sid, json!({"t": "status", "sid": sid, "status": status, "turn": turn_id}));
    notify_sessions_changed(sid);
    notify_turn(c, sid, &agent, &status, if assistant.is_empty() { &error_text } else { &assistant });
    json!({"ok": status == "done", "status": status, "session_id": sid,
           "turn_id": turn_id, "ref": ctx.ref_seen, "error": error_text})
}
fn dedupe_messages(c: &Cfg, sid: &str) {
    let msgs = list_messages(c, sid);
    let tail: Vec<&Value> = msgs.iter().rev().take(51).collect();
    let mut prev: Option<(String, String)> = None;
    let x = conn(c);
    for m in tail.into_iter().rev() {
        let key = (s(&m["role"]), s(&m["content"]));
        if prev.as_ref() == Some(&key) {
            let _ = x.execute("DELETE FROM chat_message WHERE id=?", params![s(&m["id"])]);
        } else {
            prev = Some(key);
        }
    }
}
fn notify_turn(c: &Cfg, sid: &str, agent: &str, status: &str, text: &str) {
    if chat_settings(c).get("notifications_enabled").map(|v| v.as_str()) != Some("true") { return; }
    let kind = if status == "done" { "done" } else { "failed" };
    let title = format!("{} {}", agent_label(agent), if status == "done" { "finished" } else { "failed" });
    let snippet: String = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut body = if snippet.chars().count() > 140 {
        format!("{}…", snippet.chars().take(140).collect::<String>())
    } else { snippet };
    if body.is_empty() {
        body = if status == "done" { "Tap to view the result".into() }
               else { "Tap to see what went wrong".into() };
    }
    let n = add_notification(c, kind, &title, &body, agent, sid);
    let mut frame = n.clone();
    frame["t"] = json!("notification");
    publish_global(frame);
    if n["ts"].as_i64().unwrap_or(0) >= now() - 5 {
        push_notify_async(c, title, body, format!("atlas-turn-{sid}"), "high", 3600);
    }
}
fn try_begin(sid: &str) -> bool {
    let l = live(sid);
    if l.deleting.load(Ordering::SeqCst) { return false; }
    l.busy.compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst).is_ok()
}
fn release(sid: &str) {
    if let Some(l) = live_existing(sid) { l.busy.store(false, Ordering::SeqCst); }
}
async fn drain_queue(c: &Cfg, sid: &str) {
    loop {
        let entry = {
            let l = live(sid);
            if l.deleting.load(Ordering::SeqCst) { return; }
            // Atomic claim: a check-then-pop race with try_begin could
            // admit a fresh send and a queued turn at the same time.
            if l.busy.compare_exchange(false, true, Ordering::SeqCst,
                                       Ordering::SeqCst).is_err() { return; }
            let mut q = l.queue.lock().unwrap();
            match q.pop_front() {
                Some(e) => e,
                None => {
                    l.busy.store(false, Ordering::SeqCst);
                    return;
                }
            }
        };
        publish_frame(sid, json!({"t": "queued", "sid": sid, "count": queued_count(sid)}));
        run_turn(c, sid, entry).await;
        release(sid);
    }
}
fn spawn_turn(c: &Cfg, sid: &str, queued: Queued) {
    let cfg = c.clone();
    let sid = sid.to_string();
    tokio::spawn(async move {
        run_turn(&cfg, &sid, queued).await;
        release(&sid);
        drain_queue(&cfg, &sid).await;
    });
}

// ---------------------------------------------------------------------------
// Send path (routers/chat_pkg/sessions.py send_message) — main.rs hook.
// ---------------------------------------------------------------------------
pub(crate) fn dispatch_message(c: &Cfg, sid: &str, body: &Value, owner: &str)
    -> Result<Value, (u16, String)> {
    ensure_schema(c);
    let content = body["content"].as_str().unwrap_or("").to_string();
    let attachment_ids: Vec<String> = body["attachment_ids"].as_array()
        .map(|a| a.iter().map(|v| s(v)).collect()).unwrap_or_default();
    if attachment_ids.len() > 8 { return Err((422, "attachment_ids too long".into())); }
    if content.trim().is_empty() && attachment_ids.is_empty() {
        return Err((400, "empty message".into()));
    }
    if content.len() > MAX_PROMPT_BYTES { return Err((413, "message too long".into())); }
    if sid.len() > 256 { return Err((404, "unknown session".into())); }
    let mut row = session_row(c, sid);
    if let Some(r) = &row {
        if !may_mutate(c, sid, owner) { return Err((404, "unknown session".into())); }
        let _ = r;
    }
    if row.is_none() {
        // Already-adopted discovered session (row id != discovered id).
        let adopted = rows_json(c, &format!(
            "SELECT id FROM chat_session WHERE agent_ref='{}' LIMIT 1", sid.replace('\'', "")));
        if let Some(first) = adopted.first() {
            let aid = s(&first["id"]);
            if may_mutate(c, &aid, owner) { row = session_row(c, &aid); }
        }
    }
    if row.is_none() {
        // Adopt a discovered history row.
        let mut discovered: Option<Value> = None;
        for agent in HARNESS {
            for d in discover(agent, 1000) {
                if d["id"].as_str() == Some(sid) { discovered = Some(d); break; }
            }
            if discovered.is_some() { break; }
        }
        let Some(d) = discovered.filter(|d| d["resumable"].as_bool() == Some(true)) else {
            return Err((404, "unknown session".into()));
        };
        let cap: i64 = chat_settings(c).get("chat_max_active")
            .and_then(|v| v.parse().ok()).unwrap_or(8);
        if busy_ids().len() as i64 >= cap.max(1) {
            return Err((429, "session limit reached".into()));
        }
        let mode = body["permission_mode"].as_str().unwrap_or("");
        let mode = if mode.is_empty() { String::new() }
                   else { valid_mode(mode).map_err(|_| (400, "unsupported permission mode".to_string()))? };
        let cwd_raw = body["cwd"].as_str().filter(|v| !v.trim().is_empty())
            .unwrap_or_else(|| d["cwd"].as_str().unwrap_or(""));
        let (cwd, _) = resolve_cwd_notice(c, owner, cwd_raw);
        let new_id = uuid_hex();
        let x = conn(c);
        let cols = table_cols(&x, "chat_session");
        let inserted = if cols.contains("folder") {
            x.execute("INSERT INTO chat_session(id,agent,title,model,cwd,status,agent_ref,permission_mode,effort,created_at,updated_at,owner,folder,archived) VALUES(?,?,?,'',?,'idle',?,?,?, ?,?,?, '',0)",
                params![new_id, s(&d["agent"]), s(&d["title"]), cwd, sid, mode, "", now(), now(), owner])
        } else {
            x.execute("INSERT INTO chat_session(id,agent,title,model,cwd,status,agent_ref,permission_mode,effort,created_at,updated_at,owner) VALUES(?,?,?,'',?,'idle',?,?,?,?,?,?)",
                params![new_id, s(&d["agent"]), s(&d["title"]), cwd, sid, mode, "", now(), now(), owner])
        };
        match inserted {
            Ok(_) => row = session_row(c, &new_id),
            Err(_) => {
                // Concurrent adopt won the agent_ref claim; use its row.
                let adopted = rows_json(c, &format!(
                    "SELECT id FROM chat_session WHERE agent_ref='{}' LIMIT 1", sid.replace('\'', "")));
                if let Some(first) = adopted.first() {
                    let aid = s(&first["id"]);
                    if may_mutate(c, &aid, owner) { row = session_row(c, &aid); }
                }
                if row.is_none() { return Err((404, "unknown session".into())); }
            }
        }
    }
    let row = row.unwrap();
    let target_id = s(&row["id"]);
    let agent = s(&row["agent"]);
    // Model lane updates picked while draft/history.
    let body_model = body["model"].as_str().unwrap_or("").trim().to_string();
    if !body_model.is_empty() {
        if safe_arg(&body_model)
            && (is_native_for(&agent, &body_model)
                || (agent == "atlas" && valid_atlas_model(&body_model)))
            && s(&row["model"]) != body_model {
            update_session(c, &target_id, &[("model", json!(body_model))]);
        }
    }
    if let Some(cwd_raw) = body["cwd"].as_str().filter(|v| !v.trim().is_empty()) {
        let picked = validate_folder(cwd_raw).map_err(|e| (400, e))?;
        if s(&row["cwd"]) != picked {
            update_session(c, &target_id, &[("cwd", json!(picked))]);
        }
        record_recent(c, owner, &picked);
    }
    if let Some(effort_raw) = body["effort"].as_str().filter(|v| !v.is_empty()) {
        let eff = normalize_effort(effort_raw);
        if s(&row["effort"]) != eff {
            update_session(c, &target_id, &[("effort", json!(eff))]);
        }
    }
    if let Some(mode_raw) = body["permission_mode"].as_str().filter(|v| !v.is_empty()) {
        let mode = valid_mode(mode_raw).map_err(|_| (400, "unsupported permission mode".to_string()))?;
        if session_permission_mode(c, &row) != mode {
            update_session(c, &target_id, &[("permission_mode", json!(mode))]);
        }
    }
    let resolved = resolve_attachments(c, &attachment_ids, owner).map_err(|e| (400, e))?;
    let lane = body["lane"].as_str().unwrap_or("");
    if !lane.is_empty() && lane != "voice" && lane != "planner" {
        return Err((400, "lane must be voice or planner".into()));
    }
    let queued = Queued { prompt: content.clone(), attachments: resolved.clone(),
        lane: if lane.is_empty() { "planner".into() } else { lane.into() },
        message_id: String::new(), display: None, harness_prompt: None };
    if !try_begin(&target_id) {
        // Send-while-busy: FIFO queue, bubble persisted now.
        let l = live(&target_id);
        if l.deleting.load(Ordering::SeqCst) {
            return Err((429, "too many queued messages for this session".into()));
        }
        let display = if resolved.is_empty() { content.clone() } else {
            let markers: Vec<String> = resolved.iter().map(attachment_marker).collect();
            if content.is_empty() { markers.join("\n") }
            else { format!("{content}\n\n{}", markers.join("\n")) }
        };
        let position = {
            let mut q = l.queue.lock().unwrap();
            if q.len() >= QUEUE_MAX {
                return Err((429, "too many queued messages for this session".into()));
            }
            let mid = add_message(c, &target_id, "user", &display, "");
            q.push_back(Queued { message_id: mid, ..queued });
            q.len()
        };
        publish_frame(&target_id, json!({"t": "queued", "sid": target_id, "count": position}));
        notify_sessions_changed(&target_id);
        return Ok(json!({"ok": true, "queued": true, "state": "queued",
                         "position": position, "session_id": target_id,
                         "adopted": target_id != sid}));
    }
    spawn_turn(c, &target_id, queued);
    Ok(json!({"ok": true, "queued": false, "state": "started",
              "session_id": target_id, "adopted": target_id != sid}))
}
// ---------------------------------------------------------------------------
// Edit/retry rewind (sessions.py _rewind_and_resend + rewind.py)
// ---------------------------------------------------------------------------
fn marker_ids(content: &str) -> Vec<String> {
    let mut out = vec![];
    let mut rest = content;
    while let Some(start) = rest.find("[[attachment:") {
        let tail = &rest[start + 13..];
        if let Some(end) = tail.find("]]") {
            let inner = &tail[..end];
            if let Some(id) = inner.split(':').next() {
                if !id.is_empty() && !id.contains(']') { out.push(id.to_string()); }
            }
            rest = &tail[end + 2..];
        } else { break; }
    }
    out
}
fn marker_lines(content: &str) -> Vec<String> {
    let mut out = vec![];
    let mut rest = content;
    while let Some(start) = rest.find("[[attachment:") {
        let tail = &rest[start..];
        if let Some(end) = tail.find("]]") {
            out.push(tail[..end + 2].to_string());
            rest = &tail[end + 2..];
        } else { break; }
    }
    out
}
fn strip_markers(content: &str) -> String {
    let mut out = content.to_string();
    for line in marker_lines(content) { out = out.replace(&line, ""); }
    out.replace("\n\n\n", "\n\n").trim().to_string()
}
fn seed_prompt(prior: &[Value], current: &str) -> String {
    if prior.is_empty() { return current.to_string(); }
    let mut rendered: Vec<String> = vec![];
    for m in prior {
        let mut text = strip_markers(&s(&m["content"]));
        if text.is_empty() { continue; }
        if text.len() > 8000 { text = format!("{}\n[message truncated]", clip(&text, 8000)); }
        let who = if m["role"].as_str() == Some("user") { "User" } else { "Assistant" };
        rendered.push(format!("{who}: {text}"));
    }
    let mut dropped = 0;
    while !rendered.is_empty()
        && rendered.iter().map(|r| r.len()).sum::<usize>() > 60_000 {
        rendered.remove(0);
        dropped += 1;
    }
    let mut note = "[Context note from the Atlas dashboard: this conversation was edited and rewound. The turns below are the surviving history in a fresh session; anything that came after the edited message was removed and must be treated as never having happened. Tool calls and file changes from the surviving turns are not replayed here — re-check the workspace if you need their results. Do not mention this note unless it is directly relevant.]".to_string();
    if dropped > 0 {
        note.push_str(&format!("\n[{dropped} oldest turn(s) omitted from this context note for length.]"));
    }
    format!("{note}\n\n{}\n\n[End of prior history. The user's current message follows.]\n\n{current}",
            rendered.join("\n\n"))
}
fn truncate_from(c: &Cfg, sid: &str, message_id: &str) -> Option<(usize, usize)> {
    let msgs = list_messages(c, sid);
    let idx = msgs.iter().position(|m| m["id"].as_str() == Some(message_id))?;
    let (prior, target, later) = (&msgs[..idx], &msgs[idx], &msgs[idx + 1..]);
    let turn_ids: HashSet<String> = std::iter::once(target).chain(later.iter())
        .map(|m| s(&m["turn_id"])).filter(|t| !t.is_empty()).collect();
    let prior_turns: HashSet<String> = prior.iter()
        .map(|m| s(&m["turn_id"])).filter(|t| !t.is_empty()).collect();
    let x = conn(c);
    let mut removed_events = 0usize;
    if !turn_ids.is_empty() {
        let marks = vec!["?"; turn_ids.len()].join(",");
        let mut vals: Vec<rusqlite::types::Value> = vec![sid.to_string().into()];
        vals.extend(turn_ids.iter().map(|t| rusqlite::types::Value::Text(t.clone())));
        removed_events += x.execute(
            &format!("DELETE FROM chat_event WHERE session_id=? AND turn_id IN ({marks})"),
            rusqlite::params_from_iter(vals)).unwrap_or(0);
        removed_events += x.execute(
            "DELETE FROM chat_event WHERE session_id=? AND turn_id='' AND ts>?",
            params![sid, target["ts"].as_i64().unwrap_or(0)]).unwrap_or(0);
    } else if !prior_turns.is_empty() {
        let marks = vec!["?"; prior_turns.len()].join(",");
        let mut vals: Vec<rusqlite::types::Value> =
            vec![sid.to_string().into(), target["ts"].as_i64().unwrap_or(0).into()];
        vals.extend(prior_turns.iter().map(|t| rusqlite::types::Value::Text(t.clone())));
        removed_events += x.execute(
            &format!("DELETE FROM chat_event WHERE session_id=? AND ts>=? AND turn_id NOT IN ({marks})"),
            rusqlite::params_from_iter(vals)).unwrap_or(0);
    } else {
        removed_events += x.execute(
            "DELETE FROM chat_event WHERE session_id=? AND ts>=?",
            params![sid, target["ts"].as_i64().unwrap_or(0)]).unwrap_or(0);
    }
    let removed_messages = x.execute(
        "DELETE FROM chat_message WHERE session_id=? AND rowid>?",
        params![sid, target["_rowid"].as_i64().unwrap_or(0)]).unwrap_or(0);
    Some((removed_messages, removed_events))
}
async fn codex_fork_before(c: &Cfg, sid: &str, prior_user_texts: &[String],
                           target_text: &str) -> Option<String> {
    let row = session_row(c, sid)?;
    let ref_id = s(&row["agent_ref"]);
    if ref_id.is_empty() || prior_user_texts.is_empty() { return None; }
    let mode = session_permission_mode(c, &row);
    let cwd = {
        let raw = s(&row["cwd"]);
        if raw.is_empty() || !FsPath::new(&raw).is_dir() { home_dir() } else { raw }
    };
    let turn = Turn { model: s(&row["model"]), ref_id: ref_id.clone(),
                      session_id: sid.into(), cwd: cwd.clone(), mode: mode.clone(),
                      ..Default::default() };
    let argv = turn_argv("codex", &turn, "app-server")?;
    // Throwaway app-server on a scratch Live key so stdin routing works.
    let scratch = format!("{sid}-fork-{}", uid());
    let mut spawned = spawn_agent(c, &scratch, "codex", &argv, &turn, false).ok()?;
    set_stdin(&scratch, spawned.child.stdin.take()).await;
    let mut seq = 0i64;
    macro_rules! rpc {
        ($method:expr, $params:expr) => {{
            seq += 1;
            let rid = seq;
            write_stdin(&scratch, &json!({"id": rid, "method": $method, "params": $params}).to_string()).await;
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(45);
            let mut found: Option<Value> = None;
            while std::time::Instant::now() < deadline {
                let remaining = deadline.saturating_duration_since(std::time::Instant::now()).as_secs_f64();
                match recv_line(&mut spawned.lines, remaining).await {
                    Ok(Some(line)) => {
                        if let Some(obj) = parse_json_line(&line) {
                            if obj["id"].as_i64() == Some(rid)
                                && (obj.get("result").is_some() || obj.get("error").is_some()) {
                                if obj["error"].is_object() { found = None; break; }
                                found = Some(obj["result"].clone());
                                break;
                            }
                        }
                    }
                    _ => break,
                }
            }
            found
        }};
    }
    let result = async {
        rpc!("initialize", json!({"clientInfo": {"name": "atlas-dashboard",
            "title": "Atlas Dashboard", "version": "1"}}))?;
        write_stdin(&scratch, &json!({"method": "initialized"}).to_string()).await;
        let params = codex_thread_params(&turn, &mode);
        let mut resume = params.clone();
        resume["threadId"] = json!(ref_id);
        rpc!("thread/resume", resume)?;
        let read = rpc!("thread/read", json!({"threadId": ref_id, "includeTurns": true}))?;
        let turns = read["thread"]["turns"].as_array().cloned().unwrap_or_default();
        // Exact mapping check (rewind.codex_fork_point).
        let mut mapped: Vec<(String, String)> = vec![];
        for t in &turns {
            let mut text = String::new();
            if let Some(items) = t["items"].as_array() {
                for item in items {
                    if !["userMessage", "user_message"].contains(&item["type"].as_str().unwrap_or("")) {
                        continue;
                    }
                    if let Some(parts) = item["content"].as_array() {
                        for block in parts {
                            if block["type"].as_str() == Some("text") {
                                text.push_str(&s(&block["text"]));
                            }
                        }
                    }
                    break;
                }
            }
            mapped.push((s(&t["id"]), text));
        }
        let target_owned = target_text.to_string();
        let expected: Vec<&String> = prior_user_texts.iter().chain(std::iter::once(&target_owned)).collect();
        if mapped.len() < expected.len() { return None; }
        for ((_, text), want) in mapped.iter().zip(&expected) {
            let a = text.trim();
            let b = want.trim();
            if a != b && !a.starts_with(&format!("{b}\n")) { return None; }
        }
        let last_turn_id = mapped[prior_user_texts.len() - 1].0.clone();
        if last_turn_id.is_empty() { return None; }
        let mut fork = params.clone();
        fork["threadId"] = json!(ref_id);
        fork["lastTurnId"] = json!(last_turn_id);
        let forked = rpc!("thread/fork", fork)?;
        let new_ref = s(&forked["thread"]["id"]);
        if new_ref.is_empty() { return None; }
        let verify = rpc!("thread/read", json!({"threadId": new_ref, "includeTurns": true}))?;
        let fork_turns = verify["thread"]["turns"].as_array().map(|a| a.len()).unwrap_or(0);
        if fork_turns != prior_user_texts.len() { return None; }
        Some(new_ref)
    }.await;
    close_stdin(&scratch).await;
    if let Some(pid) = spawned.child.id() { kill_group(pid, "TERM"); }
    let _ = tokio::time::timeout(std::time::Duration::from_secs(2), spawned.child.wait()).await;
    registry().lock().unwrap().remove(&scratch);
    result
}
async fn rewind_and_resend(c: &Cfg, sid: &str, owner: &str, target_id: &str,
                           new_text: &str) -> Result<Value, (u16, String)> {
    let row = session_row(c, sid).ok_or((404, "unknown session".to_string()))?;
    let agent = s(&row["agent"]);
    let l = live(sid);
    l.deleting.store(true, Ordering::SeqCst);
    l.queue.lock().unwrap().clear();
    let outcome = async {
        if !cancel_and_wait(c, sid, 30).await {
            return Err((409, "current turn would not stop".to_string()));
        }
        let messages = list_messages(c, sid);
        let Some(idx) = messages.iter().position(|m| m["id"].as_str() == Some(target_id)) else {
            return Err((404, "unknown message".to_string()));
        };
        if messages[idx]["role"].as_str() != Some("user") {
            return Err((404, "unknown message".to_string()));
        }
        let prior: Vec<Value> = messages[..idx].to_vec();
        let target = messages[idx].clone();
        let prior_user_texts: Vec<String> = prior.iter()
            .filter(|m| m["role"].as_str() == Some("user"))
            .map(|m| strip_markers(&s(&m["content"]))).collect();
        let mut resolved: Vec<Value> = vec![];
        let mut att_note = String::new();
        let att_ids = marker_ids(&s(&target["content"]));
        if !att_ids.is_empty() {
            match resolve_attachments(c, &att_ids, owner) {
                Ok(v) => resolved = v,
                Err(_) => att_note = " Original attachments could not be re-sent.".into(),
            }
        }
        let markers = marker_lines(&s(&target["content"]));
        let display = if markers.is_empty() { new_text.to_string() }
            else if new_text.is_empty() { markers.join("\n") }
            else { format!("{new_text}\n\n{}", markers.join("\n")) };
        let mut mechanism = "fresh".to_string();
        let mut detail = "Fresh harness session (no surviving history to carry).".to_string();
        let mut new_ref = String::new();
        let mut harness_prompt: Option<String> = None;
        if !prior.is_empty() && agent == "codex" && !s(&row["agent_ref"]).is_empty() {
            if let Some(forked) = codex_fork_before(c, sid, &prior_user_texts,
                                                    &strip_markers(&s(&target["content"]))).await {
                mechanism = "codex-thread-fork".into();
                detail = "Codex thread forked at the last surviving turn; removed turns are not in its context.".into();
                new_ref = forked;
            }
        }
        if agent == "atlas" {
            // Operator history lives in the transcript itself; the
            // truncated rows are the context, no seed prompt needed.
            mechanism = "atlas-rewind".into();
            detail = "Atlas session rewound; surviving history stays in the transcript.".into();
        } else if mechanism == "fresh" && !prior.is_empty() {
            mechanism = "fresh-seeded".into();
            detail = format!("{agent} cannot truncate a resumed session, so a fresh session was seeded with the surviving history as context.");
            harness_prompt = Some(seed_prompt(&prior, new_text));
        }
        if harness_prompt.as_deref().unwrap_or(new_text).len() > MAX_PROMPT_BYTES {
            return Err((413, "message too long".to_string()));
        }
        let Some((removed_messages, removed_events)) = truncate_from(c, sid, target_id) else {
            return Err((404, "unknown message".to_string()));
        };
        let x = conn(c);
        let _ = x.execute("UPDATE chat_message SET content=?,turn_id='',ts=? WHERE session_id=? AND id=?",
            params![clip(&display, 1_000_000), now(), sid, target_id]);
        update_session(c, sid, &[("agent_ref", json!(new_ref)),
                                 ("status", json!("idle")), ("turn_id", json!(""))]);
        add_event(c, sid, "status", "rewind", "",
            &format!("{mechanism}: {detail}{att_note}"), "", "", None);
        publish_frame(sid, json!({"t": "truncated", "sid": sid, "mechanism": mechanism}));
        notify_sessions_changed(sid);
        // Claim for the resend (deleting barrier still up; try_begin would
        // refuse, so claim directly like claim_for_rewind).
        if l.busy.compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst).is_err() {
            return Err((409, "a turn is already running".to_string()));
        }
        Ok((resolved, display, harness_prompt, mechanism, detail, att_note,
            removed_messages, removed_events))
    }.await;
    l.deleting.store(false, Ordering::SeqCst);
    let (resolved, display, harness_prompt, mechanism, detail, att_note,
         removed_messages, removed_events) = outcome?;
    spawn_turn(c, sid, Queued { prompt: new_text.to_string(), attachments: resolved,
        lane: "planner".into(), message_id: target_id.to_string(),
        display: Some(display), harness_prompt });
    Ok(json!({"ok": true, "queued": true, "session_id": sid,
              "target_message_id": target_id, "mechanism": mechanism,
              "detail": format!("{detail}{att_note}"),
              "removed_messages": removed_messages,
              "removed_events": removed_events}))
}

// ---------------------------------------------------------------------------
// Discovery (services/chat/discovery.py + discovery_pkg/*) — read-only.
// ---------------------------------------------------------------------------
const HISTORY_CAP: usize = 2000;
const HISTORY_TEXT_CAP: usize = 262_144;
const HISTORY_TITLE_CAP: usize = 60;
static META_CACHE: std::sync::OnceLock<Mutex<HashMap<String, (i64, u64, Value)>>> =
    std::sync::OnceLock::new();
fn title_text(text: &str, fallback: &str) -> String {
    let flat = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.is_empty() { return clip(fallback, HISTORY_TITLE_CAP); }
    if flat.chars().count() > HISTORY_TITLE_CAP {
        format!("{}…", flat.chars().take(HISTORY_TITLE_CAP).collect::<String>())
    } else { flat }
}
fn real_prompt(text: &str) -> bool {
    let t = text.trim_start();
    !(t.is_empty()
        || t.starts_with("<environment_context")
        || t.starts_with("<user_instructions")
        || t.starts_with("<permissions")
        || t.starts_with("<command-")
        || t.starts_with("<local-command")
        || t.starts_with("<workspace")
        || t.starts_with("[escaped: system-reminder"))
}
fn text_of(content: &Value) -> String {
    if let Some(t) = content.as_str() { return t.to_string(); }
    if content.is_object() { return s(&content["text"]); }
    if let Some(blocks) = content.as_array() {
        let mut out = vec![];
        for b in blocks {
            if ["text", "input_text", "output_text"].contains(&b["type"].as_str().unwrap_or("")) {
                let t = s(&b["text"]);
                if !t.is_empty() { out.push(t); }
            }
        }
        return out.join("\n");
    }
    String::new()
}
fn ts_value(v: &Value) -> i64 {
    if let Some(n) = v.as_i64() { return if n > 10_000_000_000 { n / 1000 } else { n }; }
    if let Some(n) = v.as_f64() {
        let n = n as i64;
        return if n > 10_000_000_000 { n / 1000 } else { n };
    }
    if let Some(t) = v.as_str() {
        if let Ok(n) = t.parse::<i64>() { return if n > 10_000_000_000 { n / 1000 } else { n }; }
        if let Some(epoch) = iso_to_epoch(t) { return epoch; }
    }
    0
}
fn iso_to_epoch(t: &str) -> Option<i64> {
    // 2026-01-02T03:04:05(.123)(Z|+01:00) — civil-date conversion, no chrono.
    let bytes: Vec<char> = t.chars().collect();
    let num = |a: usize, b: usize| -> Option<i64> {
        t.get(a..b)?.parse::<i64>().ok()
    };
    if bytes.len() < 19 || bytes[4] != '-' || bytes[7] != '-' { return None; }
    let (y, mo, d) = (num(0, 4)?, num(5, 7)?, num(8, 10)?);
    let (h, mi, sec) = (num(11, 13)?, num(14, 16)?, num(17, 19)?);
    let yy = if mo <= 2 { y - 1 } else { y };
    let era = yy.div_euclid(400);
    let yoe = yy - era * 400;
    let mp = (mo + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146097 + doe - 719468;
    let mut epoch = days * 86400 + h * 3600 + mi * 60 + sec;
    if let Some(idx) = t.rfind(['+', '-']) {
        if idx > 19 {
            let off = &t[idx..];
            let parts: Vec<&str> = off.split(':').collect();
            if parts.len() == 2 {
                let oh: i64 = parts[0].parse().ok()?;
                let om: i64 = parts[1].parse().ok()?;
                epoch -= oh * 3600 + if oh < 0 { -om * 60 } else { om * 60 };
            }
        }
    }
    Some(epoch)
}
fn file_stamp(p: &FsPath) -> (i64, u64) {
    match std::fs::metadata(p) {
        Ok(m) => {
            let mt = m.modified().ok()
                .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                .map(|d| d.as_secs() as i64).unwrap_or(0);
            (mt, m.len())
        }
        Err(_) => (0, 0),
    }
}
fn cached_meta<F: FnOnce() -> Value>(p: &FsPath, build: F) -> Value {
    let (mtime, size) = file_stamp(p);
    let key = p.to_string_lossy().to_string();
    let cache = META_CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some((m, s2, v)) = cache.lock().unwrap().get(&key) {
        if *m == mtime && *s2 == size { return v.clone(); }
    }
    let v = build();
    let mut guard = cache.lock().unwrap();
    if guard.len() > 4096 { guard.clear(); }
    guard.insert(key, (mtime, size, v.clone()));
    v
}
fn read_head_tail(p: &FsPath, head_n: usize, tail_bytes: usize) -> Vec<String> {
    use std::io::{BufRead, Read, Seek, SeekFrom};
    let Ok(file) = std::fs::File::open(p) else { return vec![] };
    let size = file.metadata().map(|m| m.len()).unwrap_or(0);
    let mut lines: Vec<String> = vec![];
    let mut reader = std::io::BufReader::new(file);
    for line in reader.by_ref().lines().take(head_n) {
        match line { Ok(l) => lines.push(l), Err(_) => break }
    }
    if size > tail_bytes as u64 {
        let mut inner = reader.into_inner();
        if inner.seek(SeekFrom::End(-(tail_bytes as i64))).is_ok() {
            let mut buf = vec![];
            if inner.read_to_end(&mut buf).is_ok() {
                let text = String::from_utf8_lossy(&buf);
                let mut tail: Vec<&str> = text.lines().collect();
                if !tail.is_empty() { tail.remove(0); }
                lines.extend(tail.into_iter().map(|l| l.to_string()));
            }
        }
    }
    lines
}
fn newest_files(mut paths: Vec<std::path::PathBuf>, cap: usize) -> Vec<std::path::PathBuf> {
    paths.sort_by_key(|p| std::cmp::Reverse(file_stamp(p).0));
    paths.truncate(cap);
    paths
}
fn disc_row(id: &str, agent: &str, title: String, cwd: &str, updated: i64) -> Value {
    json!({"id": id, "agent": agent, "title": title,
           "project": cwd.rsplit('/').next().unwrap_or(cwd),
           "cwd": cwd, "updated_at": updated, "status": "done",
           "resumable": true, "source": "history"})
}
fn discover_claude(limit: usize) -> Vec<Value> {
    let base = envs("CLAUDE_CONFIG_DIR", "");
    let root = PathBuf::from(if base.is_empty() { format!("{}/.claude", home_dir()) } else { base })
        .join("projects");
    let mut files = vec![];
    if let Ok(projects) = std::fs::read_dir(&root) {
        for project in projects.flatten() {
            if !project.path().is_dir() { continue; }
            if let Ok(entries) = std::fs::read_dir(project.path()) {
                for e in entries.flatten() {
                    let p = e.path();
                    if p.extension().map(|x| x == "jsonl").unwrap_or(false) { files.push(p); }
                }
            }
        }
    }
    let mut out = vec![];
    for p in newest_files(files, limit + 20) {
        let row = cached_meta(&p, || {
            let sid = p.file_stem().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
            let (mut title, mut cwd, mut updated) = (String::new(), String::new(), 0i64);
            for line in read_head_tail(&p, 40, 64 * 1024) {
                let Some(rec) = parse_json_line(&line) else { continue };
                let ts = ts_value(&rec["timestamp"]);
                if ts > updated { updated = ts; }
                if cwd.is_empty() && rec["cwd"].is_string() { cwd = s(&rec["cwd"]); }
                if title.is_empty() && rec["type"].as_str() == Some("user") {
                    let text = text_of(&rec["message"]["content"]);
                    if real_prompt(&text) { title = text; }
                }
            }
            if updated == 0 { updated = file_stamp(&p).0; }
            if title.is_empty() {
                let slug = p.parent().and_then(|d| d.file_name())
                    .map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
                title = if cwd.is_empty() { slug.replace('-', "/") } else { cwd.clone() };
            }
            disc_row(&sid, "claude", title_text(&title, &cwd), &cwd, updated)
        });
        out.push(row);
    }
    out
}
fn codex_sessions_root() -> std::path::PathBuf {
    let base = envs("CODEX_HOME", "");
    PathBuf::from(if base.is_empty() { format!("{}/.codex", home_dir()) } else { base })
        .join("sessions")
}
fn walk_files(root: &FsPath, depth: usize, out: &mut Vec<std::path::PathBuf>) {
    if depth == 0 { return; }
    if let Ok(entries) = std::fs::read_dir(root) {
        for e in entries.flatten() {
            let p = e.path();
            if p.is_dir() { walk_files(&p, depth - 1, out); }
            else { out.push(p); }
        }
    }
}
fn codex_meta(p: &FsPath, titles: &HashMap<String, String>) -> Value {
    cached_meta(p, || {
        let (mut id, mut cwd, mut title, mut updated) =
            (String::new(), String::new(), String::new(), 0i64);
        for line in read_head_tail(p, 60, 64 * 1024) {
            let Some(rec) = parse_json_line(&line) else { continue };
            let ts = ts_value(&rec["timestamp"]);
            if ts > updated { updated = ts; }
            let payload = &rec["payload"];
            if id.is_empty() {
                id = s(&payload["session_id"]);
                if id.is_empty() { id = s(&payload["id"]); }
            }
            if cwd.is_empty() && payload["cwd"].is_string() { cwd = s(&payload["cwd"]); }
            if title.is_empty() {
                if payload["type"].as_str() == Some("user_message") {
                    let text = s(&payload["message"]);
                    if real_prompt(&text) { title = text; }
                } else if payload["type"].as_str() == Some("message")
                    && payload["role"].as_str() == Some("user") {
                    let text = text_of(&payload["content"]);
                    if real_prompt(&text) { title = text; }
                }
            }
        }
        if id.is_empty() {
            id = p.file_stem().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
        }
        if title.is_empty() {
            title = titles.get(&id).cloned()
                .unwrap_or_else(|| cwd.rsplit('/').next().unwrap_or(&id).to_string());
        }
        if updated == 0 { updated = file_stamp(p).0; }
        disc_row(&id, "codex", title_text(&title, &id), &cwd, updated)
    })
}
fn discover_codex(limit: usize) -> Vec<Value> {
    let base = envs("CODEX_HOME", "");
    let home = if base.is_empty() { format!("{}/.codex", home_dir()) } else { base };
    let mut titles: HashMap<String, String> = HashMap::new();
    if let Ok(text) = std::fs::read_to_string(FsPath::new(&home).join("session_index.jsonl")) {
        for line in text.lines() {
            if let Some(rec) = parse_json_line(line) {
                let id = s(&rec["id"]);
                let id = if id.is_empty() { s(&rec["session_id"]) } else { id };
                let title = s(&rec["thread_name"]);
                let title = if title.is_empty() { s(&rec["title"]) } else { title };
                if !id.is_empty() && !title.is_empty() { titles.insert(id, title); }
            }
        }
    }
    let mut files = vec![];
    walk_files(&codex_sessions_root(), 6, &mut files);
    files.retain(|p| {
        let name = p.file_name().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
        name.starts_with("rollout-") && name.ends_with(".jsonl")
    });
    newest_files(files, limit + 20).iter().map(|p| codex_meta(p, &titles)).collect()
}
fn hermes_dump_rows(limit: usize) -> HashMap<String, Value> {
    let base = envs("HERMES_HOME", "");
    let home = PathBuf::from(if base.is_empty() { format!("{}/.hermes", home_dir()) } else { base })
        .to_path_buf();
    let mut dirs = vec![home.join("sessions")];
    if let Ok(profiles) = std::fs::read_dir(home.join("profiles")) {
        for p in profiles.flatten() { dirs.push(p.path().join("sessions")); }
    }
    let mut files = vec![];
    for d in dirs {
        if let Ok(entries) = std::fs::read_dir(&d) {
            for e in entries.flatten() {
                let p = e.path();
                let name = p.file_name().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
                if name.ends_with(".json") && name != "sessions.json" && name != "index.json" {
                    files.push(p);
                }
            }
        }
    }
    let mut out: HashMap<String, Value> = HashMap::new();
    for p in newest_files(files, limit + 20) {
        if file_stamp(&p).1 > 16 * 1024 * 1024 { continue; }
        let row = cached_meta(&p, || {
            let Ok(text) = std::fs::read_to_string(&p) else { return Value::Null };
            let Some(data) = parse_json_line(&text) else { return Value::Null };
            let mut id = s(&data["session_id"]);
            if id.is_empty() {
                id = p.file_stem().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
            }
            let (mut title, mut cwd) = (String::new(), String::new());
            if let Some(messages) = data["request"]["body"]["messages"].as_array() {
                for m in messages {
                    if m["role"].as_str() != Some("user") { continue; }
                    let mut text = text_of(&m["content"]);
                    if let Some(rest) = text.strip_prefix("[Workspace::v1: ") {
                        if let Some(end) = rest.find(']') {
                            cwd = rest[..end].trim().to_string();
                            text = rest[end + 1..].trim_start().to_string();
                        }
                    }
                    if real_prompt(&text) { title = text; break; }
                }
            }
            disc_row(&id, "hermes", title_text(&title, &id), &cwd, file_stamp(&p).0)
        });
        if row.is_object() { out.insert(s(&row["id"]), row); }
    }
    out
}
fn hermes_state_db() -> std::path::PathBuf {
    let base = envs("HERMES_HOME", "");
    PathBuf::from(if base.is_empty() { format!("{}/.hermes", home_dir()) } else { base })
        .join("state.db")
}
fn open_ro(p: &FsPath) -> Option<rusqlite::Connection> {
    rusqlite::Connection::open_with_flags(p,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX).ok()
}
fn discover_hermes(limit: usize) -> Vec<Value> {
    let mut rows = hermes_dump_rows(limit);
    if let Some(db) = open_ro(&hermes_state_db()) {
        let cols = table_cols(&db, "sessions");
        if cols.contains("id") {
            let pick = |name: &str| if cols.contains(name) { name.to_string() } else { "NULL".to_string() };
            let mut conds = vec![];
            if cols.contains("hidden") { conds.push("COALESCE(hidden,0)=0"); }
            if cols.contains("archived") { conds.push("COALESCE(archived,0)=0"); }
            let sql = format!(
                "SELECT id,{} AS title,{} AS cwd,{} AS started,{} AS activity FROM sessions {} ORDER BY COALESCE({}, {}, 0) DESC LIMIT {}",
                pick("title"), pick("cwd"), pick("started_at"), pick("last_activity_at"),
                if conds.is_empty() { String::new() } else { format!("WHERE {}", conds.join(" AND ")) },
                pick("last_activity_at"), pick("started_at"), limit + 20);
            if let Ok(mut stmt) = db.prepare(&sql) {
                let found = stmt.query_map([], |r| Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, Option<String>>(1)?,
                    r.get::<_, Option<String>>(2)?,
                    r.get::<_, Option<i64>>(3)?,
                    r.get::<_, Option<i64>>(4)?,
                ))).ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
                for (id, title, cwd, started, activity) in found {
                    let updated = activity.or(started).unwrap_or(0);
                    let updated = if updated > 10_000_000_000 { updated / 1000 } else { updated };
                    let cwd = cwd.unwrap_or_default();
                    let title = title.unwrap_or_default();
                    rows.insert(id.clone(), disc_row(&id, "hermes",
                        title_text(&title, &id), &cwd, updated));
                }
            }
        }
    }
    rows.into_values().collect()
}
fn discover_pi(limit: usize) -> Vec<Value> {
    let base = envs("PI_CODING_AGENT_DIR", "");
    let root = PathBuf::from(if base.is_empty() { format!("{}/.pi/agent", home_dir()) } else { base })
        .join("sessions");
    let mut files = vec![];
    if let Ok(dirs) = std::fs::read_dir(&root) {
        for d in dirs.flatten() {
            if let Ok(entries) = std::fs::read_dir(d.path()) {
                for e in entries.flatten() {
                    let p = e.path();
                    if p.extension().map(|x| x == "jsonl").unwrap_or(false) { files.push(p); }
                }
            }
        }
    }
    let mut out = vec![];
    for p in newest_files(files, limit + 20) {
        let row = cached_meta(&p, || {
            let (mut id, mut cwd, mut title, mut updated) =
                (String::new(), String::new(), String::new(), 0i64);
            for line in read_head_tail(&p, 40, 64 * 1024) {
                let Some(rec) = parse_json_line(&line) else { continue };
                let ts = ts_value(&rec["timestamp"]);
                if ts > updated { updated = ts; }
                if rec["type"].as_str() == Some("session") {
                    id = s(&rec["id"]);
                    cwd = s(&rec["cwd"]);
                } else if title.is_empty() && rec["type"].as_str() == Some("message")
                    && rec["message"]["role"].as_str() == Some("user") {
                    let text = text_of(&rec["message"]["content"]);
                    if real_prompt(&text) { title = text; }
                }
            }
            if id.is_empty() {
                id = p.file_stem().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
            }
            if updated == 0 { updated = file_stamp(&p).0; }
            disc_row(&id, "pi", title_text(&title, &id), &cwd, updated)
        });
        out.push(row);
    }
    out
}
fn opencode_db() -> std::path::PathBuf {
    let base = envs("XDG_DATA_HOME", "");
    let data = if base.is_empty() { format!("{}/.local/share", home_dir()) } else { base };
    FsPath::new(&data).join("opencode").join("opencode.db")
}
fn discover_opencode(limit: usize) -> Vec<Value> {
    let mut rows: HashMap<String, Value> = HashMap::new();
    let Some(db) = open_ro(&opencode_db()) else { return vec![] };
    // V1
    if table_cols(&db, "session").contains("id") {
        let sql = format!(
            "SELECT id, COALESCE(title,''), COALESCE(directory,''), COALESCE(time_updated,0) \
             FROM session WHERE time_archived IS NULL AND (parent_id IS NULL OR parent_id='') \
             ORDER BY time_updated DESC LIMIT {}", limit + 20);
        if let Ok(mut stmt) = db.prepare(&sql) {
            let found = stmt.query_map([], |r| Ok((
                r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, String>(2)?, r.get::<_, i64>(3)?,
            ))).ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
            for (id, title, cwd, updated) in found {
                rows.insert(id.clone(), disc_row(&id, "opencode",
                    title_text(&title, &id), &cwd, updated / 1000));
            }
        }
    }
    // V2 wins on the same id.
    if table_cols(&db, "session_v2").contains("id") {
        let sql = format!(
            "SELECT id, COALESCE(title,''), COALESCE(directory,''), COALESCE(time_updated,0) \
             FROM session_v2 WHERE time_archived IS NULL AND (parent_id IS NULL OR parent_id='') \
             ORDER BY time_updated DESC LIMIT {}", limit + 20);
        if let Ok(mut stmt) = db.prepare(&sql) {
            let found = stmt.query_map([], |r| Ok((
                r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                r.get::<_, String>(2)?, r.get::<_, i64>(3)?,
            ))).ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
            for (id, title, cwd, updated) in found {
                let title = if title.trim().is_empty() {
                    db.query_row(
                        "SELECT data FROM session_message WHERE session_id=? AND type='user' ORDER BY time_created LIMIT 1",
                        params![id],
                        |r| r.get::<_, String>(0)).ok()
                        .and_then(|raw| parse_json_line(&raw))
                        .map(|v| s(&v["text"])).unwrap_or_default()
                } else { title };
                rows.insert(id.clone(), disc_row(&id, "opencode",
                    title_text(&title, &id), &cwd, updated / 1000));
            }
        }
    }
    rows.into_values().collect()
}
pub(crate) fn discover(agent: &str, limit: i64) -> Vec<Value> {
    let limit = if limit <= 0 { 200 } else { (limit as usize).min(1000) };
    let mut rows = match agent {
        "claude" => discover_claude(limit),
        "codex" => discover_codex(limit),
        "hermes" => discover_hermes(limit),
        "opencode" => discover_opencode(limit),
        "pi" => discover_pi(limit),
        _ => vec![],
    };
    rows.retain(|r| !s(&r["id"]).is_empty());
    rows.sort_by(|a, b| {
        b["updated_at"].as_i64().unwrap_or(0).cmp(&a["updated_at"].as_i64().unwrap_or(0))
            .then_with(|| s(&b["id"]).cmp(&s(&a["id"])))
    });
    rows.truncate(limit);
    rows
}
pub(crate) fn discover_all(limit: i64) -> Vec<Value> {
    let mut out = vec![];
    for agent in HARNESS { out.extend(discover(agent, limit)); }
    out.sort_by(|a, b| {
        b["updated_at"].as_i64().unwrap_or(0).cmp(&a["updated_at"].as_i64().unwrap_or(0))
            .then_with(|| s(&b["id"]).cmp(&s(&a["id"])))
    });
    out
}
pub(crate) fn refresh_discovered_index(c: &Cfg, agent: &str, limit: i64) -> usize {
    ensure_schema(c);
    let rows = discover(agent, limit);
    let x = conn(c);
    let _ = x.execute("DELETE FROM chat_discovered WHERE agent=?", params![agent]);
    let mut count = 0;
    for r in &rows {
        if x.execute("INSERT OR REPLACE INTO chat_discovered(agent,agent_ref,title,cwd,project,resumable,updated_at) VALUES(?,?,?,?,?,?,?)",
            params![agent, s(&r["id"]), s(&r["title"]), s(&r["cwd"]), s(&r["project"]),
                    r["resumable"].as_bool().unwrap_or(false) as i64,
                    r["updated_at"].as_i64().unwrap_or(0)]).is_ok() {
            count += 1;
        }
    }
    count
}
fn history_row(role: &str, content: &str, ts: i64) -> Value {
    json!({"id": "", "role": role, "content": clip(content, HISTORY_TEXT_CAP), "ts": ts})
}
fn read_jsonl_history(p: &FsPath, kind: &str) -> Vec<Value> {
    let Ok(text) = std::fs::read_to_string(p) else { return vec![] };
    let mut out = vec![];
    for line in text.lines() {
        if out.len() >= HISTORY_CAP { break; }
        let Some(rec) = parse_json_line(line) else { continue };
        let (role, content) = match kind {
            "claude" => {
                let t = rec["type"].as_str().unwrap_or("");
                if t != "user" && t != "assistant" { continue; }
                (s(&rec["message"]["role"]), text_of(&rec["message"]["content"]))
            }
            "codex" => {
                let payload = &rec["payload"];
                if payload["type"].as_str() != Some("message") { continue; }
                (s(&payload["role"]), text_of(&payload["content"]))
            }
            "pi" => {
                if rec["type"].as_str() != Some("message") { continue; }
                (s(&rec["message"]["role"]), text_of(&rec["message"]["content"]))
            }
            _ => continue,
        };
        if (role != "user" && role != "assistant") || content.trim().is_empty() { continue; }
        out.push(history_row(&role, &content, ts_value(&rec["timestamp"])));
    }
    out
}
pub(crate) fn read_history(agent: &str, session_id: &str) -> Vec<Value> {
    if session_id.is_empty() || session_id.len() > 256
        || session_id.contains('/') || session_id.contains('\\')
        || session_id.contains("..") {
        return vec![];
    }
    match agent {
        "claude" => {
            let base = envs("CLAUDE_CONFIG_DIR", "");
            let root = PathBuf::from(if base.is_empty() { format!("{}/.claude", home_dir()) } else { base })
                .join("projects");
            if let Ok(projects) = std::fs::read_dir(&root) {
                for project in projects.flatten() {
                    let p = project.path().join(format!("{session_id}.jsonl"));
                    if p.is_file() { return read_jsonl_history(&p, "claude"); }
                }
            }
            vec![]
        }
        "codex" => {
            let mut files = vec![];
            walk_files(&codex_sessions_root(), 6, &mut files);
            files.retain(|p| p.file_name().map(|n| n.to_string_lossy().contains(session_id)).unwrap_or(false));
            for p in &files {
                let rows = read_jsonl_history(p, "codex");
                if !rows.is_empty() { return rows; }
            }
            // Fallback: meta scan.
            let titles = HashMap::new();
            let mut all = vec![];
            walk_files(&codex_sessions_root(), 6, &mut all);
            for p in newest_files(all, 220) {
                if codex_meta(&p, &titles)["id"].as_str() == Some(session_id) {
                    return read_jsonl_history(&p, "codex");
                }
            }
            vec![]
        }
        "pi" => {
            let p = pi_session_file(session_id);
            if p.is_empty() { vec![] } else { read_jsonl_history(FsPath::new(&p), "pi") }
        }
        "hermes" => {
            if let Some(db) = open_ro(&hermes_state_db()) {
                let cols = table_cols(&db, "messages");
                if cols.contains("session_id") && cols.contains("role") && cols.contains("content") {
                    let ts_col = if cols.contains("timestamp") { "timestamp" } else { "0" };
                    let order = if cols.contains("id") { "id" } else { "rowid" };
                    let sql = format!(
                        "SELECT role, content, {ts_col} FROM messages WHERE session_id=? ORDER BY {order} LIMIT {HISTORY_CAP}");
                    if let Ok(mut stmt) = db.prepare(&sql) {
                        let found = stmt.query_map(params![session_id], |r| Ok((
                            r.get::<_, String>(0)?, r.get::<_, String>(1)?,
                            r.get::<_, Option<i64>>(2)?,
                        ))).ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
                        let rows: Vec<Value> = found.into_iter()
                            .filter(|(role, content, _)| (role == "user" || role == "assistant")
                                && !content.trim().is_empty())
                            .map(|(role, content, ts)| history_row(&role, &content, ts.unwrap_or(0)))
                            .collect();
                        if !rows.is_empty() { return rows; }
                    }
                }
            }
            // Dump fallback.
            let base = envs("HERMES_HOME", "");
            let home = PathBuf::from(if base.is_empty() { format!("{}/.hermes", home_dir()) } else { base })
                .to_path_buf();
            let mut dirs = vec![home.join("sessions")];
            if let Ok(profiles) = std::fs::read_dir(home.join("profiles")) {
                for p in profiles.flatten() { dirs.push(p.path().join("sessions")); }
            }
            for d in dirs {
                if let Ok(entries) = std::fs::read_dir(&d) {
                    for e in entries.flatten() {
                        let p = e.path();
                        if file_stamp(&p).1 > 16 * 1024 * 1024 { continue; }
                        let Ok(text) = std::fs::read_to_string(&p) else { continue };
                        let Some(data) = parse_json_line(&text) else { continue };
                        let mut id = s(&data["session_id"]);
                        if id.is_empty() {
                            id = p.file_stem().map(|v| v.to_string_lossy().to_string()).unwrap_or_default();
                        }
                        if id != session_id { continue; }
                        let mut out = vec![];
                        if let Some(messages) = data["request"]["body"]["messages"].as_array() {
                            for m in messages {
                                if out.len() >= HISTORY_CAP { break; }
                                let role = s(&m["role"]);
                                if role != "user" && role != "assistant" { continue; }
                                let mut content = text_of(&m["content"]);
                                if let Some(rest) = content.strip_prefix("[Workspace::v1: ") {
                                    if let Some(end) = rest.find(']') {
                                        content = rest[end + 1..].trim_start().to_string();
                                    }
                                }
                                if content.trim().is_empty() { continue; }
                                out.push(history_row(&role, &content, file_stamp(&p).0));
                            }
                        }
                        return out;
                    }
                }
            }
            vec![]
        }
        "opencode" => {
            let Some(db) = open_ro(&opencode_db()) else { return vec![] };
            // V2
            if table_cols(&db, "session_message").contains("session_id") {
                let sql = format!(
                    "SELECT type, data, COALESCE(time_created,0) FROM session_message \
                     WHERE session_id=? ORDER BY time_created LIMIT {HISTORY_CAP}");
                if let Ok(mut stmt) = db.prepare(&sql) {
                    let found = stmt.query_map(params![session_id], |r| Ok((
                        r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?,
                    ))).ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
                    let mut out = vec![];
                    for (kind, raw, ts) in found {
                        let role = match kind.as_str() {
                            "user" => "user",
                            "assistant" => "assistant",
                            _ => continue,
                        };
                        let Some(data) = parse_json_line(&raw) else { continue };
                        let content = s(&data["text"]);
                        if content.trim().is_empty() { continue; }
                        out.push(history_row(role, &content, ts / 1000));
                    }
                    if !out.is_empty() { return out; }
                }
            }
            // V1: message.data.role + part.data text blocks.
            if table_cols(&db, "message").contains("session_id") {
                let sql = format!(
                    "SELECT id, data, COALESCE(time_created,0) FROM message \
                     WHERE session_id=? ORDER BY time_created LIMIT {HISTORY_CAP}");
                if let Ok(mut stmt) = db.prepare(&sql) {
                    let found = stmt.query_map(params![session_id], |r| Ok((
                        r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?,
                    ))).ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
                    let mut out = vec![];
                    for (mid, raw, ts) in found {
                        let Some(data) = parse_json_line(&raw) else { continue };
                        let role = s(&data["role"]);
                        if role != "user" && role != "assistant" { continue; }
                        let mut content = String::new();
                        if let Ok(mut p_stmt) = db.prepare(
                            "SELECT data FROM part WHERE message_id=? ORDER BY time_created") {
                            let parts = p_stmt.query_map(params![mid], |r| r.get::<_, String>(0))
                                .ok().map(|it| it.flatten().collect::<Vec<_>>()).unwrap_or_default();
                            for part_raw in parts {
                                if let Some(part) = parse_json_line(&part_raw) {
                                    if part["type"].as_str() == Some("text") {
                                        if !content.is_empty() { content.push('\n'); }
                                        content.push_str(&s(&part["text"]));
                                    }
                                }
                            }
                        }
                        if content.trim().is_empty() { continue; }
                        out.push(history_row(&role, &content, ts / 1000));
                    }
                    return out;
                }
            }
            vec![]
        }
        _ => vec![],
    }
}

// ---------------------------------------------------------------------------
// HTTP routes not already registered by main.rs / other lanes.
// ---------------------------------------------------------------------------
fn auth(app: &App, h: &HeaderMap, ci: &ConnectInfo<SocketAddr>, csrf: bool)
    -> Result<String, Response> {
    let ip = client_ip(h, &peer(ConnectInfo(ci.0)));
    require(app, h, &ip)?;
    if csrf { require_csrf(app, h)?; }
    ensure_schema(&app.cfg);
    Ok(owner_of(app, h))
}
fn body_string(body: &Value, key: &str, max: usize) -> Result<Option<String>, Response> {
    match body.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(v)) if v.chars().count() <= max => Ok(Some(v.clone())),
        Some(Value::String(_)) => Err(err(422, &format!("{key} too long"))),
        Some(_) => Err(err(422, &format!("{key} must be a string"))),
    }
}
async fn session_patch(State(app): State<App>, Path(sid): Path<String>, h: HeaderMap,
                       ci: ConnectInfo<SocketAddr>, Json(body): Json<Value>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    if sid.len() > 256 || !may_mutate(&app.cfg, &sid, &owner) {
        return err(404, "unknown session");
    }
    let Some(row) = session_row(&app.cfg, &sid) else { return err(404, "unknown session") };
    if !body.is_object() { return err(422, "Request body must be an object"); }
    let mut applied = Map::new();
    let mut fields: Vec<(&str, Value)> = vec![];
    let mut new_cwd = String::new();
    let mut full_mode = false;
    match body_string(&body, "title", 300) {
        Ok(Some(title)) => {
            fields.push(("title", json!(title)));
            applied.insert("title".into(), json!(title));
        }
        Ok(None) => {}
        Err(r) => return r,
    }
    match body_string(&body, "permission_mode", 32) {
        Ok(Some(raw)) => {
            let mode = match valid_mode(&raw) { Ok(v) => v, Err(r) => return r };
            full_mode = mode == "full";
            fields.push(("permission_mode", json!(mode)));
            applied.insert("permission_mode".into(), json!(mode));
        }
        Ok(None) => {}
        Err(r) => return r,
    }
    match body_string(&body, "cwd", 4096) {
        Ok(Some(raw)) => {
            let cwd = match validate_folder(&raw) {
                Ok(v) => v,
                Err(e) => return err(400, &e),
            };
            new_cwd = cwd.clone();
            fields.push(("cwd", json!(cwd)));
            applied.insert("cwd".into(), json!(cwd));
        }
        Ok(None) => {}
        Err(r) => return r,
    }
    match body_string(&body, "effort", 16) {
        Ok(Some(raw)) => {
            let effort = normalize_effort(&raw);
            fields.push(("effort", json!(effort)));
            applied.insert("effort".into(), json!(effort));
        }
        Ok(None) => {}
        Err(r) => return r,
    }
    match body_string(&body, "model", 200) {
        Ok(Some(raw)) => {
            let model = raw.trim().to_string();
            if s(&row["agent"]) == "atlas" {
                if !valid_atlas_model(&model) {
                    return err(400, "Atlas model must be '' (auto) or 'provider/model-id'");
                }
            } else if !model.is_empty() && !is_native_for(&s(&row["agent"]), &model) {
                return err(400, "model lane does not belong to this agent");
            }
            fields.push(("model", json!(model)));
            applied.insert("model".into(), json!(model));
        }
        Ok(None) => {}
        Err(r) => return r,
    }
    if fields.is_empty() { return err(400, "nothing to update"); }
    update_session(&app.cfg, &sid, &fields);
    if !new_cwd.is_empty() { record_recent(&app.cfg, &owner, &new_cwd); }
    if full_mode {
        for request_id in pending_approvals(&sid) {
            resolve_approval(&app.cfg, &sid, &request_id, "allow").await;
        }
    }
    notify_sessions_changed(&sid);
    let mut out = Map::new();
    out.insert("ok".into(), json!(true));
    out.extend(applied);
    Json(Value::Object(out)).into_response()
}
async fn dispatch_route(State(app): State<App>, Path(sid): Path<String>, h: HeaderMap,
                        ci: ConnectInfo<SocketAddr>, Json(body): Json<Value>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    if !body.is_object() { return err(422, "Request body must be an object"); }
    match dispatch_message(&app.cfg, &sid, &body, &owner) {
        Ok(v) => Json(v).into_response(),
        Err((code, detail)) => err(code, &detail),
    }
}
async fn approval_route(State(app): State<App>, Path((sid, approval_id)): Path<(String, String)>,
                        h: HeaderMap, ci: ConnectInfo<SocketAddr>, Json(body): Json<Value>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    if sid.len() > 256 || approval_id.len() > 256 {
        return err(404, "unknown approval");
    }
    if !may_mutate(&app.cfg, &sid, &owner) { return err(404, "unknown session"); }
    let decision = body["decision"].as_str().unwrap_or("");
    if !["allow", "always", "deny"].contains(&decision) {
        return err(400, "unsupported decision");
    }
    if resolve_approval(&app.cfg, &sid, &approval_id, decision).await {
        Json(json!({"ok": true})).into_response()
    } else {
        err(404, "approval no longer pending")
    }
}
async fn message_edit(State(app): State<App>, Path((sid, mid)): Path<(String, String)>,
                      h: HeaderMap, ci: ConnectInfo<SocketAddr>, Json(body): Json<Value>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    if sid.len() > 256 || mid.len() > 256 || !may_mutate(&app.cfg, &sid, &owner) {
        return err(404, "unknown session");
    }
    let content = match body_string(&body, "content", 100_000) {
        Ok(Some(v)) => v,
        Ok(None) => return err(422, "content is required"),
        Err(r) => return r,
    };
    let messages = list_messages(&app.cfg, &sid);
    let Some(target) = messages.iter().find(|m| m["id"].as_str() == Some(mid.as_str())) else {
        return err(404, "unknown message");
    };
    if target["role"].as_str() != Some("user") { return err(404, "unknown message"); }
    if content.trim().is_empty() && marker_ids(&s(&target["content"])).is_empty() {
        return err(400, "empty message");
    }
    match rewind_and_resend(&app.cfg, &sid, &owner, &mid, &content).await {
        Ok(v) => Json(v).into_response(),
        Err((code, detail)) => err(code, &detail),
    }
}
async fn message_retry(State(app): State<App>, Path((sid, mid)): Path<(String, String)>,
                       h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    if sid.len() > 256 || mid.len() > 256 || !may_mutate(&app.cfg, &sid, &owner) {
        return err(404, "unknown session");
    }
    let messages = list_messages(&app.cfg, &sid);
    let Some(idx) = messages.iter().position(|m| m["id"].as_str() == Some(mid.as_str())) else {
        return err(404, "unknown message");
    };
    let target_idx = if messages[idx]["role"].as_str() == Some("user") {
        idx
    } else {
        match messages[..idx].iter().rposition(|m| m["role"].as_str() == Some("user")) {
            Some(v) => v,
            None => return err(400, "no user message to retry from"),
        }
    };
    let target = &messages[target_idx];
    let target_id = s(&target["id"]);
    let content = strip_markers(&s(&target["content"]));
    match rewind_and_resend(&app.cfg, &sid, &owner, &target_id, &content).await {
        Ok(v) => Json(v).into_response(),
        Err((code, detail)) => err(code, &detail),
    }
}
async fn attachment_upload(State(app): State<App>, h: HeaderMap,
                           ci: ConnectInfo<SocketAddr>, Json(body): Json<Value>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    let filename = match body_string(&body, "filename", 300) {
        Ok(v) => v.unwrap_or_default(),
        Err(r) => return r,
    };
    let data = match body_string(&body, "data_base64", 36_000_000) {
        Ok(Some(v)) => v,
        Ok(None) => return err(422, "data_base64 is required"),
        Err(r) => return r,
    };
    match store_upload(&app.cfg, &owner, &filename, &data) {
        Ok(attachment) => Json(json!({"attachment": attachment})).into_response(),
        Err(e) => err(400, &e),
    }
}
async fn attachment_get(State(app): State<App>, Path(aid): Path<String>, h: HeaderMap,
                        ci: ConnectInfo<SocketAddr>,
                        Query(query): Query<HashMap<String, String>>) -> Response {
    let owner = match auth(&app, &h, &ci, false) { Ok(v) => v, Err(r) => return r };
    let Some(meta) = load_attachment(&app.cfg, &aid, &owner) else {
        return err(404, "unknown attachment");
    };
    let dir = attach_dir(&app.cfg);
    let thumb = matches!(query.get("thumb").map(|v| v.as_str()), Some("1") | Some("true"));
    let (path, mime) = if thumb {
        let frame = meta["frames"].as_array().and_then(|a| a.first()).map(|v| s(v)).unwrap_or_default();
        let safe = !frame.is_empty()
            && FsPath::new(&frame).file_name().map(|n| n.to_string_lossy() == frame).unwrap_or(false);
        if safe {
            (dir.join(frame), "image/jpeg".to_string())
        } else {
            let ext = s(&meta["ext"]);
            (dir.join(format!("{aid}.{ext}")), s(&meta["mime"]))
        }
    } else {
        let ext = s(&meta["ext"]);
        if ext.is_empty() || !ext.bytes().all(|b| b.is_ascii_alphanumeric()) {
            return err(404, "unknown attachment");
        }
        (dir.join(format!("{aid}.{ext}")), s(&meta["mime"]))
    };
    let Ok(bytes) = std::fs::read(&path) else { return err(404, "unknown attachment") };
    let mut response = Response::new(Body::from(bytes));
    let headers = response.headers_mut();
    headers.insert(header::CONTENT_TYPE,
        mime.parse().unwrap_or_else(|_| "application/octet-stream".parse().unwrap()));
    headers.insert("x-content-type-options", "nosniff".parse().unwrap());
    headers.insert(header::CONTENT_SECURITY_POLICY, "default-src 'none'; sandbox".parse().unwrap());
    headers.insert(header::CACHE_CONTROL, "private, max-age=3600".parse().unwrap());
    headers.insert(header::CONTENT_DISPOSITION, "inline".parse().unwrap());
    response
}
async fn notifications_read(State(app): State<App>, h: HeaderMap,
                            ci: ConnectInfo<SocketAddr>, Json(body): Json<Value>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    let ids: Vec<String> = match body.get("ids") {
        None | Some(Value::Null) => vec![],
        Some(Value::Array(values)) => values.iter().take(500)
            .filter_map(|v| v.as_str().map(|v| v.to_string())).collect(),
        Some(_) => return err(422, "ids must be a list"),
    };
    let x = conn(&app.cfg);
    if ids.is_empty() {
        let _ = x.execute("UPDATE chat_notification SET read=1 WHERE read=0", []);
    } else {
        let marks = vec!["?"; ids.len()].join(",");
        let vals: Vec<rusqlite::types::Value> = ids.into_iter().map(Into::into).collect();
        let _ = x.execute(&format!("UPDATE chat_notification SET read=1 WHERE id IN ({marks})"),
            rusqlite::params_from_iter(vals));
    }
    Json(json!({"ok": true})).into_response()
}
async fn settings_post(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>,
                       Json(body): Json<Value>) -> Response {
    let ip = client_ip(&h, &peer(ConnectInfo(ci.0)));
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    let Some(values) = body.get("values").and_then(|v| v.as_object()) else {
        return err(422, "values must be an object");
    };
    let chat_keys: HashSet<&str> = [
        "chat_max_active", "chat_default_agent", "chat_permission_mode",
        "terminal_max", "terminal_shell", "notifications_enabled",
    ].into_iter().collect();
    let atlas_keys: HashSet<&str> = atlas_setting_defaults().iter().map(|(k, _)| *k).collect();
    let mut unknown: Vec<String> = values.keys()
        .filter(|k| !chat_keys.contains(k.as_str()) && !atlas_keys.contains(k.as_str()))
        .cloned().collect();
    unknown.sort();
    if !unknown.is_empty() {
        return err(400, &format!("unknown setting(s): {}", unknown.join(", ")));
    }
    let mut chat_values: Vec<(String, String)> = vec![];
    let mut atlas_values: Vec<(String, String)> = vec![];
    for (key, raw_value) in values {
        let Some(raw) = raw_value.as_str() else {
            return err(422, &format!("{key} must be a string"));
        };
        if atlas_keys.contains(key.as_str()) {
            match validate_atlas_setting(key, raw) {
                Ok(v) => atlas_values.push((key.clone(), v)),
                Err(e) => return err(400, &e),
            }
            continue;
        }
        let mut value = raw.to_string();
        match key.as_str() {
            "chat_max_active" | "terminal_max" => {
                let (lo, hi) = if key == "chat_max_active" { (1, 64) } else { (0, 64) };
                let n: i64 = match value.trim().parse() {
                    Ok(v) => v,
                    Err(_) => return err(400, &format!("{key} must be an integer")),
                };
                value = n.clamp(lo, hi).to_string();
            }
            "notifications_enabled" => {
                value = value.trim().to_lowercase();
                if value != "true" && value != "false" {
                    return err(400, "notifications_enabled must be true or false");
                }
            }
            "chat_default_agent" => {
                value = value.trim().to_lowercase();
                if !value.is_empty() && !RUNNABLE.contains(&value.as_str()) {
                    return err(400, "unknown default agent");
                }
            }
            "terminal_shell" => {
                let requested = value.trim();
                if !requested.is_empty() {
                    let resolved = resolve_shell(requested);
                    if resolved.is_empty() { return err(400, "unsupported shell"); }
                    value = resolved;
                } else {
                    value = String::new();
                }
            }
            "chat_permission_mode" => {
                value = match valid_mode(&value) {
                    Ok(v) => v,
                    Err(r) => return r,
                };
            }
            _ => {}
        }
        if value.len() > 256 { return err(400, &format!("{key} too long")); }
        chat_values.push((key.clone(), value));
    }
    let x = conn(&app.cfg);
    for (key, value) in &chat_values {
        let _ = x.execute(
            "INSERT INTO chat_setting(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            params![key, value]);
    }
    for (key, value) in &atlas_values {
        let _ = x.execute(
            "INSERT INTO atlas_setting(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            params![key, value]);
    }
    let mut changed: Vec<String> = chat_values.iter().map(|(k, _)| k.clone()).collect();
    changed.sort();
    audit(&app.cfg, "chat_settings_changed", "", &ip, &format!("keys={}", changed.join("+")));
    Json(json!({"settings": merged_settings(&app.cfg)})).into_response()
}
async fn push_key(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, false) { return r; }
    let (_, public_key) = vapid_keys(&app.cfg);
    Json(json!({"public_key": public_key,
                "subscriptions": push_subscriptions(&app.cfg).len()})).into_response()
}
async fn push_subscribe(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>,
                        Json(body): Json<Value>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    let endpoint = body["endpoint"].as_str().unwrap_or("").to_string();
    let p256dh = body["keys"]["p256dh"].as_str().unwrap_or("").to_string();
    let auth_secret = body["keys"]["auth"].as_str().unwrap_or("").to_string();
    if let Err(e) = validate_subscription(&endpoint, &p256dh, &auth_secret) {
        return err(400, &e);
    }
    let x = conn(&app.cfg);
    let ts = now();
    let _ = x.execute(
        "INSERT INTO chat_push_subscription(endpoint,p256dh,auth,created_at,updated_at) VALUES(?,?,?,?,?) \
         ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh,auth=excluded.auth,updated_at=excluded.updated_at",
        params![endpoint, p256dh, auth_secret, ts, ts]);
    let _ = x.execute(
        "DELETE FROM chat_push_subscription WHERE endpoint NOT IN \
         (SELECT endpoint FROM chat_push_subscription ORDER BY updated_at DESC,rowid DESC LIMIT 32)", []);
    Json(json!({"ok": true, "subscriptions": push_subscriptions(&app.cfg).len()})).into_response()
}
async fn push_unsubscribe(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>,
                          Json(body): Json<Value>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    let endpoint = body["endpoint"].as_str().unwrap_or("");
    if !endpoint.is_empty() {
        let endpoint: String = endpoint.chars().take(2048).collect();
        let _ = conn(&app.cfg).execute("DELETE FROM chat_push_subscription WHERE endpoint=?",
            params![endpoint]);
    }
    Json(json!({"ok": true, "subscriptions": push_subscriptions(&app.cfg).len()})).into_response()
}
async fn push_test(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    let cfg = app.cfg.clone();
    let result = tokio::task::spawn_blocking(move || {
        push_send_all(&cfg, "Atlas test finished", "Notifications are working.",
                      "atlas-test", "high", 300)
    }).await.unwrap_or_else(|_| json!({"sent": 0, "pruned": 0, "failed": 0}));
    Json(json!({"ok": result["sent"].as_i64().unwrap_or(0) > 0,
                "sent": result["sent"], "pruned": result["pruned"],
                "failed": result["failed"]})).into_response()
}
async fn folders_recent(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>,
                        Json(body): Json<Value>) -> Response {
    let owner = match auth(&app, &h, &ci, true) { Ok(v) => v, Err(r) => return r };
    let path = match body_string(&body, "path", 4096) {
        Ok(Some(v)) => v,
        Ok(None) => return err(422, "path is required"),
        Err(r) => return r,
    };
    let folder = match validate_folder(&path) {
        Ok(v) => v,
        Err(e) => return err(400, &e),
    };
    record_recent(&app.cfg, &owner, &folder);
    let mut payload = folders_payload(&app.cfg, &owner);
    payload["folder"] = folder_info(&folder);
    Json(payload).into_response()
}
async fn approval_rule_delete(State(app): State<App>, Path(rule_id): Path<String>,
                              h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    if rule_id.len() > 64 { return err(404, "unknown rule"); }
    let deleted = conn(&app.cfg)
        .execute("DELETE FROM chat_approval_rule WHERE id=?", params![rule_id])
        .unwrap_or(0);
    if deleted == 0 { err(404, "unknown rule") }
    else { Json(json!({"ok": true})).into_response() }
}
async fn approval_rules_clear(State(app): State<App>, h: HeaderMap,
                              ci: ConnectInfo<SocketAddr>) -> Response {
    if let Err(r) = auth(&app, &h, &ci, true) { return r; }
    let cleared = conn(&app.cfg).execute("DELETE FROM chat_approval_rule", []).unwrap_or(0);
    Json(json!({"ok": true, "cleared": cleared})).into_response()
}
pub(crate) fn routes() -> Router<App> {
    let uploads = Router::new()
        .route("/api/chat/attachments", post(attachment_upload))
        .layer(DefaultBodyLimit::max(40_000_000));
    Router::new()
        .route("/api/chat/sessions/{sid}", patch(session_patch))
        .route("/api/chat/sessions/{sid}/dispatch", post(dispatch_route))
        .route("/api/chat/sessions/{sid}/approvals/{approval_id}", post(approval_route))
        .route("/api/chat/sessions/{sid}/messages/{mid}/edit", post(message_edit))
        .route("/api/chat/sessions/{sid}/messages/{mid}/retry", post(message_retry))
        .route("/api/chat/attachments/{aid}", get(attachment_get))
        .route("/api/chat/notifications/read", post(notifications_read))
        .route("/api/chat/settings", post(settings_post))
        .route("/api/chat/push/key", get(push_key))
        .route("/api/chat/push/subscribe", post(push_subscribe))
        .route("/api/chat/push/unsubscribe", post(push_unsubscribe))
        .route("/api/chat/push/test", post(push_test))
        .route("/api/chat/folders/recent", post(folders_recent))
        .route("/api/chat/approval-rules/{rule_id}", delete(approval_rule_delete))
        .route("/api/chat/approval-rules/clear", post(approval_rules_clear))
        .merge(uploads)
}

#[cfg(test)]
mod tests {
    #[test]
    fn warm_expiry_and_fingerprint() {
        assert!(!super::warm_expired(1000, 1000 + 2700, 2700));
        assert!(super::warm_expired(1000, 1000 + 2701, 2700));
        let turn = super::Turn {
            prompt: "x".into(), model: "m".into(), ref_id: "r".into(),
            session_id: "s".into(), cwd: "/tmp".into(), fork: false,
            mode: "ask".into(), effort: "low".into(),
            attachments: vec![], session_file: String::new(),
        };
        let a = super::warm_fingerprint("claude", "", &turn, "ask");
        let b = super::warm_fingerprint("claude", "", &turn, "full");
        assert_ne!(a, b);
        assert_eq!(a, super::warm_fingerprint("claude", "", &turn, "ask"));
    }
    use super::*;

    #[test]
    fn push_encryption_matches_rfc8291() {
        let ua_public = b64url_decode(
            "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        ).unwrap();
        let auth = b64url_decode("BTBZMqHH6r4Tts7J_aSIgg").unwrap();
        let salt_vec = b64url_decode("DGv6ra1nlYgDCS1FRnbzlw").unwrap();
        let mut salt = [0u8; 16];
        salt.copy_from_slice(&salt_vec);
        let ephemeral = u256_from_bytes(
            &b64url_decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw").unwrap(),
        );
        let body = encrypt_push_payload(
            b"When I grow up, I want to be a watermelon",
            &ua_public,
            &auth,
            &salt,
            &ephemeral,
        ).unwrap();
        assert_eq!(
            b64url_encode(&body),
            concat!(
                "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml",
                "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT",
                "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
            )
        );
    }

    #[test]
    fn vapid_pem_round_trips_scalar() {
        let scalar = u256_from_bytes(
            &b64url_decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw").unwrap(),
        );
        let public = p256_public(&scalar);
        assert_eq!(
            b64url_encode(&public),
            concat!(
                "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIg",
                "Dll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8"
            )
        );
        assert_eq!(parse_vapid_pem(&vapid_pem(&scalar, &public)), Some(scalar));
    }

    #[test]
    fn ensure_schema_migrates_python_chat_session() {
        // Regression: Python-era DBs lack folder/archived. Without the
        // migration the Rust session-list SELECT fails and owned chats
        // vanish behind discovered native ids ("unknown session").
        let dir = std::env::temp_dir().join(format!("atlas-schema-test-{}", uuid_hex()));
        std::fs::create_dir_all(&dir).unwrap();
        let cfg = Cfg {
            port: 0,
            data: dir.clone(),
            db: dir.join("atlas.db"),
            dist: dir.clone(),
            hosts: vec![],
            tls: false,
            root: dir.clone(),
        };
        conn(&cfg).execute_batch(
            "CREATE TABLE chat_session(id TEXT PRIMARY KEY,agent TEXT NOT NULL,title TEXT NOT NULL DEFAULT '',model TEXT NOT NULL DEFAULT '',cwd TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'idle',agent_ref TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL,turn_id TEXT NOT NULL DEFAULT '',owner TEXT NOT NULL DEFAULT '',permission_mode TEXT NOT NULL DEFAULT '',effort TEXT NOT NULL DEFAULT '');",
        ).unwrap();
        ensure_schema(&cfg);
        let cols = table_cols(&conn(&cfg), "chat_session");
        assert!(cols.contains("folder"));
        assert!(cols.contains("archived"));
        conn(&cfg).execute(
            "INSERT INTO chat_session(id,agent,created_at,updated_at,folder,archived) VALUES('s1','claude',1,2,'',0)",
            [],
        ).unwrap();
        assert_eq!(session_row(&cfg, "s1").unwrap()["id"], "s1");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn pure_chat_helpers_keep_python_shapes() {
        assert_eq!(
            shlex_split("git commit -m 'two words'").unwrap(),
            vec!["git", "commit", "-m", "two words"]
        );
        assert_eq!(
            marker_ids("hello\n\n[[attachment:abc123:image:shot.png]]"),
            vec!["abc123"]
        );
        assert_eq!(
            strip_markers("hello\n\n[[attachment:abc123:image:shot.png]]"),
            "hello"
        );
        assert!(title_text(&"x ".repeat(80), "fallback").chars().count() <= 61);
        let seeded = seed_prompt(
            &[json!({"role": "user", "content": "earlier"}),
              json!({"role": "assistant", "content": "answer"})],
            "current",
        );
        assert!(seeded.contains("User: earlier"));
        assert!(seeded.ends_with("current"));
    }
}
