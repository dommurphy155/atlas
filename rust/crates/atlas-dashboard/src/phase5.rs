// Phase 5: room / terminals / system writes / config / git mutations /
// keys / harness / local models / security writes.
//
// Native Rust against the same SQLite DB, .env, key files and git repos
// the Python dashboard uses. Lane C made proxy runtime, harness verify
// and the local-model ops below native (see crate::native). Remaining
// Python delegation in this file: harness apply/install orchestration,
// local install_runtime/install_model/benchmark jobs, terminal PTY
// helper and `atlas update`. Room agent dispatch (Hermes/Claude/Codex
// activation) is NOT reimplemented: human messages, stop/resume/
// redirect wake real agents through crate::room_dispatch (the Rust
// port of services/room/dispatcher.py + adapters.py).
use crate::{
    admin, audit, client_ip, conn, cookies, envi, envs, err, hash_token, now, peer,
    require, require_csrf, rows_json, uid, valid_session, App, Cfg,
};
use axum::{
    body::Bytes,
    extract::{ws::Message, ConnectInfo, Path, Query, State, WebSocketUpgrade},
    http::{header, HeaderMap},
    response::{IntoResponse, Response},
    routing::{delete, get, patch, post},
    Json, Router,
};
use rusqlite::{params, OptionalExtension};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    io::{BufRead, BufReader, Read, Write},
    net::SocketAddr,
    os::unix::fs::PermissionsExt,
    path::{Path as FsPath, PathBuf},
    process::{Child, ChildStdin, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, OnceLock,
    },
    time::{Duration, Instant},
};

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

pub(crate) fn hex_id() -> String { hash_token(&format!("{}{}", uid(), uid()))[..32].to_string() }
fn root(cfg: &Cfg) -> PathBuf {
    let r = envs("ATLAS_ROOT", "");
    if !r.is_empty() {
        return PathBuf::from(r);
    }
    cfg.root.clone()
}
fn data_dir(cfg: &Cfg) -> PathBuf {
    let d = envs("ATLAS_DATA_DIR", "");
    if !d.is_empty() {
        return PathBuf::from(d);
    }
    root(cfg).join("data")
}
fn env_file(cfg: &Cfg) -> PathBuf {
    let e = envs("ATLAS_ENV_FILE", "");
    if !e.is_empty() {
        return PathBuf::from(e);
    }
    let d = envs("ATLAS_DATA_DIR", "");
    if !d.is_empty() {
        return PathBuf::from(d).join(".env");
    }
    root(cfg).join(".env")
}
fn home_dir() -> String {
    envs("HOME", "/root")
}
fn expand_home(p: &str) -> PathBuf {
    if p == "~" {
        PathBuf::from(home_dir())
    } else if let Some(rest) = p.strip_prefix("~/") {
        PathBuf::from(home_dir()).join(rest)
    } else {
        PathBuf::from(p)
    }
}

/// Stable per-admin owner key (admin.owner_key), with the legacy
/// HMAC(password_hash, "chat-owner:{username}") backfill Python does.
fn owner_key(cfg: &Cfg) -> String {
    let x = conn(cfg);
    let row = x
        .query_row(
            "SELECT username,password_hash,COALESCE(owner_key,'') FROM admin WHERE id=1",
            [],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, String>(2)?)),
        )
        .optional()
        .ok()
        .flatten();
    let Some((username, pw_hash, stored)) = row else { return String::new() };
    let stored = stored.trim().to_string();
    if !stored.is_empty() {
        return stored;
    }
    if pw_hash.is_empty() {
        return String::new();
    }
    let legacy = hmac_sha256_hex(pw_hash.as_bytes(), format!("chat-owner:{username}").as_bytes());
    let _ = x.execute(
        "UPDATE admin SET owner_key=? WHERE id=1 AND COALESCE(owner_key,'')=''",
        params![legacy],
    );
    // Re-read: a concurrent writer may have won.
    x.query_row("SELECT COALESCE(owner_key,'') FROM admin WHERE id=1", [], |r| {
        r.get::<_, String>(0)
    })
    .unwrap_or(legacy)
}
fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String {
    let mut k = if key.len() > 64 {
        Sha256::digest(key).to_vec()
    } else {
        key.to_vec()
    };
    k.resize(64, 0);
    let ipad: Vec<u8> = k.iter().map(|b| b ^ 0x36).collect();
    let opad: Vec<u8> = k.iter().map(|b| b ^ 0x5c).collect();
    let inner = Sha256::digest([ipad.as_slice(), msg].concat());
    let outer = Sha256::digest([opad.as_slice(), inner.as_slice()].concat());
    outer.iter().map(|b| format!("{b:02x}")).collect()
}

/// DB-backed fixed-window rate limit, same bucket key as deps.rate_limit.
fn rate_limit(cfg: &Cfg, ip: &str, route: &str, limit: i64, window: i64) -> Result<(), Response> {
    let ts = now();
    let ws = ts - ts.rem_euclid(window);
    let key = format!("rl:{ip}:{route}:{limit}:{window}");
    let x = conn(cfg);
    let _ = x.execute_batch(
        "CREATE TABLE IF NOT EXISTS rate_limit(key TEXT NOT NULL,window_start INTEGER NOT NULL,count INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(key,window_start));",
    );
    let _ = x.execute(
        "INSERT INTO rate_limit(key,window_start,count) VALUES(?,?,1) ON CONFLICT(key,window_start) DO UPDATE SET count=count+1",
        params![key, ws],
    );
    let count: i64 = x
        .query_row(
            "SELECT count FROM rate_limit WHERE key=? AND window_start=?",
            params![key, ws],
            |r| r.get(0),
        )
        .unwrap_or(1);
    if count > limit {
        let mut r = err(429, "Rate limit exceeded. Try again later.");
        let retry = (ws + window - ts).max(1);
        r.headers_mut().insert(header::RETRY_AFTER, retry.to_string().parse().unwrap());
        r.headers_mut().insert("x-ratelimit-limit", limit.to_string().parse().unwrap());
        r.headers_mut().insert("x-ratelimit-remaining", "0".parse().unwrap());
        return Err(r);
    }
    Ok(())
}

/// Session (+CSRF) + rate limit, mirroring deps.require_session /
/// require_csrf / rate_limit call order in the Python routers.
/// Returns (client_ip, owner).
fn auth(
    app: &App,
    h: &HeaderMap,
    ci: ConnectInfo<SocketAddr>,
    csrf: bool,
    limit: i64,
    window: i64,
    route: &str,
) -> Result<(String, String), Response> {
    let ip = client_ip(h, &peer(ci));
    require(app, h, &ip)?;
    if csrf {
        require_csrf(app, h)?;
    }
    rate_limit(&app.cfg, &ip, route, limit, window)?;
    Ok((ip, owner_key(&app.cfg)))
}

fn jbody(b: &Bytes) -> Result<Value, Response> {
    if b.is_empty() {
        return Ok(json!({}));
    }
    serde_json::from_slice::<Value>(b).map_err(|_| err(422, "Invalid JSON body"))
}
fn s(v: &Value, k: &str) -> String {
    v.get(k).and_then(|x| x.as_str()).unwrap_or("").to_string()
}
fn ok_json(v: Value) -> Response {
    Json(v).into_response()
}
async fn blocking<F>(f: F) -> Response
where
    F: FnOnce() -> Response + Send + 'static,
{
    tokio::task::spawn_blocking(f).await.unwrap_or_else(|_| err(500, "Internal error"))
}

fn atomic_write(path: &FsPath, text: &str, mode: u32) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let parent = path.parent().map(|p| p.to_path_buf()).unwrap_or_else(|| PathBuf::from("."));
    let tmp = parent.join(format!(".{}.{}.tmp", path.file_name().unwrap_or_default().to_string_lossy(), uid()));
    {
        let mut f = std::fs::File::create(&tmp)?;
        f.set_permissions(std::fs::Permissions::from_mode(mode))?;
        f.write_all(text.as_bytes())?;
        f.sync_all()?;
    }
    std::fs::rename(&tmp, path)?;
    let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode));
    Ok(())
}

#[allow(dead_code)]
struct CmdOut {
    rc: i32,
    out: Vec<u8>,
    err: Vec<u8>,
    truncated: bool,
}
/// Run argv (no shell), capped output, hard timeout. Mirrors the
/// bounded-subprocess posture of git_service/system_service.
fn run_cmd(argv: &[String], cwd: Option<&FsPath>, timeout_s: u64, cap: usize, extra_env: &[(&str, &str)]) -> Result<CmdOut, String> {
    if argv.is_empty() {
        return Err("empty command".into());
    }
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]).stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    if let Some(d) = cwd {
        cmd.current_dir(d);
    }
    for (k, v) in extra_env {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            format!("{} is not installed on this machine", argv[0])
        } else {
            format!("could not run {}: {e}", argv[0])
        }
    })?;
    let truncated = Arc::new(AtomicBool::new(false));
    let drain = |pipe: Option<Box<dyn Read + Send>>, cap: usize, flag: Arc<AtomicBool>| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(mut p) = pipe {
                let mut chunk = [0u8; 65536];
                loop {
                    match p.read(&mut chunk) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            let room = cap.saturating_sub(buf.len());
                            if room > 0 {
                                buf.extend_from_slice(&chunk[..n.min(room)]);
                            }
                            if n > room {
                                flag.store(true, Ordering::SeqCst);
                                // Keep draining so the child cannot block
                                // on a full pipe; output stays capped.
                            }
                        }
                    }
                }
            }
            buf
        })
    };
    let out_pipe = child.stdout.take().map(|p| Box::new(p) as Box<dyn Read + Send>);
    let err_pipe = child.stderr.take().map(|p| Box::new(p) as Box<dyn Read + Send>);
    let t_out = drain(out_pipe, cap, truncated.clone());
    let t_err = drain(err_pipe, 64_000, truncated.clone());
    let deadline = Instant::now() + Duration::from_secs(timeout_s);
    let rc = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status.code().unwrap_or(1),
            Ok(None) => {
                if Instant::now() > deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!("{} timed out after {timeout_s}s", argv[0]));
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => return Err(format!("could not wait for {}: {e}", argv[0])),
        }
    };
    Ok(CmdOut {
        rc,
        out: t_out.join().unwrap_or_default(),
        err: t_err.join().unwrap_or_default(),
        truncated: truncated.load(Ordering::SeqCst),
    })
}
fn tail_text(raw: &[u8], limit: usize) -> String {
    let s = String::from_utf8_lossy(raw).trim().to_string();
    if s.chars().count() > limit {
        s.chars().skip(s.chars().count() - limit).collect()
    } else {
        s
    }
}

fn venv_python(cfg: &Cfg) -> String {
    let p = root(cfg).join(".venv/bin/python");
    if p.exists() {
        p.to_string_lossy().into_owned()
    } else {
        "python3".into()
    }
}
/// Run a Python helper script; it must print one JSON object on the last
/// stdout line. {"__status":N,"__error":"..."} maps to an HTTP error.
fn py_json(cfg: &Cfg, script: &str, args: &[String], timeout_s: u64) -> Result<Value, Response> {
    let mut argv = vec![venv_python(cfg), "-c".into(), script.into()];
    argv.extend(args.iter().cloned());
    let r = root(cfg);
    let out = run_cmd(&argv, Some(&r), timeout_s, 4_000_000, &[("PYTHONUNBUFFERED", "1"), ("NO_COLOR", "1")])
        .map_err(|e| err(502, &e))?;
    let text = String::from_utf8_lossy(&out.out);
    let last = text.lines().rev().find(|l| !l.trim().is_empty()).unwrap_or("");
    let parsed: Value = serde_json::from_str(last).unwrap_or_else(|_| {
        json!({"__status": 502, "__error": tail_text(&out.err, 500)})
    });
    if let Some(status) = parsed.get("__status").and_then(|v| v.as_u64()) {
        let detail = parsed.get("__error").and_then(|v| v.as_str()).unwrap_or("python helper failed");
        return Err(err(status as u16, detail));
    }
    if out.rc != 0 && parsed.as_object().map(|o| o.is_empty()).unwrap_or(true) {
        return Err(err(502, &tail_text(&out.err, 500)));
    }
    Ok(parsed)
}

// ---------------------------------------------------------------------------
// Room (routers/room.py + services/room/store.py, digest.py, service.py)
// Auth model: session on every route, CSRF on every mutation
// (_read/_write in the Python router), owner-scoped rows.
// ---------------------------------------------------------------------------

const ROOM_AGENTS: [&str; 3] = ["hermes", "claude", "codex"];
const PERMISSION_MODES: [&str; 3] = ["ask", "approve_for_me", "full"];

pub(crate) fn room_schema(cfg: &Cfg) {
    let x = conn(cfg);
    let _ = x.execute_batch(
        r#"
CREATE TABLE IF NOT EXISTS room (id TEXT PRIMARY KEY, owner TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', cwd TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active', permission_modes TEXT NOT NULL DEFAULT '{}', budgets TEXT NOT NULL DEFAULT '{}', plan TEXT NOT NULL DEFAULT '[]', pinned_decisions TEXT NOT NULL DEFAULT '[]', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, archived_at INTEGER);
CREATE INDEX IF NOT EXISTS idx_room_owner ON room(owner, updated_at DESC);
CREATE TABLE IF NOT EXISTS room_member (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, agent TEXT NOT NULL, chat_session_id TEXT NOT NULL DEFAULT '', role TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'idle', model TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, UNIQUE(room_id, agent));
CREATE TABLE IF NOT EXISTS room_message (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, seq INTEGER NOT NULL, author TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'text', body TEXT NOT NULL DEFAULT '', mentions TEXT NOT NULL DEFAULT '[]', task_id TEXT NOT NULL DEFAULT '', reply_to TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '', turn_id TEXT NOT NULL DEFAULT '', idempotency_key TEXT NOT NULL DEFAULT '', content_hash TEXT NOT NULL DEFAULT '', ts INTEGER NOT NULL, UNIQUE(room_id, seq));
CREATE INDEX IF NOT EXISTS idx_room_message_room ON room_message(room_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_message_idem ON room_message(room_id, idempotency_key) WHERE idempotency_key != '';
CREATE TABLE IF NOT EXISTS room_task (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, chain_id TEXT NOT NULL DEFAULT '', parent_task_id TEXT NOT NULL DEFAULT '', type TEXT NOT NULL DEFAULT 'implement', from_agent TEXT NOT NULL DEFAULT '', to_agent TEXT NOT NULL DEFAULT '', intent TEXT NOT NULL DEFAULT '', objective TEXT NOT NULL DEFAULT '', envelope TEXT NOT NULL DEFAULT '{}', state TEXT NOT NULL DEFAULT 'proposed', state_version INTEGER NOT NULL DEFAULT 0, cycle INTEGER NOT NULL DEFAULT 0, idempotency_key TEXT NOT NULL DEFAULT '', blocker TEXT NOT NULL DEFAULT '{}', result TEXT NOT NULL DEFAULT '{}', verdict TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, state_changed_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_room_task_room ON room_task(room_id, state);
CREATE TABLE IF NOT EXISTS room_event (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, agent TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '', session_id TEXT NOT NULL DEFAULT '', turn_id TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', text TEXT NOT NULL DEFAULT '', meta TEXT NOT NULL DEFAULT '{}', seq INTEGER NOT NULL, ts INTEGER NOT NULL, UNIQUE(room_id, seq));
CREATE TABLE IF NOT EXISTS room_ledger (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, chain_id TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '', agent TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, tokens_in INTEGER NOT NULL DEFAULT 0, tokens_out INTEGER NOT NULL DEFAULT 0, tool_calls INTEGER NOT NULL DEFAULT 0, harness_turns INTEGER NOT NULL DEFAULT 0, wall_clock_ms INTEGER NOT NULL DEFAULT 0, model TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL DEFAULT '', meta TEXT NOT NULL DEFAULT '{}', ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_room_ledger_room ON room_ledger(room_id, ts);
CREATE TABLE IF NOT EXISTS room_checkpoint (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, task_id TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'git', diff_stats TEXT NOT NULL DEFAULT '{}', summary TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL DEFAULT '', rollback_state TEXT NOT NULL DEFAULT 'available', created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS room_digest (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, version INTEGER NOT NULL, source_seq INTEGER NOT NULL DEFAULT 0, content TEXT NOT NULL DEFAULT '', data TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL, UNIQUE(room_id, version));
CREATE TABLE IF NOT EXISTS room_chain (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_approval (id TEXT PRIMARY KEY, room_id TEXT NOT NULL, data TEXT NOT NULL, decision TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS room_idempotency (key TEXT PRIMARY KEY);
CREATE TRIGGER IF NOT EXISTS trg_room_cascade AFTER DELETE ON room BEGIN
  DELETE FROM room_member WHERE room_id = OLD.id;
  DELETE FROM room_message WHERE room_id = OLD.id;
  DELETE FROM room_task WHERE room_id = OLD.id;
  DELETE FROM room_event WHERE room_id = OLD.id;
  DELETE FROM room_ledger WHERE room_id = OLD.id;
  DELETE FROM room_checkpoint WHERE room_id = OLD.id;
  DELETE FROM room_digest WHERE room_id = OLD.id;
END;
"#,
    );
    // service.py adds room_message.meta for dispatcher records.
    let has_meta: i64 = x
        .query_row("SELECT COUNT(*) FROM pragma_table_info('room_message') WHERE name='meta'", [], |r| r.get(0))
        .unwrap_or(0);
    if has_meta == 0 {
        let _ = x.execute_batch("ALTER TABLE room_message ADD COLUMN meta TEXT DEFAULT '{}'");
    }
}

pub(crate) fn parse_json_or(v: &Value, fallback: Value) -> Value {
    match v {
        Value::String(t) => serde_json::from_str(t).unwrap_or(fallback),
        Value::Null => fallback,
        other => other.clone(),
    }
}
fn default_budgets() -> Map<String, Value> {
    json!({"coordination_soft":12,"coordination_hard":20,"max_review_cycles":3,"token_warn":0})
        .as_object().unwrap().clone()
}
fn room_dict(mut r: Value) -> Value {
    if let Some(o) = r.as_object_mut() {
        o.remove("owner");
        let modes = parse_json_or(&o.get("permission_modes").cloned().unwrap_or(Value::Null), json!({}));
        o.insert("permission_modes".into(), modes);
        let mut budgets = default_budgets();
        if let Value::Object(b) = parse_json_or(&o.get("budgets").cloned().unwrap_or(Value::Null), json!({})) {
            for (k, v) in b {
                budgets.insert(k, v);
            }
        }
        o.insert("budgets".into(), Value::Object(budgets));
        for k in ["plan", "pinned_decisions"] {
            let v = parse_json_or(&o.get(k).cloned().unwrap_or(Value::Null), json!([]));
            o.insert(k.into(), v);
        }
    }
    r
}
fn esc(v: &str) -> String {
    v.replace('\'', "''")
}
fn get_room_row(cfg: &Cfg, owner: &str, room_id: &str) -> Option<Value> {
    room_schema(cfg);
    if owner.is_empty() {
        return None;
    }
    rows_json(cfg, &format!("SELECT * FROM room WHERE id='{}' AND owner='{}'", esc(room_id), esc(owner)))
        .into_iter().next().map(room_dict)
}
fn require_room(cfg: &Cfg, owner: &str, room_id: &str) -> Result<Value, Response> {
    get_room_row(cfg, owner, room_id).ok_or_else(|| err(404, "Room not found"))
}
pub(crate) fn members_of(cfg: &Cfg, room_id: &str) -> Vec<Value> {
    rows_json(cfg, &format!(
        "SELECT * FROM room_member WHERE room_id='{}' ORDER BY created_at, agent", esc(room_id)))
}
fn tasks_of(cfg: &Cfg, room_id: &str) -> Vec<Value> {
    rows_json(cfg, &format!(
        "SELECT * FROM room_task WHERE room_id='{}' ORDER BY created_at ASC, rowid ASC", esc(room_id)))
        .into_iter().map(task_dict).collect()
}
fn board_column(state: &str) -> &'static str {
    match state {
        "proposed" | "assigned" | "accepted" | "rejected" => "Pending",
        "in_progress" => "In progress",
        "done" | "verifying" => "Awaiting review",
        "blocked" => "Blocked",
        "approved" => "Completed",
        _ => "Failed",
    }
}
pub(crate) fn task_dict(mut t: Value) -> Value {
    if let Some(o) = t.as_object_mut() {
        for k in ["envelope", "blocker", "result", "verdict"] {
            let v = parse_json_or(&o.get(k).cloned().unwrap_or(Value::Null), json!({}));
            o.insert(k.into(), v);
        }
        let state = o.get("state").and_then(|v| v.as_str()).unwrap_or("").to_string();
        o.insert("board_column".into(), json!(board_column(&state)));
    }
    t
}
/// Board with the enrichment store.board() adds (elapsed, burn, checkpoint).
fn board_of(cfg: &Cfg, room_id: &str) -> (Vec<Value>, Map<String, Value>) {
    let cols = ["Pending", "In progress", "Awaiting review", "Blocked", "Completed", "Failed"];
    let mut board: Map<String, Value> = cols.iter().map(|c| (c.to_string(), json!([]))).collect();
    let tasks = tasks_of(cfg, room_id);
    if tasks.is_empty() {
        return (tasks, board);
    }
    let burn = rows_json(cfg, &format!(
        "SELECT task_id, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, SUM(tool_calls) AS tool_calls, SUM(harness_turns) AS harness_turns FROM room_ledger WHERE room_id='{}' AND task_id != '' GROUP BY task_id",
        esc(room_id)));
    let burn_map: HashMap<String, Value> = burn.into_iter()
        .filter_map(|b| b.get("task_id").and_then(|v| v.as_str()).map(|k| (k.to_string(), b.clone())))
        .collect();
    let cps = rows_json(cfg, &format!(
        "SELECT * FROM room_checkpoint WHERE room_id='{}' ORDER BY created_at ASC, rowid ASC", esc(room_id)));
    let mut cp_map: HashMap<String, Value> = HashMap::new();
    for cp in cps {
        if let Some(tid) = cp.get("task_id").and_then(|v| v.as_str()) {
            if !tid.is_empty() {
                cp_map.insert(tid.to_string(), cp);
            }
        }
    }
    let ts = now();
    let mut enriched = Vec::new();
    for mut t in tasks {
        let id = t.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let state = t.get("state").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let created = t.get("created_at").and_then(|v| v.as_i64()).unwrap_or(ts);
        let changed = t.get("state_changed_at").and_then(|v| v.as_i64()).unwrap_or(created);
        let terminal = matches!(state.as_str(), "approved" | "cancelled" | "failed" | "timed_out");
        let b = burn_map.get(&id);
        if let Some(o) = t.as_object_mut() {
            o.insert("elapsed_s".into(), json!(((if terminal { changed } else { ts }) - created).max(0)));
            for k in ["tokens_in", "tokens_out", "tool_calls", "harness_turns"] {
                o.insert(k.into(), json!(b.and_then(|x| x.get(k)).and_then(|v| v.as_i64()).unwrap_or(0)));
            }
            let cp = cp_map.get(&id);
            o.insert("checkpoint_id".into(), json!(cp.and_then(|c| c.get("id")).cloned().unwrap_or(json!(""))));
            o.insert("checkpoint_ref".into(), json!(cp.and_then(|c| c.get("ref")).cloned().unwrap_or(json!(""))));
            o.insert("muted".into(), json!(state == "cancelled"));
        }
        let col = board_column(&state).to_string();
        if let Some(Value::Array(a)) = board.get_mut(&col) {
            a.push(t.clone());
        }
        enriched.push(t);
    }
    (enriched, board)
}
fn ledger_aggregate(cfg: &Cfg, room_id: &str) -> Value {
    let sums = "COUNT(*) AS rows, SUM(kind='coordination_step') AS coordination_steps, SUM(kind='activation') AS activations, SUM(harness_turns) AS harness_turns, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, SUM(tool_calls) AS tool_calls, SUM(wall_clock_ms) AS wall_clock_ms";
    let total = rows_json(cfg, &format!("SELECT {sums} FROM room_ledger WHERE room_id='{}'", esc(room_id)))
        .into_iter().next().unwrap_or(json!({}));
    let mut out = Map::new();
    for k in ["rows", "coordination_steps", "activations", "harness_turns", "tokens_in", "tokens_out", "tool_calls", "wall_clock_ms"] {
        out.insert(k.into(), json!(total.get(k).and_then(|v| v.as_i64()).unwrap_or(0)));
    }
    let ti = out["tokens_in"].as_i64().unwrap_or(0);
    let to = out["tokens_out"].as_i64().unwrap_or(0);
    out.insert("tokens_total".into(), json!(ti + to));
    let mut by_agent = Map::new();
    for r in rows_json(cfg, &format!("SELECT agent, {sums} FROM room_ledger WHERE room_id='{}' GROUP BY agent", esc(room_id))) {
        let agent = r.get("agent").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let mut m = Map::new();
        for k in ["rows", "coordination_steps", "activations", "harness_turns", "tokens_in", "tokens_out", "tool_calls", "wall_clock_ms"] {
            m.insert(k.into(), json!(r.get(k).and_then(|v| v.as_i64()).unwrap_or(0)));
        }
        let a = m["tokens_in"].as_i64().unwrap_or(0) + m["tokens_out"].as_i64().unwrap_or(0);
        m.insert("tokens_total".into(), json!(a));
        by_agent.insert(agent, Value::Object(m));
    }
    out.insert("by_agent".into(), Value::Object(by_agent));
    Value::Object(out)
}
fn append_room_message(cfg: &Cfg, room_id: &str, author: &str, kind: &str, body: &str, mentions: &[String], reply_to: &str, task_id: &str) -> Value {
    room_schema(cfg);
    let x = conn(cfg);
    let ts = now();
    let seq: i64 = x.query_row(
        "SELECT COALESCE(MAX(seq),0) FROM room_message WHERE room_id=?", params![room_id], |r| r.get(0),
    ).unwrap_or(0) + 1;
    let mid = hex_id();
    let hash = {
        let d = Sha256::digest(format!("{author}\0{kind}\0{task_id}\0{body}").as_bytes());
        d.iter().map(|b| format!("{b:02x}")).collect::<String>()
    };
    let mentions_json = json!(mentions.iter().filter(|m| ["dominic", "hermes", "claude", "codex", "system"].contains(&m.as_str())).take(8).collect::<Vec<_>>()).to_string();
    let _ = x.execute(
        "INSERT INTO room_message(id,room_id,seq,author,kind,body,mentions,task_id,reply_to,session_id,turn_id,idempotency_key,content_hash,ts) VALUES(?,?,?,?,?,?,?,?,?,'','','',?,?)",
        params![mid, room_id, seq, author, kind, &body[..body.len().min(1_000_000)], mentions_json, task_id, reply_to, hash, ts],
    );
    let _ = x.execute("UPDATE room SET updated_at=? WHERE id=?", params![ts, room_id]);
    rows_json(cfg, &format!("SELECT * FROM room_message WHERE id='{}'", esc(&mid)))
        .into_iter().next().map(message_dict).unwrap_or(json!({"id": mid, "seq": seq}))
}
/// Dispatcher message append (service.PersistentRoomStore.append_message):
/// kind mapping card->system_note / tool->tool_group, meta JSON persisted,
/// chain id in turn_id. Char-safe body cap.
pub(crate) fn append_room_message_meta(cfg: &Cfg, room_id: &str, author: &str, kind: &str, body: &str, task_id: &str, chain_id: &str, meta: &Value) -> Value {
    room_schema(cfg);
    let kind = match kind {
        "card" => "system_note",
        "tool" => "tool_group",
        "text" | "delegation" | "plan" | "tool_group" | "approval" | "result" | "status" | "system_note" => kind,
        _ => "system_note",
    };
    let mentions: Vec<String> = meta.get("mentions").and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect())
        .unwrap_or_default();
    let mentions_json = json!(mentions.iter().filter(|m| ["dominic", "hermes", "claude", "codex", "system"].contains(&m.as_str())).take(8).collect::<Vec<_>>()).to_string();
    let reply_to = meta.get("reply_to").and_then(|v| v.as_str()).unwrap_or("");
    let body: String = body.chars().take(1_000_000).collect();
    let x = conn(cfg);
    let ts = now();
    let seq: i64 = x.query_row(
        "SELECT COALESCE(MAX(seq),0) FROM room_message WHERE room_id=?", params![room_id], |r| r.get(0),
    ).unwrap_or(0) + 1;
    let mid = hex_id();
    let hash = {
        let d = Sha256::digest(format!("{author}\0{kind}\0{task_id}\0{body}").as_bytes());
        d.iter().map(|b| format!("{b:02x}")).collect::<String>()
    };
    let _ = x.execute(
        "INSERT INTO room_message(id,room_id,seq,author,kind,body,mentions,task_id,reply_to,session_id,turn_id,idempotency_key,content_hash,ts,meta) VALUES(?,?,?,?,?,?,?,?,?,'',?,'',?,?,?)",
        params![mid, room_id, seq, author, kind, body, mentions_json, task_id, reply_to, chain_id, hash, ts, meta.to_string()],
    );
    let _ = x.execute("UPDATE room SET updated_at=? WHERE id=?", params![ts, room_id]);
    rows_json(cfg, &format!("SELECT * FROM room_message WHERE id='{}'", esc(&mid)))
        .into_iter().next().map(message_dict).unwrap_or(json!({"id": mid, "seq": seq}))
}
fn message_dict(mut m: Value) -> Value {
    if let Some(o) = m.as_object_mut() {
        let mentions = parse_json_or(&o.get("mentions").cloned().unwrap_or(Value::Null), json!([]));
        o.insert("mentions".into(), mentions);
        if o.contains_key("meta") {
            let meta = parse_json_or(&o.get("meta").cloned().unwrap_or(Value::Null), json!({}));
            o.insert("meta".into(), meta);
        }
    }
    m
}
fn checkpoint_dict(mut c: Value) -> Value {
    if let Some(o) = c.as_object_mut() {
        let stats = parse_json_or(&o.get("diff_stats").cloned().unwrap_or(Value::Null), json!({}));
        o.insert("diff_stats".into(), stats);
    }
    c
}
pub(crate) fn checkpoints_of(cfg: &Cfg, room_id: &str) -> Vec<Value> {
    rows_json(cfg, &format!(
        "SELECT * FROM room_checkpoint WHERE room_id='{}' ORDER BY created_at ASC, rowid ASC", esc(room_id)))
        .into_iter().map(checkpoint_dict).collect()
}
fn check_modes(modes: &Value) -> Result<(), Response> {
    if let Some(obj) = modes.as_object() {
        for (agent, mode) in obj {
            let mode = mode.as_str().unwrap_or("");
            if !ROOM_AGENTS.contains(&agent.as_str()) {
                return Err(err(400, &format!("Unknown agent: {agent}")));
            }
            if !PERMISSION_MODES.contains(&mode) {
                return Err(err(400, &format!("Unknown permission mode: {mode}")));
            }
            if agent == "codex" && mode == "full" {
                return Err(err(400, "Codex is read-only in the room; full access is not available"));
            }
        }
    }
    Ok(())
}
fn clean_modes(modes: &Value) -> Map<String, Value> {
    // store._clean_permission_modes: keep known agents, normalise mode
    // (legacy aliases collapse; unknown -> approve_for_me).
    let mut out = Map::new();
    if let Some(obj) = modes.as_object() {
        for (agent, mode) in obj {
            if ROOM_AGENTS.contains(&agent.as_str()) {
                let m = mode.as_str().unwrap_or("").trim().to_lowercase();
                if !m.is_empty() {
                    let norm = if PERMISSION_MODES.contains(&m.as_str()) { m } else { "approve_for_me".into() };
                    out.insert(agent.clone(), json!(norm));
                }
            }
        }
    }
    out
}
fn broad_folder_reason(path: &str) -> String {
    let raw = path.trim();
    if raw.is_empty() {
        return String::new();
    }
    let p = expand_home(raw);
    let resolved = p.canonicalize().unwrap_or(p);
    if resolved.parent().is_none() {
        return "Rooms cannot open in the filesystem root — the room snapshots its folder for review. Pick a project folder.".into();
    }
    let home = PathBuf::from(home_dir());
    let home = home.canonicalize().unwrap_or(home);
    if resolved == home {
        return "Rooms cannot open in your home folder — the room snapshots its folder for review, which would copy everything. Pick a project folder inside home.".into();
    }
    if resolved.components().count() <= 2 && resolved != FsPath::new("/tmp") {
        return format!("Rooms cannot open in {} — too broad to snapshot safely. Pick a project folder.", resolved.display());
    }
    String::new()
}
/// @mention grammar (§2.4): fenced/inline code and blockquotes never route.
fn parse_mentions(content: &str) -> (Vec<String>, Vec<String>, Vec<String>) {
    let mut text = String::new();
    let mut in_fence = false;
    for line in content.lines() {
        let t = line.trim_start();
        if t.starts_with("```") || t.starts_with("~~~") {
            in_fence = !in_fence;
            text.push('\n');
            continue;
        }
        if in_fence || t.starts_with('>') {
            text.push('\n');
            continue;
        }
        // Strip inline code spans.
        let mut out = String::new();
        let mut in_code = false;
        for ch in line.chars() {
            if ch == '`' {
                in_code = !in_code;
                out.push(' ');
            } else if in_code {
                out.push(' ');
            } else {
                out.push(ch);
            }
        }
        text.push_str(&out);
        text.push('\n');
    }
    let chars: Vec<char> = text.chars().collect();
    let mut mentions: Vec<String> = Vec::new();
    let mut unknown: Vec<String> = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '@'
            && (i == 0 || !(chars[i - 1].is_alphanumeric() || chars[i - 1] == '_' || chars[i - 1] == '@'))
            && i + 1 < chars.len()
            && chars[i + 1].is_ascii_alphabetic()
        {
            let mut j = i + 1;
            let mut name = String::new();
            while j < chars.len() && (chars[j].is_ascii_alphanumeric() || chars[j] == '_' || chars[j] == '-') {
                name.push(chars[j]);
                j += 1;
            }
            let name = name.to_lowercase();
            if ROOM_AGENTS.contains(&name.as_str()) || name == "all" {
                if !mentions.contains(&name) {
                    mentions.push(name);
                }
            } else if !unknown.contains(&name) {
                unknown.push(name);
            }
            i = j;
        } else {
            i += 1;
        }
    }
    let mut routed: Vec<String> = Vec::new();
    for name in &mentions {
        if name == "all" {
            for a in ROOM_AGENTS {
                if !routed.contains(&a.to_string()) {
                    routed.push(a.into());
                }
            }
        } else if !routed.contains(name) {
            routed.push(name.clone());
        }
    }
    if routed.is_empty() {
        routed = vec!["hermes".into()];
    }
    (mentions, unknown, routed)
}
fn check_agent(agent: Option<&str>, required: bool) -> Result<Option<String>, Response> {
    match agent {
        None | Some("") => {
            if required {
                Err(err(400, "agent is required"))
            } else {
                Ok(None)
            }
        }
        Some(a) => {
            let a = a.to_lowercase();
            if ROOM_AGENTS.contains(&a.as_str()) {
                Ok(Some(a))
            } else {
                Err(err(400, &format!("Unknown agent: {a}")))
            }
        }
    }
}
fn room_snapshot(cfg: &Cfg, owner: &str, room_id: &str) -> Result<Value, Response> {
    let room = require_room(cfg, owner, room_id)?;
    let members = crate::room_dispatch::merge_live_members(cfg, room_id, members_of(cfg, room_id));
    let agg = ledger_aggregate(cfg, room_id);
    let budgets = room.get("budgets").cloned().unwrap_or(json!({}));
    let (_, board) = board_of(cfg, room_id);
    let key = |c: &str| match c {
        "Pending" => "pending", "In progress" => "in_progress",
        "Awaiting review" => "awaiting_review", "Blocked" => "blocked",
        "Completed" => "completed", _ => "failed",
    };
    let mut counts = Map::new();
    let mut cycles = 0i64;
    for (col, tasks) in &board {
        let arr = tasks.as_array().cloned().unwrap_or_default();
        counts.insert(key(col).into(), json!(arr.len()));
        for t in &arr {
            cycles = cycles.max(t.get("cycle").and_then(|v| v.as_i64()).unwrap_or(0));
        }
    }
    Ok(json!({
        "room": room,
        "members": members,
        "budget": {
            "steps": agg["coordination_steps"],
            "soft_steps": budgets.get("coordination_soft").cloned().unwrap_or(json!(12)),
            "hard_steps": budgets.get("coordination_hard").cloned().unwrap_or(json!(20)),
            "activations": agg["activations"],
            "harness_turns": agg["harness_turns"],
            "tokens": agg["tokens_total"],
            "tokens_in": agg["tokens_in"],
            "tokens_out": agg["tokens_out"],
            "cycles": cycles,
            "max_cycles": budgets.get("max_review_cycles").cloned().unwrap_or(json!(3)),
            "by_agent": agg["by_agent"],
        },
        "counts": counts,
    }))
}

async fn room_list(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, Query(q): Query<HashMap<String, String>>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms") { Ok(v) => v, Err(r) => return r };
    room_schema(&app.cfg);
    let query = q.get("q").cloned().unwrap_or_default();
    if query.len() > 512 {
        return err(400, "query too long");
    }
    let archived = matches!(q.get("archived").map(|v| v.as_str()), Some("true") | Some("1"));
    let limit = q.get("limit").and_then(|v| v.parse::<i64>().ok()).unwrap_or(50).clamp(1, 200) as usize;
    let offset = q.get("offset").and_then(|v| v.parse::<i64>().ok()).unwrap_or(0).max(0) as usize;
    let rooms = list_rooms_impl(&app.cfg, &owner, &query, archived);
    let total = rooms.len();
    let page: Vec<Value> = rooms.into_iter().skip(offset).take(limit).collect();
    ok_json(json!({"rooms": page, "total": total}))
}
pub(crate) fn list_rooms_pub(cfg: &Cfg, owner: &str) -> Vec<Value> {
    list_rooms_impl(cfg, owner, "", false)
}
pub(crate) async fn post_human_pub(cfg: &Cfg, owner: &str, room_id: &str,
                             content: &str, mentions: &[String])
    -> Result<Value, String> {
    let room = match get_room_row(cfg, owner, room_id) { Some(v) => v, None => return Err("Room not found".into()) };
    Ok(post_human(cfg, &room, content, mentions, &[], mentions, "").await)
}
pub(crate) fn harness_apply_start(cfg: &Cfg, harness: &str,
                                  install_missing: bool)
    -> Result<Value, String> {
    // harness_service.start_install shape, shared install_state.
    {
        let mut state = install_state().lock().unwrap();
        if state.get("running").and_then(|v| v.as_bool()).unwrap_or(false) {
            let running = state.get("harness").and_then(|v| v.as_str())
                .unwrap_or("").to_string();
            return Ok(json!({"ok": false,
                "error": format!("{running} is already running"),
                "state": state.clone()}));
        }
        *state = json!({"running": true, "harness": harness, "log": "",
            "ok": Value::Null, "started": now() as f64, "finished": 0.0});
    }
    let cfg2 = cfg.clone();
    let harness2 = harness.to_string();
    std::thread::spawn(move || {
        let res = py_json(&cfg2, PY_HARNESS,
            &[root(&cfg2).to_string_lossy().into_owned(), "apply".into(),
              harness2, if install_missing { "1".into() } else { "0".into() }],
            1800);
        let (ok, log) = match res {
            Ok(v) => (v.get("ok").and_then(|x| x.as_bool()).unwrap_or(false),
                      v.get("log").and_then(|x| x.as_str()).unwrap_or("").to_string()),
            Err(_) => (false, "install failed".to_string()),
        };
        let mut state = install_state().lock().unwrap();
        if let Some(o) = state.as_object_mut() {
            o.insert("running".into(), json!(false));
            o.insert("ok".into(), json!(ok));
            o.insert("log".into(), json!(log));
            o.insert("finished".into(), json!(now() as f64));
        }
    });
    audit(cfg, "harness_apply_started", "", "", harness);
    let state = install_state().lock().unwrap().clone();
    Ok(json!({"ok": true, "started": true, "harness": harness, "state": state}))
}
fn list_rooms_impl(cfg: &Cfg, owner: &str, query: &str, archived: bool) -> Vec<Value> {
    room_schema(cfg);
    let mut rooms: Vec<Value> = if query.trim().len() >= 2 {
        // store.search_rooms: title + message + task LIKE, snippet/match.
        let pat = format!("%{}%", query.trim().replace('\\', "\\\\").replace('%', "\\%").replace('_', "\\_"));
        let pat = esc(&pat);
        rows_json(cfg, &format!(
            "SELECT r.* FROM room r WHERE r.owner='{}' AND (LOWER(r.title) LIKE LOWER('{pat}') ESCAPE '\\' OR EXISTS (SELECT 1 FROM room_message m WHERE m.room_id=r.id AND LOWER(m.body) LIKE LOWER('{pat}') ESCAPE '\\') OR EXISTS (SELECT 1 FROM room_task t WHERE t.room_id=r.id AND (LOWER(t.intent) LIKE LOWER('{pat}') ESCAPE '\\' OR LOWER(t.objective) LIKE LOWER('{pat}') ESCAPE '\\'))) ORDER BY r.updated_at DESC",
            esc(owner)))
            .into_iter().map(|r| {
                let mut room = room_dict(r);
                let title = room.get("title").and_then(|v| v.as_str()).unwrap_or("").to_string();
                let title_hit = title.to_lowercase().contains(&query.trim().to_lowercase());
                if let Some(o) = room.as_object_mut() {
                    o.insert("match".into(), json!(if title_hit { "title" } else { "content" }));
                    o.insert("snippet".into(), json!(""));
                }
                room
            }).collect()
    } else if query.is_empty() {
        rows_json(cfg, &format!("SELECT * FROM room WHERE owner='{}' ORDER BY updated_at DESC", esc(owner)))
            .into_iter().map(room_dict).collect()
    } else {
        Vec::new()
    };
    rooms.retain(|r| (r.get("status").and_then(|v| v.as_str()) == Some("archived")) == archived);
    rooms
}
async fn room_search(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, Query(q): Query<HashMap<String, String>>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/search") { Ok(v) => v, Err(r) => return r };
    let query = q.get("q").cloned().unwrap_or_default();
    if query.len() > 512 {
        return err(400, "query too long");
    }
    let limit = q.get("limit").and_then(|v| v.parse::<i64>().ok()).unwrap_or(30).clamp(1, 100) as usize;
    let rooms = list_rooms_impl(&app.cfg, &owner, &query, false);
    let total = rooms.len();
    ok_json(json!({"rooms": rooms.into_iter().take(limit).collect::<Vec<_>>(), "total": total}))
}
async fn room_create(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 30, 60, "/api/room/rooms") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let modes = body.get("permission_modes").cloned().unwrap_or(json!({}));
    if let Err(r) = check_modes(&modes) {
        return r;
    }
    let cwd = s(&body, "cwd");
    let reason = broad_folder_reason(&cwd);
    if !reason.is_empty() {
        return err(400, &reason);
    }
    room_schema(&app.cfg);
    let title: String = s(&body, "title").trim().chars().take(300).collect();
    let cwd_t: String = cwd.chars().take(4096).collect();
    let mut budgets = default_budgets();
    if let Some(Value::Object(extra)) = body.get("budgets") {
        for (k, v) in extra {
            budgets.insert(k.clone(), v.clone());
        }
    }
    let rid = hex_id();
    let ts = now();
    let x = conn(&app.cfg);
    let _ = x.execute(
        "INSERT INTO room(id,owner,title,cwd,status,permission_modes,budgets,plan,pinned_decisions,created_at,updated_at) VALUES(?,?,?,?,'active',?,?,'[]','[]',?,?)",
        params![rid, owner, title, cwd_t, Value::Object(clean_modes(&modes)).to_string(), Value::Object(budgets).to_string(), ts, ts],
    );
    for (agent, role) in [("hermes", "Orchestrator"), ("claude", "Coder"), ("codex", "Reviewer")] {
        let _ = x.execute(
            "INSERT INTO room_member(id,room_id,agent,chat_session_id,role,status,model,created_at,updated_at) VALUES(?,?,?,'',?,'idle','',?,?) ON CONFLICT(room_id,agent) DO UPDATE SET role=excluded.role,updated_at=excluded.updated_at",
            params![hex_id(), rid, agent, role, ts, ts],
        );
    }
    audit(&app.cfg, "room_create", "", &ip, &format!("room={rid} cwd={cwd}"));
    let room = get_room_row(&app.cfg, &owner, &rid).unwrap_or(json!({"id": rid}));
    ok_json(json!({"room": room, "members": members_of(&app.cfg, &rid)}))
}
async fn room_get(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}") { Ok(v) => v, Err(r) => return r };
    match room_snapshot(&app.cfg, &owner, &room_id) {
        Ok(v) => ok_json(v),
        Err(r) => r,
    }
}
async fn room_patch(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    if let Some(modes) = body.get("permission_modes") {
        if !modes.is_null() {
            if let Err(r) = check_modes(modes) {
                return r;
            }
        }
    }
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let mut sets: Vec<String> = Vec::new();
    let mut vals: Vec<String> = Vec::new();
    for k in ["title", "cwd", "status"] {
        if let Some(v) = body.get(k).and_then(|v| v.as_str()) {
            if k == "cwd" && !v.is_empty() {
                let reason = broad_folder_reason(v);
                if !reason.is_empty() {
                    return err(400, &reason);
                }
            }
            if k == "status" && !["active", "paused", "archived"].contains(&v) {
                return err(400, &format!("invalid room status: '{v}'"));
            }
            let cap = if k == "title" { 300 } else { 4096 };
            sets.push(format!("{k}=?"));
            vals.push(v.chars().take(cap).collect());
        }
    }
    if let Some(modes) = body.get("permission_modes") {
        if !modes.is_null() {
            sets.push("permission_modes=?".into());
            vals.push(Value::Object(clean_modes(modes)).to_string());
        }
    }
    if let Some(extra) = body.get("budgets") {
        if !extra.is_null() {
            let mut budgets = default_budgets();
            if let Value::Object(m) = extra {
                for (k, v) in m {
                    budgets.insert(k.clone(), v.clone());
                }
            }
            sets.push("budgets=?".into());
            vals.push(Value::Object(budgets).to_string());
        }
    }
    if sets.is_empty() {
        return err(400, "nothing to update");
    }
    sets.push("updated_at=?".into());
    let x = conn(&app.cfg);
    let sql = format!("UPDATE room SET {} WHERE id=? AND owner=?", sets.join(","));
    let mut params_dyn: Vec<&dyn rusqlite::ToSql> = vals.iter().map(|v| v as &dyn rusqlite::ToSql).collect();
    let ts = now();
    params_dyn.push(&ts);
    params_dyn.push(&room_id);
    params_dyn.push(&owner);
    let _ = x.execute(&sql, params_dyn.as_slice());
    ok_json(json!({"room": get_room_row(&app.cfg, &owner, &room_id)}))
}
async fn room_delete(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 30, 60, "/api/room/rooms/{room_id}") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    // Store has no hard delete: DELETE archives and says so.
    archive_impl(&app.cfg, &owner, &room_id);
    audit(&app.cfg, "room_delete", "", &ip, &format!("room={room_id}"));
    ok_json(json!({"room": get_room_row(&app.cfg, &owner, &room_id), "ok": true, "deleted": false, "archived": true}))
}
fn archive_impl(cfg: &Cfg, owner: &str, room_id: &str) {
    let ts = now();
    let _ = conn(cfg).execute(
        "UPDATE room SET status='archived', archived_at=?, updated_at=? WHERE id=? AND owner=? AND status != 'archived'",
        params![ts, ts, room_id, owner],
    );
}
async fn room_archive(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/archive") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    archive_impl(&app.cfg, &owner, &room_id);
    ok_json(json!({"room": get_room_row(&app.cfg, &owner, &room_id)}))
}
async fn room_restore(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/restore") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let _ = conn(&app.cfg).execute(
        "UPDATE room SET status='active', archived_at=NULL, updated_at=? WHERE id=? AND owner=? AND status='archived'",
        params![now(), room_id, owner],
    );
    ok_json(json!({"room": get_room_row(&app.cfg, &owner, &room_id)}))
}
/// Persist + route a human message through the room dispatcher, which
/// wakes the routed agents (service.post_human_message shape).
async fn post_human(cfg: &Cfg, room: &Value, content: &str, mentions: &[String], unknown: &[String], routed: &[String], reply_to: &str) -> Value {
    crate::room_dispatch::human_message(cfg, room, content, mentions, unknown, routed, reply_to).await
}
async fn room_post_message(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/messages") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let content = s(&body, "content").trim().to_string();
    if content.is_empty() {
        return err(400, "message is empty");
    }
    if content.chars().count() > 100_000 {
        return err(422, "content too long");
    }
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    let (mut mentions, unknown, mut routed) = parse_mentions(&content);
    let reply_agent = match check_agent(body.get("reply_to_agent").and_then(|v| v.as_str()), false) {
        Ok(v) => v,
        Err(r) => return r,
    };
    if let Some(a) = reply_agent {
        if mentions.is_empty() {
            mentions = vec![a.clone()];
            routed = vec![a];
        }
    }
    let reply_to = body.get("reply_to").and_then(|v| v.as_str()).unwrap_or("");
    ok_json(post_human(&app.cfg, &room, &content, &mentions, &unknown, &routed, reply_to).await)
}
async fn room_timeline(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, Query(q): Query<HashMap<String, String>>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/timeline") { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let after = q.get("after_seq").and_then(|v| v.parse::<i64>().ok()).unwrap_or(0).max(0);
    let limit = q.get("limit").and_then(|v| v.parse::<i64>().ok()).unwrap_or(200).clamp(1, 500);
    // store.list_messages: cursor -> next page; no cursor -> latest page.
    let sql = if after > 0 {
        format!("SELECT * FROM room_message WHERE room_id='{}' AND seq>{after} ORDER BY seq ASC LIMIT {limit}", esc(&room_id))
    } else {
        format!("SELECT * FROM (SELECT * FROM room_message WHERE room_id='{}' ORDER BY seq DESC LIMIT {limit}) ORDER BY seq ASC", esc(&room_id))
    };
    let items: Vec<Value> = rows_json(&app.cfg, &sql).into_iter().map(message_dict).collect();
    let max_seq = rows_json(&app.cfg, &format!("SELECT COALESCE(MAX(seq),0) AS n FROM room_message WHERE room_id='{}'", esc(&room_id)))
        .first().and_then(|r| r.get("n")).and_then(|v| v.as_i64()).unwrap_or(0);
    ok_json(json!({"items": items, "max_seq": max_seq}))
}
async fn room_tasks(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/tasks") { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let (tasks, board) = board_of(&app.cfg, &room_id);
    let key = |c: &str| match c {
        "Pending" => "pending", "In progress" => "in_progress",
        "Awaiting review" => "awaiting_review", "Blocked" => "blocked",
        "Completed" => "completed", _ => "failed",
    };
    let mut board_out = Map::new();
    for (col, tasks) in board {
        board_out.insert(key(&col).into(), tasks);
    }
    ok_json(json!({"tasks": tasks, "board": board_out,
        "columns": ["pending", "in_progress", "awaiting_review", "blocked", "completed", "failed"]}))
}
async fn room_task_get(State(app): State<App>, Path((room_id, task_id)): Path<(String, String)>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/tasks/{task_id}") { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let task = rows_json(&app.cfg, &format!("SELECT * FROM room_task WHERE id='{}'", esc(&task_id)))
        .into_iter().next().map(task_dict)
        .filter(|t| t.get("room_id").and_then(|v| v.as_str()) == Some(room_id.as_str()));
    let Some(task) = task else { return err(404, "Room not found") };
    let events: Vec<Value> = rows_json(&app.cfg, &format!(
        "SELECT * FROM room_event WHERE room_id='{}' AND task_id='{}' ORDER BY seq ASC", esc(&room_id), esc(&task_id)))
        .into_iter().map(|mut e| {
            if let Some(o) = e.as_object_mut() {
                let meta = parse_json_or(&o.get("meta").cloned().unwrap_or(Value::Null), json!({}));
                o.insert("meta".into(), meta);
            }
            e
        }).collect();
    let checkpoints: Vec<Value> = checkpoints_of(&app.cfg, &room_id).into_iter()
        .filter(|c| c.get("task_id").and_then(|v| v.as_str()) == Some(task_id.as_str())).collect();
    let messages: Vec<Value> = rows_json(&app.cfg, &format!(
        "SELECT * FROM room_message WHERE room_id='{}' AND task_id='{}' ORDER BY seq ASC", esc(&room_id), esc(&task_id)))
        .into_iter().map(message_dict).collect();
    let envelope = task.get("envelope").cloned().unwrap_or(json!({}));
    ok_json(json!({"task": task, "handover": {"envelope": envelope, "events": events,
        "checkpoints": checkpoints, "messages": messages}}))
}
pub(crate) fn approvals_of(cfg: &Cfg, room_id: &str) -> Vec<Value> {
    room_schema(cfg);
    rows_json(cfg, &format!("SELECT data, decision FROM room_approval WHERE room_id='{}'", esc(room_id)))
        .into_iter().filter_map(|r| {
            let mut v = parse_json_or(&r.get("data").cloned().unwrap_or(Value::Null), json!({}));
            if let Some(o) = v.as_object_mut() {
                if let Some(d) = r.get("decision") {
                    o.insert("decision".into(), d.clone());
                }
            }
            Some(v)
        }).collect()
}
async fn room_approvals(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, Query(q): Query<HashMap<String, String>>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/approvals") { Ok(v) => v, Err(r) => return r };
    let status = q.get("status").cloned().unwrap_or_else(|| "pending".into());
    if !["pending", "resolved", "all"].contains(&status.as_str()) {
        return err(400, "unknown approval status filter");
    }
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    // Python filters decision==status, which makes resolved/all always
    // empty; implement the intended semantics instead.
    let approvals: Vec<Value> = approvals_of(&app.cfg, &room_id).into_iter().filter(|a| {
        let d = a.get("decision").and_then(|v| v.as_str()).unwrap_or("pending");
        match status.as_str() {
            "pending" => d == "pending",
            "resolved" => d != "pending",
            _ => true,
        }
    }).collect();
    ok_json(json!({"approvals": approvals, "available": true}))
}
async fn room_resolve_approval(State(app): State<App>, Path((room_id, approval_id)): Path<(String, String)>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/approvals/{approval_id}") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let decision = s(&body, "decision");
    if !["allow_once", "always", "deny"].contains(&decision.as_str()) {
        return err(400, &format!("Unknown decision: {decision}"));
    }
    let choice = match decision.as_str() { "always" => "dont_ask_again", other => other };
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    // Live card: wake the waiting activation. Rollback card: execute.
    // Unknown or already-resolved: Python 404s (no live future).
    let Some(result) = crate::room_dispatch::resolve_approval(&app.cfg, &room, &approval_id, choice).await else {
        return err(404, "Room not found");
    };
    audit(&app.cfg, "room_approval", "", &ip, &format!("room={room_id} approval={approval_id} decision={decision}"));
    ok_json(result)
}
pub(crate) fn set_member_status(cfg: &Cfg, room_id: &str, agent: &str, status: &str) {
    let _ = conn(cfg).execute(
        "UPDATE room_member SET status=?, updated_at=? WHERE room_id=? AND agent=?",
        params![status, now(), room_id, agent],
    );
}
async fn room_stop(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/stop") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let agent = match check_agent(body.get("agent").and_then(|v| v.as_str()), true) {
        Ok(Some(a)) => a,
        Ok(None) => return err(400, "agent is required"),
        Err(r) => return r,
    };
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    let result = crate::room_dispatch::stop_agent(&app.cfg, &room, &agent).await;
    audit(&app.cfg, "room_stop_agent", "", &ip, &format!("room={room_id} agent={agent}"));
    ok_json(result)
}
async fn room_stop_all(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/stop-all") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    let result = crate::room_dispatch::stop_all(&app.cfg, &room).await;
    audit(&app.cfg, "room_stop_all", "", &ip, &format!("room={room_id}"));
    ok_json(result)
}
async fn room_resume(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/resume") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    if let Err(r) = check_agent(body.get("agent").and_then(|v| v.as_str()), false) {
        return r;
    }
    if let Some(n) = body.get("budget_raise").and_then(|v| v.as_i64()) {
        if !(1..=100).contains(&n) {
            return err(422, "budget_raise must be between 1 and 100");
        }
    }
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    if room.get("status").and_then(|v| v.as_str()) == Some("paused") {
        let _ = conn(&app.cfg).execute(
            "UPDATE room SET status='active', updated_at=? WHERE id=? AND owner=?",
            params![now(), room_id, owner]);
    }
    let agent = body.get("agent").and_then(|v| v.as_str()).filter(|a| !a.is_empty());
    let raise = body.get("budget_raise").and_then(|v| v.as_i64()).unwrap_or(0);
    ok_json(crate::room_dispatch::resume(&app.cfg, &room, agent, raise).await)
}
async fn room_redirect(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/redirect") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let content = s(&body, "content").trim().to_string();
    if content.is_empty() {
        return err(400, "message is empty");
    }
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    let (mut mentions, unknown, mut routed) = parse_mentions(&content);
    let agent = match check_agent(body.get("agent").and_then(|v| v.as_str()), false) {
        Ok(v) => v,
        Err(r) => return r,
    };
    if let Some(a) = agent {
        if mentions.is_empty() {
            mentions = vec![a.clone()];
            routed = vec![a];
        }
    }
    let result = post_human(&app.cfg, &room, &content, &mentions, &unknown, &routed, "").await;
    audit(&app.cfg, "room_redirect", "", &ip, &format!("room={room_id} routed={}", routed.join(",")));
    ok_json(result)
}
async fn room_member_permission(State(app): State<App>, Path((room_id, agent)): Path<(String, String)>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 60, 60, "/api/room/rooms/{room_id}/members/{agent}") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let agent = match check_agent(Some(&agent), true) {
        Ok(Some(a)) => a,
        _ => return err(400, &format!("Unknown agent: {agent}")),
    };
    let mode = s(&body, "permission_mode");
    if let Err(r) = check_modes(&json!({agent.clone(): mode.clone()})) {
        return r;
    }
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    let mut modes = room.get("permission_modes").and_then(|v| v.as_object()).cloned().unwrap_or_default();
    modes.insert(agent.clone(), json!(mode));
    let _ = conn(&app.cfg).execute(
        "UPDATE room SET permission_modes=?, updated_at=? WHERE id=? AND owner=?",
        params![Value::Object(modes.clone()).to_string(), now(), room_id, owner]);
    let role = match agent.as_str() { "hermes" => "Orchestrator", "claude" => "Coder", _ => "Reviewer" };
    let ts = now();
    let _ = conn(&app.cfg).execute(
        "INSERT INTO room_member(id,room_id,agent,chat_session_id,role,status,model,created_at,updated_at) VALUES(?,?,?,'',?,'idle','',?,?) ON CONFLICT(room_id,agent) DO NOTHING",
        params![hex_id(), room_id, agent, role, ts, ts]);
    let mut member = members_of(&app.cfg, &room_id).into_iter()
        .find(|m| m.get("agent").and_then(|v| v.as_str()) == Some(agent.as_str()))
        .unwrap_or(json!({"agent": agent}));
    if let Some(o) = member.as_object_mut() {
        o.insert("permission_mode".into(), json!(mode));
    }
    audit(&app.cfg, "room_member_permission", "", &ip, &format!("room={room_id} agent={agent} mode={mode}"));
    ok_json(json!({"member": member, "permission_modes": modes}))
}
async fn room_checkpoints(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/checkpoints") { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    ok_json(json!({"checkpoints": checkpoints_of(&app.cfg, &room_id)}))
}
async fn room_compare(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, Query(q): Query<HashMap<String, String>>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/checkpoints/compare") { Ok(v) => v, Err(r) => return r };
    let a = q.get("a").cloned().unwrap_or_default();
    let b = q.get("b").cloned().unwrap_or_default();
    if a.is_empty() || b.is_empty() || a.len() > 256 || b.len() > 256 {
        return err(400, "a and b checkpoint ids are required");
    }
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    let cps = checkpoints_of(&app.cfg, &room_id);
    let ca = cps.iter().find(|c| c.get("id").and_then(|v| v.as_str()) == Some(a.as_str())).cloned();
    let cb = cps.iter().find(|c| c.get("id").and_then(|v| v.as_str()) == Some(b.as_str())).cloned();
    let (Some(ca), Some(cb)) = (ca, cb) else { return err(404, "Room not found") };
    // Real git diff when both checkpoints carry refs in the room folder;
    // otherwise the honest records-only shape Python returns.
    let cwd = room.get("cwd").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let ref_a = ca.get("ref").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let ref_b = cb.get("ref").and_then(|v| v.as_str()).unwrap_or("").to_string();
    if !cwd.is_empty() && !ref_a.is_empty() && !ref_b.is_empty() {
        let argv = vec!["git".into(), "-C".into(), cwd, "diff".into(), "--name-status".into(), ref_a, ref_b];
        if let Ok(out) = run_cmd(&argv, None, 30, 1_000_000, &[("GIT_TERMINAL_PROMPT", "0")]) {
            if out.rc == 0 {
                let files: Vec<Value> = String::from_utf8_lossy(&out.out).lines().filter_map(|l| {
                    let mut parts = l.splitn(2, '\t');
                    let status = parts.next()?;
                    let path = parts.next()?;
                    Some(json!({"status": status.chars().next().unwrap_or('M').to_string(), "path": path}))
                }).collect();
                return ok_json(json!({"a": ca, "b": cb, "files": files, "available": true}));
            }
        }
    }
    ok_json(json!({"a": ca, "b": cb, "files": [], "available": false}))
}
async fn room_rollback_request(State(app): State<App>, Path((room_id, checkpoint_id)): Path<(String, String)>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, owner) = match auth(&app, &h, ci, true, 30, 60, "/api/room/rooms/{room_id}/checkpoints/{checkpoint_id}/rollback-request") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let cp = checkpoints_of(&app.cfg, &room_id).into_iter()
        .find(|c| c.get("id").and_then(|v| v.as_str()) == Some(checkpoint_id.as_str()));
    let Some(cp) = cp else { return err(404, "Room not found") };
    // §2.15: approval card only; never executes inline.
    let rec = json!({
        "id": format!("apr_rb_{}", &checkpoint_id[..checkpoint_id.len().min(12)]),
        "room_id": room_id, "agent": "system", "tool": "rollback",
        "args": {"checkpoint_id": checkpoint_id}, "cwd": "",
        "reason": "Rollback requires Dominic's approval", "risk": "ask",
        "decision": "pending",
        "task_id": cp.get("task_id").cloned().unwrap_or(Value::Null),
        "chain_id": Value::Null, "scope_description": "", "ts": now() as f64,
    });
    room_schema(&app.cfg);
    let _ = conn(&app.cfg).execute(
        "INSERT INTO room_approval(id,room_id,data,decision) VALUES(?,?,?,'pending') ON CONFLICT(id) DO UPDATE SET data=excluded.data, decision='pending'",
        params![rec["id"].as_str().unwrap_or(""), room_id, rec.to_string()]);
    append_room_message(&app.cfg, &room_id, "system", "approval",
        &format!("Rollback to checkpoint {checkpoint_id} requested — approval required before anything changes."),
        &[], "", cp.get("task_id").and_then(|v| v.as_str()).unwrap_or(""));
    audit(&app.cfg, "room_rollback_request", "", &ip, &format!("room={room_id} checkpoint={checkpoint_id}"));
    ok_json(json!({"approval": rec, "ok": true}))
}

fn task_line(t: &Value, ts: i64, extra: &str) -> String {
    let created = t.get("created_at").and_then(|v| v.as_i64()).unwrap_or(ts);
    let age = ((ts - created) / 60).max(0);
    let intent = ["intent", "objective", "type"].iter()
        .find_map(|k| t.get(k).and_then(|v| v.as_str()).filter(|v| !v.is_empty()))
        .unwrap_or("");
    let line = format!("- [{}] {}: {} ({}, cycle {}, {}m)",
        t.get("id").and_then(|v| v.as_str()).unwrap_or(""),
        t.get("to_agent").and_then(|v| v.as_str()).filter(|v| !v.is_empty()).unwrap_or("?"),
        intent,
        t.get("state").and_then(|v| v.as_str()).unwrap_or(""),
        t.get("cycle").and_then(|v| v.as_i64()).unwrap_or(0),
        age);
    if extra.is_empty() { line } else { format!("{line} — {extra}") }
}
/// digest.build_digest port (deterministic, capped at 4000 chars).
fn build_digest(cfg: &Cfg, room: &Value, room_id: &str) -> Value {
    let ts = now();
    let (tasks, board) = board_of(cfg, room_id);
    let by_state = |state: &str| tasks.iter().filter(|t| t.get("state").and_then(|v| v.as_str()) == Some(state)).collect::<Vec<_>>();
    let members = members_of(cfg, room_id);
    let latest = rows_json(cfg, &format!(
        "SELECT * FROM room_digest WHERE room_id='{}' ORDER BY version DESC LIMIT 1", esc(room_id)))
        .into_iter().next();
    let since_seq = latest.as_ref().and_then(|d| d.get("source_seq")).and_then(|v| v.as_i64()).unwrap_or(0);
    let working: Vec<String> = by_state("in_progress").into_iter().chain(by_state("accepted"))
        .map(|t| task_line(t, ts, "")).collect();
    let mut approved = by_state("approved");
    approved.sort_by_key(|t| std::cmp::Reverse(t.get("state_changed_at").and_then(|v| v.as_i64()).unwrap_or(0)));
    let finished: Vec<String> = approved.iter().map(|t| {
        let mut bits = Vec::new();
        if let Some(r) = t.get("checkpoint_ref").and_then(|v| v.as_str()).filter(|v| !v.is_empty()) {
            bits.push(format!("checkpoint {}", &r[..r.len().min(12)]));
        }
        if let Some(v) = t.get("verdict").and_then(|x| x.get("verdict").or_else(|| x.get("result"))).and_then(|v| v.as_str()).filter(|v| !v.is_empty()) {
            bits.push(format!("verdict {v}"));
        }
        task_line(t, ts, &bits.join(", "))
    }).collect();
    let blocked: Vec<String> = ["blocked", "failed", "timed_out"].iter()
        .flat_map(|st| by_state(st)).map(|t| {
            let b = t.get("blocker").cloned().unwrap_or(json!({}));
            let why = b.get("reason").and_then(|v| v.as_str()).filter(|v| !v.is_empty())
                .unwrap_or_else(|| t.get("state").and_then(|v| v.as_str()).unwrap_or(""));
            let mut extra = why.to_string();
            if let Some(n) = b.get("needs").and_then(|v| v.as_str()).filter(|v| !v.is_empty()) {
                extra.push_str(&format!("; needs {n}"));
            }
            if let Some(w) = b.get("from").and_then(|v| v.as_str()).filter(|v| !v.is_empty()) {
                extra.push_str(&format!(" from {w}"));
            }
            task_line(t, ts, &extra)
        }).collect();
    let mut attention: Vec<String> = Vec::new();
    for t in by_state("done").into_iter().chain(by_state("verifying")) {
        attention.push(task_line(t, ts, "awaiting review verdict"));
    }
    for t in by_state("proposed").into_iter().chain(by_state("assigned")) {
        if ts - t.get("state_changed_at").and_then(|v| v.as_i64()).unwrap_or(ts) >= 300 {
            attention.push(task_line(t, ts, &format!("no accept-ack from {}",
                t.get("to_agent").and_then(|v| v.as_str()).filter(|v| !v.is_empty()).unwrap_or("?"))));
        }
    }
    for t in by_state("rejected") {
        attention.push(task_line(t, ts, "rejected; needs rework"));
    }
    for m in &members {
        let st = m.get("status").and_then(|v| v.as_str()).unwrap_or("");
        if st == "blocked" || st == "failed" {
            attention.push(format!("- member {} is {st}", m.get("agent").and_then(|v| v.as_str()).unwrap_or("")));
        }
    }
    let budgets = room.get("budgets").cloned().unwrap_or(json!({}));
    let total = ledger_aggregate(cfg, room_id);
    let mut chains: HashMap<String, (i64, i64)> = HashMap::new();
    for row in rows_json(cfg, &format!("SELECT chain_id, kind FROM room_ledger WHERE room_id='{}' LIMIT 5000", esc(room_id))) {
        let chain = row.get("chain_id").and_then(|v| v.as_str()).unwrap_or("");
        if chain.is_empty() {
            continue;
        }
        let e = chains.entry(chain.into()).or_insert((0, 0));
        match row.get("kind").and_then(|v| v.as_str()) {
            Some("coordination_step") => e.0 += 1,
            Some("activation") => e.1 += 1,
            _ => {}
        }
    }
    let worst = chains.values().max_by_key(|c| c.0).cloned().unwrap_or((0, 0));
    let soft = budgets.get("coordination_soft").and_then(|v| v.as_i64()).unwrap_or(12);
    let hard = budgets.get("coordination_hard").and_then(|v| v.as_i64()).unwrap_or(20);
    if worst.0 >= hard {
        attention.push(format!("- budget: chain at hard ceiling {}/{hard} coordination steps — stopped", worst.0));
    } else if worst.0 >= soft {
        attention.push(format!("- budget: chain past soft limit {}/{soft} (hard {hard}) — ask Dominic", worst.0));
    }
    let token_warn = budgets.get("token_warn").and_then(|v| v.as_i64()).unwrap_or(0);
    if token_warn > 0 && total["tokens_total"].as_i64().unwrap_or(0) >= token_warn {
        attention.push(format!("- budget: tokens {} past warn level {token_warn} (warn-only)", total["tokens_total"]));
    }
    let plan_lines: Vec<String> = room.get("plan").and_then(|v| v.as_array()).cloned().unwrap_or_default()
        .iter().map(|item| {
            if let Some(o) = item.as_object() {
                let mark = if o.get("done").and_then(|v| v.as_bool()).unwrap_or(false) { "x" } else { " " };
                let owner = o.get("owner").and_then(|v| v.as_str()).filter(|v| !v.is_empty())
                    .map(|o| format!(" ({o})")).unwrap_or_default();
                format!("- [{mark}] {}{owner}", o.get("text").and_then(|v| v.as_str()).unwrap_or(""))
            } else {
                format!("- [ ] {}", item.as_str().unwrap_or(""))
            }
        }).collect();
    let writer = members.iter()
        .find(|m| m.get("status").and_then(|v| v.as_str()) == Some("active")
            && m.get("agent").and_then(|v| v.as_str()) == Some("claude"))
        .map(|_| "claude").unwrap_or("");
    let cols = ["Pending", "In progress", "Awaiting review", "Blocked", "Completed", "Failed"];
    let mut counts = Map::new();
    for c in cols {
        counts.insert(c.into(), json!(board.get(c).and_then(|v| v.as_array()).map(|a| a.len()).unwrap_or(0)));
    }
    let budget = json!({
        "coordination_steps_worst_chain": worst.0, "activations_worst_chain": worst.1,
        "coordination_soft": soft, "coordination_hard": hard,
        "max_review_cycles": budgets.get("max_review_cycles").cloned().unwrap_or(json!(3)),
        "tokens_in": total["tokens_in"], "tokens_out": total["tokens_out"],
        "tokens_total": total["tokens_total"], "tool_calls": total["tool_calls"],
        "harness_turns": total["harness_turns"], "by_agent": total["by_agent"],
    });
    let cap = |v: &[String], n: usize| v.iter().take(n).cloned().collect::<Vec<_>>();
    let pinned: Vec<String> = room.get("pinned_decisions").and_then(|v| v.as_array()).cloned().unwrap_or_default()
        .iter().take(8).map(|p| p.as_str().unwrap_or("").chars().take(300).collect()).collect();
    let data = json!({
        "room_id": room_id, "title": room.get("title"), "cwd": room.get("cwd"),
        "status": room.get("status"), "board_counts": counts,
        "working": cap(&working, 8), "finished": cap(&finished, 8),
        "blocked": cap(&blocked, 8), "needs_attention": cap(&attention, 8),
        "plan": cap(&plan_lines, 12), "pinned_decisions": pinned,
        "members": members.iter().map(|m| json!({"agent": m.get("agent"), "role": m.get("role"),
            "status": m.get("status"), "model": m.get("model")})).collect::<Vec<_>>(),
        "write_owner": writer, "budget": budget, "since_seq": since_seq,
    });
    let section = |name: &str, lines: &[String], total_n: usize| -> Vec<String> {
        if lines.is_empty() {
            return vec![format!("{name}: none")];
        }
        let mut out = vec![format!("{name}:")];
        out.extend(lines.iter().cloned());
        if total_n > lines.len() {
            out.push(format!("- …and {} more", total_n - lines.len()));
        }
        out
    };
    let title = room.get("title").and_then(|v| v.as_str()).filter(|v| !v.is_empty()).unwrap_or(room_id);
    let mut lines = vec![
        format!("Room: {title} ({}) cwd={}",
            room.get("status").and_then(|v| v.as_str()).unwrap_or(""),
            room.get("cwd").and_then(|v| v.as_str()).filter(|v| !v.is_empty()).unwrap_or("-")),
        format!("Board: {}", cols.iter().map(|c| format!("{c} {}", counts[*c])).collect::<Vec<_>>().join(", ")),
    ];
    if !members.is_empty() {
        let mut l = format!("Members: {}", members.iter()
            .map(|m| format!("{}={}", m.get("agent").and_then(|v| v.as_str()).unwrap_or(""),
                m.get("status").and_then(|v| v.as_str()).unwrap_or("")))
            .collect::<Vec<_>>().join(", "));
        if !writer.is_empty() {
            l.push_str(&format!("; write-owner {writer}"));
        }
        lines.push(l);
    }
    lines.extend(section("Working on", &cap(&working, 8), working.len()));
    lines.extend(section("Finished", &cap(&finished, 8), finished.len()));
    lines.extend(section("Blocked", &cap(&blocked, 8), blocked.len()));
    lines.extend(section("Needs attention", &cap(&attention, 8), attention.len()));
    lines.extend(section("Plan", &cap(&plan_lines, 12), plan_lines.len()));
    if !pinned.is_empty() {
        lines.push("Pinned decisions:".into());
        lines.extend(pinned.iter().map(|p| format!("- {p}")));
    }
    lines.push(format!(
        "Budget: chain steps {}/{hard} (soft {soft}), activations {}, tokens {} (in {} / out {}), tool calls {}, harness turns {}, review cycles max {}",
        worst.0, worst.1, total["tokens_total"], total["tokens_in"], total["tokens_out"],
        total["tool_calls"], total["harness_turns"], budget["max_review_cycles"]));
    let mut content = lines.join("\n");
    if content.chars().count() > 4000 {
        let note = "\n…[digest truncated]";
        let keep = 4000 - note.chars().count();
        content = format!("{}{note}", content.chars().take(keep).collect::<String>().trim_end());
    }
    let source_seq = rows_json(cfg, &format!("SELECT COALESCE(MAX(seq),0) AS n FROM room_message WHERE room_id='{}'", esc(room_id)))
        .first().and_then(|r| r.get("n")).and_then(|v| v.as_i64()).unwrap_or(0);
    json!({"room_id": room_id, "content": content, "data": data, "source_seq": source_seq,
           "version": latest.as_ref().and_then(|d| d.get("version")).and_then(|v| v.as_i64()).unwrap_or(0)})
}
async fn room_digest(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/digest") { Ok(v) => v, Err(r) => return r };
    let room = match require_room(&app.cfg, &owner, &room_id) { Ok(v) => v, Err(r) => return r };
    ok_json(json!({"digest": build_digest(&app.cfg, &room, &room_id)}))
}
async fn room_changes(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/room/rooms/{room_id}/changes") { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_room(&app.cfg, &owner, &room_id) {
        return r;
    }
    let cps = checkpoints_of(&app.cfg, &room_id);
    let latest = cps.last().cloned();
    let stats = latest.as_ref().and_then(|c| c.get("diff_stats")).cloned().unwrap_or(json!({}));
    let files = stats.get("files").cloned().unwrap_or(json!([]));
    let available = files.as_array().map(|a| !a.is_empty()).unwrap_or(false);
    ok_json(json!({"files": files, "available": available, "checkpoint": latest, "diff_stats": stats}))
}
fn origin_ok(app: &App, h: &HeaderMap) -> bool {
    let origin = h.get("origin").and_then(|v| v.to_str().ok()).unwrap_or("");
    if origin.is_empty() {
        return true;
    }
    let host = origin.split("://").nth(1).unwrap_or("").split('/').next().unwrap_or("")
        .split(':').next().unwrap_or("").to_lowercase();
    if host.is_empty() {
        return false;
    }
    let mut allowed: HashSet<String> = app.cfg.hosts.iter().map(|x| x.to_lowercase()).collect();
    for x in ["localhost", "127.0.0.1", "::1"] {
        allowed.insert(x.into());
    }
    if !allowed.contains(&host) {
        return false;
    }
    let ws_host = h.get(header::HOST).and_then(|v| v.to_str().ok()).unwrap_or("")
        .split(':').next().unwrap_or("").to_lowercase();
    !ws_host.is_empty() && ws_host == host
}
async fn room_ws(State(app): State<App>, Path(room_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, ws: WebSocketUpgrade) -> Response {
    let ip = client_ip(&h, &peer(ci));
    let sid = cookies(&h).get("atlas_session").cloned().unwrap_or_default();
    if valid_session(&app.cfg, &sid, &ip).is_none() || !origin_ok(&app, &h) {
        return err(401, "Authentication required");
    }
    let owner = owner_key(&app.cfg);
    if owner.is_empty() {
        return err(401, "Authentication required");
    }
    ws.on_upgrade(move |mut socket| async move {
        let mut after_seq: i64 = 0;
        let mut last_snapshot = String::new();
        let mut last_revalidate = Instant::now();
        loop {
            // Drain any pending client frames without blocking the poll.
            loop {
                match tokio::time::timeout(Duration::from_millis(10), socket.recv()).await {
                    Ok(Some(Ok(Message::Text(t)))) => {
                        if t.len() > 65536 {
                            continue;
                        }
                        if let Ok(v) = serde_json::from_str::<Value>(&t) {
                            if v.get("t").and_then(|x| x.as_str()) == Some("subscribe") {
                                if let Some(n) = v.get("after_seq").and_then(|x| x.as_i64()) {
                                    after_seq = n.clamp(0, 1 << 53);
                                }
                            }
                        }
                    }
                    Ok(Some(Ok(Message::Close(_)))) | Ok(None) => return,
                    Ok(Some(Err(_))) => return,
                    _ => break,
                }
            }
            if last_revalidate.elapsed() > Duration::from_secs(30) {
                last_revalidate = Instant::now();
                if valid_session(&app.cfg, &sid, &ip).is_none() {
                    let _ = socket.send(Message::Close(None)).await;
                    return;
                }
                if socket.send(Message::Text(json!({"t": "ping"}).to_string().into())).await.is_err() {
                    return;
                }
            }
            match room_snapshot(&app.cfg, &owner, &room_id) {
                Ok(snapshot) => {
                    let encoded = snapshot.to_string();
                    if encoded != last_snapshot {
                        last_snapshot = encoded;
                        let mut frame = json!({"t": "snapshot"});
                        if let (Some(f), Some(snap)) = (frame.as_object_mut(), snapshot.as_object()) {
                            for (k, v) in snap {
                                f.insert(k.clone(), v.clone());
                            }
                        }
                        if socket.send(Message::Text(frame.to_string().into())).await.is_err() {
                            return;
                        }
                    }
                }
                Err(_) => {
                    let _ = socket.send(Message::Text(
                        json!({"t": "error", "detail": "Room not found"}).to_string().into())).await;
                    let _ = socket.send(Message::Close(None)).await;
                    return;
                }
            }
            let items: Vec<Value> = rows_json(&app.cfg, &format!(
                "SELECT * FROM room_message WHERE room_id='{}' AND seq>{after_seq} ORDER BY seq ASC LIMIT 200",
                esc(&room_id))).into_iter().map(message_dict).collect();
            if !items.is_empty() {
                if let Some(max) = items.iter().filter_map(|i| i.get("seq").and_then(|v| v.as_i64())).max() {
                    after_seq = after_seq.max(max);
                }
                if socket.send(Message::Text(json!({"t": "timeline", "items": items}).to_string().into())).await.is_err() {
                    return;
                }
            }
            tokio::time::sleep(Duration::from_secs(2)).await;
        }
    })
}

// ---------------------------------------------------------------------------
// Terminals (routers/chat_pkg/terminals.py + services/chat/terminal.py)
// Real PTY via a small Python pty helper (openpty + setsid + relay);
// registry is process-local like Python's. NOTE: chat-WS terminal IO
// lives in another lane, so this registry is not yet shared with it.
// ---------------------------------------------------------------------------

struct Term {
    id: String,
    shell: String,
    cwd: String,
    owner: String,
    child: Child,
    stdin: Option<ChildStdin>,
    alive: Arc<AtomicBool>,
    #[allow(dead_code)]
    buf: Arc<Mutex<Vec<u8>>>,
}
fn terminals() -> &'static Mutex<HashMap<String, Term>> {
    static TERMS: OnceLock<Mutex<HashMap<String, Term>>> = OnceLock::new();
    TERMS.get_or_init(|| Mutex::new(HashMap::new()))
}
fn reap_terminals(map: &mut HashMap<String, Term>) {
    let dead: Vec<String> = map.iter_mut().filter_map(|(id, t)| {
        let exited = matches!(t.child.try_wait(), Ok(Some(_)));
        if exited || !t.alive.load(Ordering::SeqCst) {
            Some(id.clone())
        } else {
            None
        }
    }).collect();
    for id in dead {
        if let Some(mut t) = map.remove(&id) {
            let _ = t.child.kill();
            let _ = t.child.wait();
        }
    }
}
fn which(name: &str) -> Option<PathBuf> {
    if name.contains('/') {
        let p = expand_home(name);
        if p.is_file() {
            return Some(p);
        }
        return None;
    }
    for dir in envs("PATH", "/usr/local/bin:/usr/bin:/bin").split(':') {
        let p = PathBuf::from(dir).join(name);
        if p.is_file() {
            return Some(p);
        }
    }
    None
}
fn shell_candidates() -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for c in [envs("SHELL", ""), "bash".into(), "zsh".into(), "sh".into(), "fish".into()] {
        if c.is_empty() {
            continue;
        }
        let resolved = which(&c).or_else(|| {
            let p = PathBuf::from(&c);
            if p.is_absolute() && p.is_file() { Some(p) } else { None }
        });
        if let Some(p) = resolved {
            let canon = p.canonicalize().unwrap_or(p).to_string_lossy().into_owned();
            if !out.contains(&canon) {
                out.push(canon);
            }
        }
    }
    out
}
fn resolve_shell(requested: &str) -> String {
    if requested.is_empty() {
        return String::new();
    }
    let resolved = if requested.starts_with('/') || requested.starts_with('~') {
        expand_home(requested)
    } else {
        match which(requested) {
            Some(p) => p,
            None => return String::new(),
        }
    };
    let canon = resolved.canonicalize().unwrap_or(resolved).to_string_lossy().into_owned();
    if shell_candidates().contains(&canon) {
        canon
    } else {
        String::new()
    }
}
fn validate_folder(raw: &str) -> Result<String, String> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 4096 || raw.contains('\0') {
        return Err("invalid folder".into());
    }
    let mut p = expand_home(raw);
    if !p.is_absolute() {
        p = PathBuf::from(home_dir()).join(p);
    }
    let resolved = p.canonicalize().map_err(|_| "folder does not exist".to_string())?;
    if !resolved.is_dir() {
        return Err("not a folder".into());
    }
    Ok(resolved.to_string_lossy().into_owned())
}
const PTY_HELPER: &str = r#"
import os, pty, select, signal, struct, subprocess, sys, fcntl, termios
shell, cwd = sys.argv[1], sys.argv[2]
master, slave = pty.openpty()
try:
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
except OSError:
    pass
env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
       "HOME": os.path.expanduser("~"), "TERM": "xterm-256color",
       "LANG": os.environ.get("LANG", "C.UTF-8"),
       "SHELL": os.environ.get("SHELL", "/bin/bash"), "PWD": cwd}
proc = subprocess.Popen([shell], stdin=slave, stdout=slave, stderr=slave,
                        cwd=cwd, preexec_fn=os.setsid, close_fds=True, env=env)
os.close(slave)
def kill_group(sig):
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except OSError:
        pass
signal.signal(signal.SIGTERM, lambda *a: (kill_group(signal.SIGTERM), sys.exit(0)))
stdin_fd = sys.stdin.buffer.fileno()
while True:
    if proc.poll() is not None:
        # Drain whatever is left, then exit with the shell's code.
        try:
            while True:
                r, _, _ = select.select([master], [], [], 0.1)
                if not r:
                    break
                data = os.read(master, 65536)
                if not data:
                    break
                os.write(1, data)
        except OSError:
            pass
        sys.exit(proc.returncode or 0)
    r, _, _ = select.select([master, stdin_fd], [], [], 0.2)
    if master in r:
        try:
            data = os.read(master, 65536)
        except OSError:
            data = b""
        if data:
            os.write(1, data)
    if stdin_fd in r:
        data = os.read(stdin_fd, 65536)
        if data:
            view = memoryview(data)
            while view:
                try:
                    n = os.write(master, view)
                except OSError:
                    n = len(view)
                view = view[n:]
"#;
async fn terminal_create(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 20, 60, "/api/chat/terminals") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let default_shell = rows_json(&app.cfg, "SELECT value FROM chat_setting WHERE key='terminal_shell'")
        .first().and_then(|r| r.get("value")).and_then(|v| v.as_str()).unwrap_or("").to_string();
    let requested = {
        let r = s(&body, "shell");
        if r.is_empty() { default_shell } else { r }
    };
    let mut shell = String::new();
    if !requested.is_empty() {
        shell = resolve_shell(&requested);
        if shell.is_empty() {
            return err(400, "unsupported shell");
        }
    }
    let mut cwd = String::new();
    if !s(&body, "cwd").trim().is_empty() {
        match validate_folder(&s(&body, "cwd")) {
            Ok(v) => cwd = v,
            Err(e) => return err(400, &e),
        }
    }
    if owner.is_empty() {
        return err(400, "terminal owner is required");
    }
    let cap: i64 = rows_json(&app.cfg, "SELECT value FROM chat_setting WHERE key='terminal_max'")
        .first().and_then(|r| r.get("value")).and_then(|v| v.as_str())
        .and_then(|v| v.trim().trim_matches('"').parse().ok()).unwrap_or(6);
    let cap = cap.clamp(0, 64) as usize;
    let chosen = if shell.is_empty() {
        match shell_candidates().into_iter().next() {
            Some(c) => c,
            None => return err(400, "no shell found on this system"),
        }
    } else {
        shell
    };
    let actual_cwd = if cwd.is_empty() { home_dir() } else { cwd };
    let tid = hex_id();
    let mut map = terminals().lock().unwrap();
    reap_terminals(&mut map);
    let mine = map.values().filter(|t| t.owner == owner).count();
    if mine >= cap {
        return err(409, &format!("You already have {mine} open terminals (limit {cap}). Close one to open another."));
    }
    if map.len() >= cap * 2 {
        return err(409, &format!("You already have {mine} open terminals (limit {}). Close one to open another.", cap * 2));
    }
    let spawned = Command::new(venv_python(&app.cfg))
        .args(["-c", PTY_HELPER, &chosen, &actual_cwd])
        .stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null())
        .spawn();
    let mut child = match spawned {
        Ok(c) => c,
        Err(e) => return err(400, &e.to_string()),
    };
    let stdin = child.stdin.take();
    let alive = Arc::new(AtomicBool::new(true));
    let buf = Arc::new(Mutex::new(Vec::<u8>::new()));
    if let Some(mut out) = child.stdout.take() {
        let alive2 = alive.clone();
        let buf2 = buf.clone();
        std::thread::spawn(move || {
            let mut chunk = [0u8; 65536];
            loop {
                match out.read(&mut chunk) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        let mut b = buf2.lock().unwrap();
                        b.extend_from_slice(&chunk[..n]);
                        if b.len() > 262_144 {
                            let cut = b.len() - 262_144;
                            b.drain(..cut);
                        }
                    }
                }
            }
            alive2.store(false, Ordering::SeqCst);
        });
    }
    map.insert(tid.clone(), Term {
        id: tid.clone(), shell: chosen.clone(), cwd: actual_cwd.clone(),
        owner, child, stdin, alive, buf,
    });
    ok_json(json!({"ok": true, "id": tid, "shell": chosen, "cwd": actual_cwd}))
}
async fn terminal_list(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, false, 120, 60, "/api/chat/terminals") { Ok(v) => v, Err(r) => return r };
    let mut map = terminals().lock().unwrap();
    reap_terminals(&mut map);
    let list: Vec<Value> = map.values().filter(|t| t.owner == owner)
        .map(|t| json!({"id": t.id, "shell": t.shell, "cwd": t.cwd, "alive": t.alive.load(Ordering::SeqCst)}))
        .collect();
    ok_json(json!({"terminals": list}))
}
async fn terminal_delete(State(app): State<App>, Path(tid): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, owner) = match auth(&app, &h, ci, true, 30, 60, "/api/chat/terminals/{tid}") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    let mut map = terminals().lock().unwrap();
    let owned = map.get(&tid).map(|t| !owner.is_empty() && t.owner == owner).unwrap_or(false);
    if !owned {
        return err(404, "unknown terminal");
    }
    let mut t = map.remove(&tid).unwrap();
    drop(map);
    t.alive.store(false, Ordering::SeqCst);
    drop(t.stdin.take());
    let _ = t.child.kill();
    std::thread::spawn(move || {
        let _ = t.child.wait();
    });
    ok_json(json!({"ok": true}))
}

// ---------------------------------------------------------------------------
// Config (routers/config.py + services/config_service.py)
// ---------------------------------------------------------------------------

/// (name, tier, key_prefix, key_file env var, relative key file, label, requires_key)
const PROVIDERS: &[(&str, &str, &str, &str, &str, &str, bool)] = &[
    ("openrouter", "free", "sk-", "ATLAS_OPENROUTER_KEYS_FILE", "openrouter_data/openroute_keys.txt", "OpenRouter", true),
    ("nvidia", "free", "nvapi-", "ATLAS_NV_KEYS_FILE", "nvda_data/keys.txt", "NVIDIA", true),
    ("groq", "free", "gsk_", "ATLAS_GROQ_KEYS_FILE", "groq_data/keys.txt", "Groq", true),
    ("kilo", "no_api_key", "", "", "kilo_data/keys.txt", "Kilo", false),
    ("inferaft", "paid", "rl_", "ATLAS_INFERAFT_KEYS_FILE", "inferaft_data/keys.txt", "Inferaft", true),
    ("dahl", "paid", "dahl_", "ATLAS_DAHL_KEYS_FILE", "dahl_data/keys.txt", "Dahl", true),
    ("openai", "paid", "sk-", "ATLAS_OPENAI_KEYS_FILE", "openai_data/keys.txt", "OpenAI", true),
    ("anthropic", "paid", "sk-ant-", "ATLAS_ANTHROPIC_KEYS_FILE", "anthropic_data/keys.txt", "Anthropic", true),
    ("google", "paid", "", "ATLAS_GOOGLE_KEYS_FILE", "google_data/keys.txt", "Google", true),
    ("xai", "paid", "xai-", "ATLAS_XAI_KEYS_FILE", "xai_data/keys.txt", "xAI", true),
    ("deepseek", "paid", "sk-", "ATLAS_DEEPSEEK_KEYS_FILE", "deepseek_data/keys.txt", "DeepSeek", true),
    ("zai", "paid", "", "ATLAS_ZAI_KEYS_FILE", "zai_data/keys.txt", "Z.ai", true),
    ("moonshot", "paid", "sk-", "ATLAS_MOONSHOT_KEYS_FILE", "moonshot_data/keys.txt", "Moonshot", true),
    ("minimax", "paid", "", "ATLAS_MINIMAX_KEYS_FILE", "minimax_data/keys.txt", "MiniMax", true),
    ("alibaba", "paid", "sk-", "ATLAS_ALIBABA_KEYS_FILE", "alibaba_data/keys.txt", "Alibaba", true),
    ("mistral", "paid", "", "ATLAS_MISTRAL_KEYS_FILE", "mistral_data/keys.txt", "Mistral", true),
    ("cohere", "paid", "", "ATLAS_COHERE_KEYS_FILE", "cohere_data/keys.txt", "Cohere", true),
    ("local", "local", "", "", "local_data/keys.txt", "Local model", false),
];
fn normalize_provider(name: &str) -> String {
    let slug = name.trim().to_lowercase();
    match slug.as_str() {
        "nv" => "nvidia".into(), "or" => "openrouter".into(),
        "gemini" => "google".into(), "kimi" => "moonshot".into(),
        "qwen" => "alibaba".into(), "grok" => "xai".into(),
        "claude" => "anthropic".into(), "gpt" => "openai".into(),
        _ => slug,
    }
}
fn provider_names() -> Vec<String> {
    // config_service.providers(): free, no-key, paid, local; registry order inside.
    let order = |tier: &str| match tier { "free" => 0, "no_api_key" => 1, "paid" => 2, "local" => 3, _ => 4 };
    let mut names: Vec<(i32, usize, String)> = PROVIDERS.iter().enumerate()
        .map(|(i, p)| (order(p.1), i, p.0.to_string())).collect();
    names.sort();
    names.into_iter().map(|n| n.2).collect()
}
fn runtime_provider_file(cfg: &Cfg) -> PathBuf {
    // config_service hardcodes REPO_ROOT/data/proxy_data/...
    root(cfg).join("data/proxy_data/runtime_provider.json")
}
fn read_runtime_provider(cfg: &Cfg) -> Value {
    let raw = std::fs::read_to_string(runtime_provider_file(cfg)).unwrap_or_default();
    match serde_json::from_str::<Value>(&raw) {
        Ok(v @ Value::Object(_)) => v,
        _ => json!({"provider": "openrouter", "model": ""}),
    }
}
fn active_provider(cfg: &Cfg) -> String {
    // proxy.config.PROVIDER: runtime file (DATA_DIR) -> ATLAS_PROVIDER -> openrouter.
    let p = data_dir(cfg).join("proxy_data/runtime_provider.json");
    if let Ok(raw) = std::fs::read_to_string(&p) {
        if let Ok(v) = serde_json::from_str::<Value>(&raw) {
            let name = normalize_provider(v.get("provider").and_then(|x| x.as_str()).unwrap_or(""));
            if PROVIDERS.iter().any(|x| x.0 == name) {
                return name;
            }
        }
    }
    let env_name = normalize_provider(&envs("ATLAS_PROVIDER", "openrouter"));
    if PROVIDERS.iter().any(|x| x.0 == env_name) {
        env_name
    } else {
        "openrouter".into()
    }
}
async fn config_provider(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 5, 60, "/api/config/provider") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let provider = s(&body, "provider");
    if !provider_names().contains(&provider) {
        return err(400, "Unknown provider");
    }
    let model = s(&body, "model");
    let mut existing = match read_runtime_provider(&app.cfg) {
        Value::Object(m) => m,
        _ => Map::new(),
    };
    // read_runtime_provider defaults when absent; write merges into the
    // existing object only (Python re-reads the file, {} when absent).
    if !runtime_provider_file(&app.cfg).exists() {
        existing = Map::new();
    }
    existing.insert("provider".into(), json!(provider));
    existing.insert("model".into(), json!(model));
    existing.insert("selected_at".into(), json!(now()));
    let payload = Value::Object(existing);
    let text = format!("{}\n", serde_json::to_string_pretty(&payload).unwrap_or_default());
    if let Err(e) = atomic_write(&runtime_provider_file(&app.cfg), &text, 0o600) {
        return err(500, &e.to_string());
    }
    audit(&app.cfg, "provider_changed", "", &ip, &format!("{provider} model={model}"));
    ok_json(json!({"ok": true, "runtime_provider": payload, "note": "Applied on next proxy restart."}))
}

const MANAGED_KEYS: &[&str] = &[
    "LISTEN_HOST", "LISTEN_PORT", "ATLAS_OPENROUTER_MODEL", "ATLAS_NV_MODEL",
    "ATLAS_KILO_MODEL", "ATLAS_GROQ_MODEL", "ATLAS_DAHL_MODEL", "ATLAS_INFERAFT_MODEL",
    "ATLAS_OPENAI_MODEL", "ATLAS_ANTHROPIC_MODEL", "ATLAS_GOOGLE_MODEL",
    "ATLAS_XAI_MODEL", "ATLAS_DEEPSEEK_MODEL", "ATLAS_ZAI_MODEL",
    "ATLAS_MOONSHOT_MODEL", "ATLAS_MINIMAX_MODEL", "ATLAS_ALIBABA_MODEL",
    "ATLAS_MISTRAL_MODEL", "ATLAS_COHERE_MODEL", "FORCE_DEFAULT_MODEL",
    "MAX_RETRIES", "MAX_CONCURRENT_PER_KEY", "COOLDOWN_BASE_SECONDS",
    "SUSPEND_SECONDS", "MODEL_CONTEXT_WINDOW", "MAX_INPUT_TOKENS",
    "LOG_LEVEL", "LOG_JSON",
];
fn parse_env(text: &str) -> Map<String, Value> {
    let mut out = Map::new();
    for line in text.lines() {
        let t = line.trim();
        if t.is_empty() || t.starts_with('#') {
            continue;
        }
        if let Some((k, v)) = env_line(line) {
            out.insert(k, json!(v.trim().trim_matches('"').trim_matches('\'')));
        }
    }
    out
}
fn env_line(line: &str) -> Option<(String, String)> {
    let t = line.trim_start();
    let (k, v) = t.split_once('=')?;
    let k = k.trim();
    if k.is_empty()
        || !k.chars().next().unwrap().is_ascii_alphabetic() && k.chars().next().unwrap() != '_'
        || !k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')
    {
        return None;
    }
    Some((k.to_string(), v.trim().to_string()))
}
fn validate_env(values: &Map<String, Value>) -> Vec<String> {
    let int_keys = ["LISTEN_PORT", "MAX_RETRIES", "MAX_CONCURRENT_PER_KEY", "MODEL_CONTEXT_WINDOW", "MAX_INPUT_TOKENS"];
    let float_keys = ["COOLDOWN_BASE_SECONDS", "SUSPEND_SECONDS"];
    let bool_keys = ["FORCE_DEFAULT_MODEL", "LOG_JSON"];
    let mut errs = Vec::new();
    for (k, raw) in values {
        let valid_key = !k.is_empty()
            && (k.chars().next().unwrap().is_ascii_alphabetic() || k.chars().next().unwrap() == '_')
            && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
        if !valid_key {
            errs.push(format!("Invalid key '{k}'."));
            continue;
        }
        if !MANAGED_KEYS.contains(&k.as_str()) {
            continue;
        }
        let v = raw.as_str().unwrap_or("").trim();
        if v.is_empty() {
            continue;
        }
        if v.contains('\n') || v.contains('\r') || v.contains('\0') {
            errs.push(format!("{k} must not contain newlines or null bytes."));
            continue;
        }
        if int_keys.contains(&k.as_str()) {
            match v.parse::<i64>() {
                Ok(n) => {
                    if n <= 0 {
                        errs.push(format!("{k} must be greater than 0."));
                    }
                }
                Err(_) => errs.push(format!("{k} must be an integer (got '{v}').")),
            }
        } else if float_keys.contains(&k.as_str()) {
            match v.parse::<f64>() {
                Ok(f) => {
                    if !f.is_finite() {
                        errs.push(format!("{k} must be a finite number."));
                    } else if f < 0.0 {
                        errs.push(format!("{k} must not be negative."));
                    }
                }
                Err(_) => errs.push(format!("{k} must be a number (got '{v}').")),
            }
        } else if bool_keys.contains(&k.as_str()) {
            if !["0", "1", "true", "false", "yes", "no", "on", "off"].contains(&v.to_lowercase().as_str()) {
                errs.push(format!("{k} must be a boolean (0/1/true/false)."));
            }
        }
        if k == "LISTEN_PORT" {
            if let Ok(n) = v.parse::<i64>() {
                if !(1..=65535).contains(&n) {
                    errs.push("LISTEN_PORT must be between 1 and 65535.".into());
                }
            }
        }
        if k == "LISTEN_HOST" && !v.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-' | ':')) {
            errs.push("LISTEN_HOST contains characters that are not valid in a host.".into());
        }
    }
    errs
}
fn env_values(body: &Value) -> Result<Map<String, Value>, Response> {
    match body.get("values") {
        Some(Value::Object(m)) => Ok(m.clone()),
        _ => Err(err(422, "values object is required")),
    }
}
async fn config_env_preview(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (_ip, _owner) = match auth(&app, &h, ci, true, 20, 60, "/api/config/env/preview") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let values = match env_values(&body) { Ok(v) => v, Err(r) => return r };
    let current = parse_env(&std::fs::read_to_string(env_file(&app.cfg)).unwrap_or_default());
    let mut changes = Vec::new();
    for (k, raw) in &values {
        let new = raw.as_str().unwrap_or("").trim();
        // preview compares against managed items only; unmanaged read as "".
        let old = if MANAGED_KEYS.contains(&k.as_str()) {
            current.get(k).and_then(|v| v.as_str()).unwrap_or("")
        } else {
            ""
        };
        if new != old {
            changes.push(json!({"key": k, "from": old, "to": new}));
        }
    }
    ok_json(json!({"errors": validate_env(&values), "count": changes.len(), "changes": changes}))
}
fn sync_ports_state(cfg: &Cfg, proxy: Option<i64>, dashboard: Option<i64>) {
    let path = data_dir(cfg).join("ports_state.json");
    let mut state = Map::new();
    if path.exists() {
        match std::fs::read_to_string(&path).ok().and_then(|t| serde_json::from_str::<Value>(&t).ok()) {
            Some(Value::Object(m)) => state = m,
            _ => {
                let quarantine = path.with_file_name(format!(
                    "ports_state.json.corrupt-{}-{}", now(), std::process::id()));
                let _ = std::fs::rename(&path, &quarantine);
            }
        }
    }
    for (k, default) in [("proxy", 8788), ("dashboard", 8080)] {
        let entry = state.entry(k.to_string()).or_insert_with(|| json!({}));
        if !entry.is_object() {
            *entry = json!({});
        }
        if let Some(o) = entry.as_object_mut() {
            o.entry("default_port".to_string()).or_insert(json!(default));
        }
    }
    if let Some(p) = proxy {
        if let Some(o) = state.get_mut("proxy").and_then(|v| v.as_object_mut()) {
            o.insert("active_port".into(), json!(p));
        }
    }
    if let Some(d) = dashboard {
        if let Some(o) = state.get_mut("dashboard").and_then(|v| v.as_object_mut()) {
            o.insert("active_port".into(), json!(d));
        }
    }
    state.entry("harnesses".to_string()).or_insert_with(|| json!({}));
    let mode = std::fs::metadata(&path).map(|m| m.permissions().mode() & 0o777).unwrap_or(0o644);
    let _ = atomic_write(&path, &format!("{}\n", serde_json::to_string_pretty(&Value::Object(state)).unwrap_or_default()), mode);
}
async fn config_env_write(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 5, 60, "/api/config/env") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let values = match env_values(&body) { Ok(v) => v, Err(r) => return r };
    let errs = validate_env(&values);
    if !errs.is_empty() {
        return err(400, &errs.join("; "));
    }
    let safe: Vec<(String, String)> = values.iter()
        .filter(|(k, _)| MANAGED_KEYS.contains(&k.as_str()))
        .map(|(k, v)| (k.clone(), v.as_str().unwrap_or("").to_string())).collect();
    let path = env_file(&app.cfg);
    let backup = if path.exists() {
        backup_config(&app.cfg, "env").get("backup").cloned().unwrap_or(Value::Null)
    } else {
        Value::Null
    };
    let mut lines: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    if path.exists() {
        for line in std::fs::read_to_string(&path).unwrap_or_default().lines() {
            if let Some((k, _)) = env_line(line) {
                if let Some((_, v)) = safe.iter().find(|(sk, _)| sk == &k) {
                    seen.insert(k.clone());
                    lines.push(format!("{k}={v}"));
                    continue;
                }
            }
            lines.push(line.to_string());
        }
    }
    for (k, v) in &safe {
        if !seen.contains(k) {
            lines.push(format!("{k}={v}"));
        }
    }
    if let Err(e) = atomic_write(&path, &format!("{}\n", lines.join("\n")), 0o600) {
        return err(500, &e.to_string());
    }
    if let Some((_, v)) = safe.iter().find(|(k, _)| k == "LISTEN_PORT") {
        if let Ok(n) = v.trim().parse::<i64>() {
            sync_ports_state(&app.cfg, Some(n), None);
        }
    }
    audit(&app.cfg, "config_written", "", &ip,
        &format!("keys={} backup={}", values.len(), !backup.is_null()));
    ok_json(json!({"ok": true, "backup": backup, "note": "Applied on next proxy restart."}))
}

// ---------------------------------------------------------------------------
// Keys (routers/keys.py + services/key_service.py) — values never logged
// or echoed; audit carries counts/fingerprints only, as Python does.
// ---------------------------------------------------------------------------

fn resolve_key_provider(cfg: &Cfg, provider: &str) -> Result<String, Response> {
    if provider.trim().is_empty() {
        return Ok(active_provider(cfg));
    }
    let name = normalize_provider(provider);
    if name == "local" || !PROVIDERS.iter().any(|p| p.0 == name) {
        return Err(err(400, &format!("Unknown provider: '{provider}'")));
    }
    Ok(name)
}
fn provider_spec(name: &str) -> &'static (&'static str, &'static str, &'static str, &'static str, &'static str, &'static str, bool) {
    PROVIDERS.iter().find(|p| p.0 == name).unwrap_or(&PROVIDERS[0])
}
fn key_file(cfg: &Cfg, name: &str) -> PathBuf {
    let spec = provider_spec(name);
    if name == "openrouter" {
        let v = envs("ATLAS_OPENROUTER_KEYS_FILE", "");
        if !v.is_empty() {
            return PathBuf::from(v);
        }
        let v = envs("KEY_FILE", "");
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    } else if !spec.3.is_empty() {
        let v = envs(spec.3, "");
        if !v.is_empty() {
            return PathBuf::from(v);
        }
    }
    data_dir(cfg).join(spec.4)
}
fn require_key_pool(name: &str) -> Result<(), Response> {
    if !provider_spec(name).6 {
        return Err(err(400, &format!("{name} needs no API key; there is no key pool to change.")));
    }
    Ok(())
}
fn fingerprint(key: &str) -> String {
    let d = Sha256::digest(key.as_bytes());
    d.iter().take(6).map(|b| format!("{b:02x}")).collect()
}
fn key_lines(cfg: &Cfg, name: &str) -> Vec<String> {
    std::fs::read_to_string(key_file(cfg, name))
        .map(|t| t.lines().map(|l| l.to_string()).collect())
        .unwrap_or_default()
}
fn import_keys_impl(cfg: &Cfg, raw_keys: &[String], name: &str) -> Value {
    let spec = provider_spec(name);
    if !spec.6 {
        return json!({"added": 0, "duplicates": 0, "rejected": 0, "keyless": true,
            "error": format!("{} needs no API key; there is no key pool to import into.", spec.5)});
    }
    let prefix = spec.2;
    let mut existing: HashSet<String> = HashSet::new();
    for ln in key_lines(cfg, name) {
        let mut s = ln.trim().to_string();
        if s.starts_with('#') {
            s = s[1..].trim().to_string();
        }
        if !s.is_empty() {
            existing.insert(s);
        }
    }
    let mut candidates: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for raw in raw_keys {
        for piece in raw.replace(',', "\n").lines() {
            let s = piece.trim();
            if !s.is_empty() && !s.starts_with('#') && seen.insert(s.to_string()) {
                candidates.push(s.to_string());
            }
        }
    }
    let valid: Vec<&String> = candidates.iter()
        .filter(|k| prefix.is_empty() || k.starts_with(prefix)).collect();
    let new: Vec<&String> = valid.iter().cloned().filter(|k| !existing.contains(*k)).collect();
    if new.is_empty() {
        return json!({"added": 0, "duplicates": valid.len(),
            "rejected": candidates.len() - valid.len()});
    }
    let p = key_file(cfg, name);
    if let Some(parent) = p.parent() {
        let _ = std::fs::create_dir_all(parent);
        let _ = std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700));
    }
    let needs_nl = std::fs::read(&p).map(|b| !b.is_empty() && b[b.len() - 1] != b'\n').unwrap_or(false);
    let mut text = if needs_nl { "\n".to_string() } else { String::new() };
    text.push_str(&new.iter().map(|k| k.as_str()).collect::<Vec<_>>().join("\n"));
    text.push('\n');
    let write = (|| -> std::io::Result<()> {
        let mut f = std::fs::OpenOptions::new().create(true).append(true).open(&p)?;
        f.set_permissions(std::fs::Permissions::from_mode(0o600))?;
        f.write_all(text.as_bytes())?;
        f.sync_all()
    })();
    if write.is_err() {
        return json!({"added": 0, "duplicates": 0, "rejected": candidates.len(),
            "error": "could not write key file"});
    }
    let _ = std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o600));
    json!({"added": new.len(), "duplicates": valid.len() - new.len(),
        "rejected": candidates.len() - valid.len()})
}
fn set_key_enabled(cfg: &Cfg, fp: &str, enabled: bool, name: &str) -> bool {
    if !provider_spec(name).6 {
        return false;
    }
    let p = key_file(cfg, name);
    let Ok(text) = std::fs::read_to_string(&p) else { return false };
    let mut changed = false;
    let mut out: Vec<String> = Vec::new();
    for ln in text.lines() {
        let stripped = ln.trim();
        let body = if let Some(rest) = stripped.strip_prefix('#') { rest.trim() } else { stripped };
        if !body.is_empty() && fingerprint(body) == fp {
            if enabled && stripped.starts_with('#') {
                out.push(body.to_string());
                changed = true;
                continue;
            }
            if !enabled && !stripped.starts_with('#') {
                out.push(format!("#{ln}"));
                changed = true;
                continue;
            }
        }
        out.push(ln.to_string());
    }
    if !changed {
        return false;
    }
    if let Some(parent) = p.parent() {
        let _ = std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700));
    }
    atomic_write(&p, &format!("{}\n", out.join("\n")), 0o600).is_ok()
}
fn remove_key_impl(cfg: &Cfg, fp: &str, name: &str) -> bool {
    if !provider_spec(name).6 {
        return false;
    }
    let p = key_file(cfg, name);
    let Ok(text) = std::fs::read_to_string(&p) else { return false };
    let mut removed = false;
    let kept: Vec<&str> = text.lines().filter(|ln| {
        let stripped = ln.trim();
        let body = if let Some(rest) = stripped.strip_prefix('#') { rest.trim() } else { stripped };
        if !body.is_empty() && fingerprint(body) == fp {
            removed = true;
            false
        } else {
            true
        }
    }).collect();
    if !removed {
        return false;
    }
    if let Some(parent) = p.parent() {
        let _ = std::fs::set_permissions(parent, std::fs::Permissions::from_mode(0o700));
    }
    let body = if kept.is_empty() { String::new() } else { format!("{}\n", kept.join("\n")) };
    atomic_write(&p, &body, 0o600).is_ok()
}
async fn keys_import(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 10, 60, "/api/keys/import") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let name = match resolve_key_provider(&app.cfg, &s(&body, "provider")) { Ok(v) => v, Err(r) => return r };
    let keys: Vec<String> = body.get("keys").and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|k| k.as_str().map(|k| k.to_string())).collect())
        .unwrap_or_default();
    let result = import_keys_impl(&app.cfg, &keys, &name);
    if let Some(e) = result.get("error").and_then(|v| v.as_str()) {
        audit(&app.cfg, "keys_import_rejected", "", &ip, &e.chars().take(120).collect::<String>());
        return err(409, e);
    }
    audit(&app.cfg, "keys_imported", "", &ip,
        &format!("provider={name} added={} dup={}", result["added"], result["duplicates"]));
    let mut out = json!({"ok": true, "provider": name});
    if let (Some(o), Some(r)) = (out.as_object_mut(), result.as_object()) {
        for (k, v) in r {
            o.insert(k.clone(), v.clone());
        }
    }
    ok_json(out)
}
async fn keys_import_file(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 5, 60, "/api/keys/import-file") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let raw = s(&body, "path").trim().to_string();
    if raw.is_empty() {
        return err(400, "No path given");
    }
    let mut p = expand_home(&raw);
    if !p.is_absolute() {
        p = root(&app.cfg).join(p);
    }
    let p = match p.canonicalize() {
        Ok(v) => v,
        Err(_) => {
            // Distinguish outside-roots from missing like Python: it
            // resolves non-strict, checks roots, then is_file.
            let lexical = p.clone();
            let roots = [root(&app.cfg), PathBuf::from(home_dir())];
            if !roots.iter().any(|r| lexical.starts_with(r)) {
                return err(403, "Path is outside the allowed roots");
            }
            return err(404, "File not found");
        }
    };
    let roots = [root(&app.cfg).canonicalize().unwrap_or_else(|_| root(&app.cfg)),
                 PathBuf::from(home_dir()).canonicalize().unwrap_or_else(|_| PathBuf::from(home_dir()))];
    if !roots.iter().any(|r| p == *r || p.starts_with(r)) {
        return err(403, "Path is outside the allowed roots");
    }
    if !p.is_file() {
        return err(404, "File not found");
    }
    const MAX: u64 = 5 * 1024 * 1024;
    match std::fs::metadata(&p) {
        Ok(m) if m.len() > MAX => return err(413, "Key file is too large to import"),
        Ok(_) => {}
        Err(_) => return err(400, "Could not read key file"),
    }
    let bytes = match std::fs::read(&p) {
        Ok(v) => v,
        Err(_) => return err(400, "Could not read key file"),
    };
    if bytes.len() as u64 > MAX {
        return err(413, "Key file is too large to import");
    }
    let name = match resolve_key_provider(&app.cfg, &s(&body, "provider")) { Ok(v) => v, Err(r) => return r };
    let lines: Vec<String> = String::from_utf8_lossy(&bytes).lines().map(|l| l.to_string()).collect();
    let result = import_keys_impl(&app.cfg, &lines, &name);
    let file_name = p.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    if let Some(e) = result.get("error").and_then(|v| v.as_str()) {
        audit(&app.cfg, "keys_import_rejected", "", &ip, &e.chars().take(120).collect::<String>());
        return err(409, e);
    }
    audit(&app.cfg, "keys_imported_file", "", &ip,
        &format!("provider={name} file={file_name} added={} dup={}", result["added"], result["duplicates"]));
    let mut out = json!({"ok": true, "provider": name, "file": file_name});
    if let (Some(o), Some(r)) = (out.as_object_mut(), result.as_object()) {
        for (k, v) in r {
            o.insert(k.clone(), v.clone());
        }
    }
    ok_json(out)
}
async fn keys_remove(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 20, 60, "/api/keys/remove") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let name = match resolve_key_provider(&app.cfg, &s(&body, "provider")) { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_key_pool(&name) {
        return r;
    }
    let fp = s(&body, "fingerprint");
    if !remove_key_impl(&app.cfg, &fp, &name) {
        return err(404, "Key not found");
    }
    audit(&app.cfg, "key_removed", "", &ip, &format!("provider={name} fp={fp}"));
    ok_json(json!({"ok": true, "provider": name}))
}
async fn keys_toggle(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 30, 60, "/api/keys/toggle") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let name = match resolve_key_provider(&app.cfg, &s(&body, "provider")) { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_key_pool(&name) {
        return r;
    }
    let fp = s(&body, "fingerprint");
    let enabled = body.get("enabled").and_then(|v| v.as_bool()).unwrap_or(false);
    if !set_key_enabled(&app.cfg, &fp, enabled, &name) {
        return err(404, "Key not found or already in that state");
    }
    audit(&app.cfg, if enabled { "key_enabled" } else { "key_disabled" }, "", &ip,
        &format!("provider={name} fp={fp}"));
    ok_json(json!({"ok": true, "provider": name, "enabled": enabled,
        "note": "Keypool reloads on next proxy restart."}))
}
async fn keys_bulk_toggle(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 5, 60, "/api/keys/bulk-toggle") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let name = match resolve_key_provider(&app.cfg, &s(&body, "provider")) { Ok(v) => v, Err(r) => return r };
    if let Err(r) = require_key_pool(&name) {
        return r;
    }
    let enabled = body.get("enabled").and_then(|v| v.as_bool()).unwrap_or(false);
    let fps: Vec<String> = body.get("fingerprints").and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|k| k.as_str().map(|k| k.to_string())).collect())
        .unwrap_or_default();
    let changed = fps.iter().filter(|fp| set_key_enabled(&app.cfg, fp, enabled, &name)).count();
    audit(&app.cfg, "keys_bulk_toggled", "", &ip,
        &format!("provider={name} n={changed} enabled={enabled}"));
    ok_json(json!({"ok": true, "provider": name, "changed": changed}))
}

// ---------------------------------------------------------------------------
// Git mutations (routers/git.py + services/git_service.py)
// ---------------------------------------------------------------------------

struct GitErr(u16, String);
fn git_run(cwd: &str, args: &[&str], timeout_s: u64, write: bool) -> Result<CmdOut, GitErr> {
    let mut argv: Vec<String> = vec!["git".into(), "-C".into(), cwd.into()];
    argv.extend(args.iter().map(|a| a.to_string()));
    let mut env: Vec<(&str, &str)> = vec![
        ("GIT_TERMINAL_PROMPT", "0"), ("LC_ALL", "C"),
        ("GIT_PAGER", "cat"), ("PAGER", "cat"),
        ("GIT_EDITOR", "true"), ("EDITOR", "true"),
    ];
    if !write {
        env.push(("GIT_OPTIONAL_LOCKS", "0"));
    }
    run_cmd(&argv, None, timeout_s, 2_000_000, &env).map_err(|e| {
        if e.contains("timed out") {
            GitErr(504, format!("git {} timed out after {timeout_s}s", args.first().unwrap_or(&"")))
        } else if e.contains("not installed") {
            GitErr(500, "git is not installed on this machine".into())
        } else {
            GitErr(500, e)
        }
    })
}
fn display_path(path: &str) -> String {
    let home = home_dir();
    if path == home {
        return "~".into();
    }
    if let Some(rest) = path.strip_prefix(&format!("{}/", home.trim_end_matches('/'))) {
        return format!("~/{rest}");
    }
    path.into()
}
fn require_repo(raw: &str) -> Result<String, GitErr> {
    let path = validate_folder(raw).map_err(|e| GitErr(400, e))?;
    let out = git_run(&path, &["rev-parse", "--show-toplevel", "--is-inside-work-tree", "--git-dir"], 15, false)?;
    if out.rc != 0 {
        return Err(GitErr(400, format!("not a git repository: {}", display_path(&path))));
    }
    let text = String::from_utf8_lossy(&out.out).to_string();
    let lines: Vec<&str> = text.trim().lines().collect();
    if lines.len() < 2 || lines[1].trim() != "true" {
        return Err(GitErr(400, format!("not a git repository: {}", display_path(&path))));
    }
    let top = PathBuf::from(lines[0].trim());
    let top = top.canonicalize().map_err(|_| GitErr(400, format!("not a git repository: {}", display_path(&path))))?;
    Ok(top.to_string_lossy().into_owned())
}
struct GitStatus {
    head: Option<String>,
    upstream: Option<String>,
    detached: bool,
    unborn: bool,
    staged: usize,
    conflicts: usize,
    files: Vec<(String, Option<String>)>,
    remotes: Vec<String>,
    operation: Option<String>,
}
fn git_status(root: &str) -> Result<GitStatus, GitErr> {
    let out = git_run(root, &["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal"], 15, false)?;
    if out.rc != 0 && out.out.is_empty() {
        return Err(GitErr(500, {
            let t = tail_text(&out.err, 4000);
            if t.is_empty() { "git status failed".into() } else { t }
        }));
    }
    let mut st = GitStatus {
        head: None, upstream: None, detached: false, unborn: false,
        staged: 0, conflicts: 0, files: Vec::new(), remotes: Vec::new(), operation: None,
    };
    let fields: Vec<String> = out.out.split(|b| *b == 0)
        .map(|f| String::from_utf8_lossy(f).into_owned()).collect();
    let mut i = 0;
    while i < fields.len() {
        let rec = fields[i].clone();
        i += 1;
        if rec.is_empty() {
            continue;
        }
        if let Some(rest) = rec.strip_prefix("# ") {
            let (key, value) = rest.split_once(' ').unwrap_or((rest, ""));
            let value = value.trim();
            match key {
                "branch.oid" => st.unborn = value == "(initial)",
                "branch.head" => {
                    if value.starts_with("(detached") {
                        st.detached = true;
                    } else {
                        st.head = Some(value.to_string());
                    }
                }
                "branch.upstream" => {
                    if !value.is_empty() {
                        st.upstream = Some(value.to_string());
                    }
                }
                _ => {}
            }
            continue;
        }
        let kind = rec.chars().next().unwrap_or(' ');
        if kind == '1' || kind == '2' {
            let parts: Vec<&str> = rec.splitn(if kind == '1' { 9 } else { 10 }, ' ').collect();
            if parts.len() < if kind == '1' { 9 } else { 10 } {
                continue;
            }
            let xy = parts[1];
            let path = if kind == '1' { parts[8] } else { parts[9] }.to_string();
            let mut orig = None;
            if kind == '2' && i < fields.len() {
                orig = Some(fields[i].clone());
                i += 1;
            }
            if !matches!(xy.chars().next(), Some('.') | Some('?') | Some(' ')) {
                st.staged += 1;
            }
            st.files.push((path, orig));
        } else if kind == 'u' {
            st.conflicts += 1;
            let parts: Vec<&str> = rec.splitn(11, ' ').collect();
            if parts.len() >= 11 {
                st.files.push((parts[10].to_string(), None));
            }
        } else if kind == '?' {
            st.files.push((rec[2..].to_string(), None));
        }
    }
    if let Ok(out) = git_run(root, &["remote"], 15, false) {
        if out.rc == 0 {
            st.remotes = String::from_utf8_lossy(&out.out).lines()
                .map(|l| l.trim().to_string()).filter(|l| !l.is_empty()).take(20).collect();
        }
    }
    if let Ok(out) = git_run(root, &["rev-parse", "--git-dir"], 15, false) {
        if out.rc == 0 {
            let mut git_dir = PathBuf::from(String::from_utf8_lossy(&out.out).trim());
            if !git_dir.is_absolute() {
                git_dir = PathBuf::from(root).join(git_dir);
            }
            for (marker, label) in [("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"),
                ("rebase-apply", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"), ("REVERT_HEAD", "revert")] {
                if git_dir.join(marker).exists() {
                    st.operation = Some(label.into());
                    break;
                }
            }
        }
    }
    Ok(st)
}
fn validate_files(files: &[String]) -> Result<Vec<String>, GitErr> {
    if files.is_empty() {
        return Err(GitErr(400, "no files given".into()));
    }
    if files.len() > 500 {
        return Err(GitErr(400, "too many files in one request (max 500)".into()));
    }
    let mut out: Vec<String> = Vec::new();
    for raw in files {
        let f = raw.trim();
        if f.is_empty() || f.len() > 4096 || f.contains('\0') || f.starts_with('/') || f.starts_with('~')
            || f.split('/').any(|p| p.is_empty() || p == "." || p == "..")
        {
            return Err(GitErr(400, format!("invalid file path: '{raw}'")));
        }
        if !out.contains(&f.to_string()) {
            out.push(f.to_string());
        }
    }
    Ok(out)
}
fn git_mutate(root: &str, args: &[String], timeout_s: u64, what: &str) -> Result<String, GitErr> {
    let refs: Vec<&str> = args.iter().map(|a| a.as_str()).collect();
    let out = git_run(root, &refs, timeout_s, true)?;
    if out.rc != 0 {
        let detail = {
            let e = tail_text(&out.err, 4000);
            if !e.is_empty() { e } else {
                let o = tail_text(&out.out, 4000);
                if o.is_empty() { format!("git {what} failed") } else { o }
            }
        };
        return Err(GitErr(400, detail));
    }
    let o = tail_text(&out.out, 4000);
    Ok(if o.is_empty() { tail_text(&out.err, 4000) } else { o })
}
fn literal(files: &[String]) -> Vec<String> {
    files.iter().map(|f| format!(":(literal){f}")).collect()
}
fn stage_impl(path: &str, files: &[String], all: bool) -> Result<Value, GitErr> {
    let root = require_repo(path)?;
    if all {
        git_mutate(&root, &["add".into(), "-A".into(), "--".into(), ".".into()], 30, "add")?;
        return Ok(json!({"ok": true, "staged": "all"}));
    }
    let rels = validate_files(files)?;
    let st = git_status(&root)?;
    let mut targets = rels.clone();
    for (p, orig) in &st.files {
        if rels.contains(p) {
            if let Some(o) = orig {
                if !targets.contains(o) {
                    targets.push(o.clone());
                }
            }
        }
    }
    let mut args = vec!["add".to_string(), "--".to_string()];
    args.extend(literal(&targets));
    git_mutate(&root, &args, 30, "add")?;
    Ok(json!({"ok": true, "staged": rels}))
}
fn unstage_impl(path: &str, files: &[String], all: bool) -> Result<Value, GitErr> {
    let root = require_repo(path)?;
    let st = git_status(&root)?;
    if all {
        if st.unborn {
            git_mutate(&root, &["rm".into(), "-r".into(), "--cached".into(), "-q".into(), "--".into(), ".".into()], 30, "rm --cached")?;
        } else {
            git_mutate(&root, &["restore".into(), "--staged".into(), "--".into(), ".".into()], 30, "restore")?;
        }
        return Ok(json!({"ok": true, "unstaged": "all"}));
    }
    let rels = validate_files(files)?;
    let mut targets = rels.clone();
    for (p, orig) in &st.files {
        if rels.contains(p) {
            if let Some(o) = orig {
                if !targets.contains(o) {
                    targets.push(o.clone());
                }
            }
        }
    }
    let mut args: Vec<String> = if st.unborn {
        vec!["rm".into(), "--cached".into(), "-q".into(), "--".into()]
    } else {
        vec!["restore".into(), "--staged".into(), "--".into()]
    };
    args.extend(literal(&targets));
    git_mutate(&root, &args, 30, if st.unborn { "rm --cached" } else { "restore" })?;
    Ok(json!({"ok": true, "unstaged": rels}))
}
fn commit_impl(path: &str, message: &str) -> Result<Value, GitErr> {
    let root = require_repo(path)?;
    let msg = message.trim();
    if msg.is_empty() {
        return Err(GitErr(400, "commit message is empty".into()));
    }
    if msg.chars().count() > 4000 || msg.contains('\0') {
        return Err(GitErr(400, "commit message is too long".into()));
    }
    let st = git_status(&root)?;
    if st.conflicts > 0 {
        return Err(GitErr(400, "unresolved merge conflicts — resolve them before committing".into()));
    }
    if st.staged == 0 {
        return Err(GitErr(400, "nothing staged to commit".into()));
    }
    let output = git_mutate(&root, &["commit".into(), "-m".into(), msg.into()], 30, "commit")?;
    let hash = git_run(&root, &["rev-parse", "--short", "HEAD"], 15, false)
        .ok().filter(|o| o.rc == 0)
        .map(|o| String::from_utf8_lossy(&o.out).trim().to_string());
    Ok(json!({"ok": true, "output": output, "hash": hash}))
}
fn push_impl(path: &str, confirm: bool, set_upstream: bool) -> Result<Value, GitErr> {
    let root = require_repo(path)?;
    if !confirm {
        return Err(GitErr(400, "push requires explicit confirmation".into()));
    }
    let st = git_status(&root)?;
    if st.detached {
        return Err(GitErr(400, "detached HEAD — check out a branch before pushing".into()));
    }
    if st.unborn {
        return Err(GitErr(400, "no commits yet — commit before pushing".into()));
    }
    let head = st.head.clone().unwrap_or_default();
    let branch_ok = !head.is_empty()
        && head.chars().next().unwrap().is_ascii_alphanumeric()
        && head.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '/' | '-'));
    if !branch_ok {
        return Err(GitErr(400, format!("refusing to push unusual branch name: '{head}'")));
    }
    let args: Vec<String> = if st.upstream.is_some() {
        vec!["push".into()]
    } else if set_upstream {
        if st.remotes.is_empty() {
            return Err(GitErr(400, "no remotes configured — add a remote before pushing".into()));
        }
        let remote = if st.remotes.iter().any(|r| r == "origin") { "origin".to_string() } else { st.remotes[0].clone() };
        vec!["push".into(), "-u".into(), remote, head.clone()]
    } else {
        return Err(GitErr(400, format!("branch '{head}' has no upstream — confirm with set-upstream to push it to a remote")));
    };
    let output = git_mutate(&root, &args, 60, "push")?;
    Ok(json!({"ok": true, "output": if output.is_empty() { "push complete".into() } else { output },
        "branch": head, "upstream": st.upstream}))
}
fn pull_impl(path: &str) -> Result<Value, GitErr> {
    let root = require_repo(path)?;
    let st = git_status(&root)?;
    if st.detached {
        return Err(GitErr(400, "detached HEAD — check out a branch before pulling".into()));
    }
    if st.upstream.is_none() {
        return Err(GitErr(400, "branch has no upstream to pull from".into()));
    }
    if let Some(op) = &st.operation {
        return Err(GitErr(400, format!("a {op} is already in progress")));
    }
    let output = git_mutate(&root, &["pull".into(), "--ff-only".into()], 60, "pull")?;
    Ok(json!({"ok": true, "output": if output.is_empty() { "already up to date".into() } else { output }}))
}
async fn git_mutation(app: App, h: HeaderMap, ci: ConnectInfo<SocketAddr>, route: &'static str,
                      event: &'static str, detail: String,
                      f: impl FnOnce() -> Result<Value, GitErr> + Send + 'static) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 30, 60, route) { Ok(v) => v, Err(r) => return r };
    let cfg = app.cfg.clone();
    blocking(move || match f() {
        Ok(v) => {
            audit(&cfg, event, "", &ip, &detail);
            ok_json(v)
        }
        Err(GitErr(status, msg)) => {
            audit(&cfg, &format!("{event}_failed"), "", &ip,
                &format!("{detail} :: {}", msg.chars().take(200).collect::<String>()));
            err(status, &msg)
        }
    }).await
}
fn body_files(body: &Value) -> Vec<String> {
    body.get("files").and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|f| f.as_str().map(|f| f.to_string())).collect())
        .unwrap_or_default()
}
async fn git_stage(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let path = s(&body, "path");
    let files = body_files(&body);
    let all = body.get("all").and_then(|v| v.as_bool()).unwrap_or(false);
    let detail = format!("path={path} files={}", if all { "all".into() } else { files.len().to_string() });
    git_mutation(app, h, ci, "/api/git/stage", "git_stage", detail,
        move || stage_impl(&path, &files, all)).await
}
async fn git_unstage(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let path = s(&body, "path");
    let files = body_files(&body);
    let all = body.get("all").and_then(|v| v.as_bool()).unwrap_or(false);
    let detail = format!("path={path} files={}", if all { "all".into() } else { files.len().to_string() });
    git_mutation(app, h, ci, "/api/git/unstage", "git_unstage", detail,
        move || unstage_impl(&path, &files, all)).await
}
async fn git_commit(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let path = s(&body, "path");
    let message = s(&body, "message");
    let detail = format!("path={path}");
    git_mutation(app, h, ci, "/api/git/commit", "git_commit", detail,
        move || commit_impl(&path, &message)).await
}
async fn git_push(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let path = s(&body, "path");
    let confirm = body.get("confirm").and_then(|v| v.as_bool()).unwrap_or(false);
    let set_upstream = body.get("set_upstream").and_then(|v| v.as_bool()).unwrap_or(false);
    let detail = format!("path={path} set_upstream={set_upstream}");
    git_mutation(app, h, ci, "/api/git/push", "git_push", detail,
        move || push_impl(&path, confirm, set_upstream)).await
}
async fn git_pull(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let path = s(&body, "path");
    let detail = format!("path={path}");
    git_mutation(app, h, ci, "/api/git/pull", "git_pull", detail,
        move || pull_impl(&path)).await
}

// ---------------------------------------------------------------------------
// System writes (routers/system.py + config.py restart, system_service,
// runtime_service). Proxy lifecycle is native (crate::native runtime
// engine, runtime_pkg parity); dashboard unit via systemctl directly.
// ---------------------------------------------------------------------------

pub(crate) fn runtime_action(cfg: &Cfg, action: &str) -> Value {
    let spec = crate::native::proxy_spec(cfg, &root(cfg), &data_dir(cfg), &env_file(cfg));
    crate::native::runtime_action(&spec, action)
}
async fn system_restart(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 3, 60, "/api/system/restart") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    let cfg = app.cfg.clone();
    blocking(move || {
        let res = runtime_action(&cfg, "restart");
        let ok = res.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
        audit(&cfg, if ok { "proxy_restarted" } else { "proxy_restart_failed" }, "", &ip,
            res.get("message").and_then(|v| v.as_str()).unwrap_or(""));
        ok_json(res)
    }).await
}
fn systemctl_scope(unit: &str) -> Vec<String> {
    let argv = vec!["systemctl".into(), "--user".into(), "cat".into(), unit.into()];
    match run_cmd(&argv, None, 15, 64_000, &[]) {
        Ok(out) if out.rc == 0 => vec!["--user".into()],
        _ => vec![],
    }
}
fn systemctl_action(unit: &str, action: &str) -> Value {
    if !["start", "stop", "restart"].contains(&action) {
        return json!({"ok": false, "message": format!("action not allowed: {action}")});
    }
    let mut argv = vec!["systemctl".to_string()];
    argv.extend(systemctl_scope(unit));
    argv.push(action.into());
    argv.push(unit.into());
    match run_cmd(&argv, None, 20, 64_000, &[]) {
        Ok(out) => {
            let msg = tail_text(&[out.out.clone(), out.err.clone()].concat(), 4000);
            json!({"ok": out.rc == 0,
                "message": if msg.is_empty() { format!("{action} {unit}") } else { msg },
                "code": out.rc})
        }
        Err(e) => json!({"ok": false, "message": e, "code": 127}),
    }
}
async fn system_unit(State(app): State<App>, Path((unit, action)): Path<(String, String)>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 5, 60, "/api/system/{unit}/{action}") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if unit != "proxy" && unit != "dashboard" {
        return err(400, "Unknown unit");
    }
    if !["start", "stop", "restart"].contains(&action.as_str()) {
        return err(400, "Action not allowed");
    }
    let cfg = app.cfg.clone();
    blocking(move || {
        let res = if unit == "proxy" {
            runtime_action(&cfg, &action)
        } else {
            systemctl_action("atlas-dashboard.service", &action)
        };
        let ok = res.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
        let message = res.get("message").and_then(|v| v.as_str()).unwrap_or("").to_string();
        if !ok {
            audit(&cfg, &format!("{unit}_{action}_failed"), "", &ip, &message);
            return err(502, if message.is_empty() { "action failed" } else { &message });
        }
        audit(&cfg, &format!("{unit}_{action}"), "", &ip, &message);
        ok_json(res)
    }).await
}
async fn system_update(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 2, 300, "/api/system/update") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    let cfg = app.cfg.clone();
    blocking(move || {
        // system_service.apply_update: `atlas update`, 900s, never restarts proxy.
        let script = root(&cfg).join("atlas/bin/atlas");
        let argv = vec![venv_python(&cfg), script.to_string_lossy().into_owned(), "update".into()];
        let (rc, output) = match run_cmd(&argv, Some(&root(&cfg)), 900, 4_000_000, &[]) {
            Ok(out) => (out.rc, tail_text(&[out.out.clone(), out.err.clone()].concat(), 1_000_000)),
            Err(e) => (124, e),
        };
        let last = output.lines().last().unwrap_or("").to_string();
        if rc != 0 {
            audit(&cfg, "atlas_update_failed", "", &ip, &last);
            return err(502, "Update failed. See the dashboard log for details.");
        }
        audit(&cfg, "atlas_updated", "", &ip, &last);
        ok_json(json!({"ok": true, "code": rc, "output": output, "argv": ["update"]}))
    }).await
}
async fn system_port(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 3, 60, "/api/system/port") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let port = body.get("port").and_then(|v| v.as_i64()).unwrap_or(0);
    if !(1..=65535).contains(&port) {
        return err(400, "port must be between 1 and 65535");
    }
    let path = env_file(&app.cfg);
    if !path.exists() {
        return err(400, &format!("{} does not exist", path.display()));
    }
    let mut out: Vec<String> = Vec::new();
    let mut seen = false;
    for line in std::fs::read_to_string(&path).unwrap_or_default().lines() {
        if env_line(line).map(|(k, _)| k == "DASHBOARD_PORT").unwrap_or(false) {
            out.push(format!("DASHBOARD_PORT={port}"));
            seen = true;
        } else {
            out.push(line.to_string());
        }
    }
    if !seen {
        out.push(format!("DASHBOARD_PORT={port}"));
    }
    if let Err(e) = atomic_write(&path, &format!("{}\n", out.join("\n")), 0o600) {
        return err(500, &e.to_string());
    }
    sync_ports_state(&app.cfg, None, Some(port));
    audit(&app.cfg, "dashboard_port_changed", "", &ip, &port.to_string());
    ok_json(json!({"ok": true, "port": port, "note": "Applied on next dashboard restart."}))
}
fn copy_tree(src: &FsPath, dest: &FsPath) -> std::io::Result<()> {
    let meta = std::fs::symlink_metadata(src)?;
    if meta.file_type().is_symlink() {
        let target = std::fs::read_link(src)?;
        #[cfg(unix)]
        std::os::unix::fs::symlink(&target, dest)?;
        return Ok(());
    }
    if meta.is_dir() {
        std::fs::create_dir_all(dest)?;
        for entry in std::fs::read_dir(src)? {
            let entry = entry?;
            copy_tree(&entry.path(), &dest.join(entry.file_name()))?;
        }
        return Ok(());
    }
    std::fs::copy(src, dest)?;
    let _ = std::fs::set_permissions(dest, std::fs::Permissions::from_mode(0o600));
    Ok(())
}
fn backup_config(cfg: &Cfg, label: &str) -> Value {
    let backup_dir = cfg.data.join("backups");
    let _ = std::fs::create_dir_all(&backup_dir);
    let _ = std::fs::set_permissions(&backup_dir, std::fs::Permissions::from_mode(0o700));
    // Stamp like Python %Y%m%d_%H%M%S (UTC here; name only).
    let stamp = {
        let t = now();
        let days = t.div_euclid(86400);
        let secs = t.rem_euclid(86400);
        let (y, m, d) = civil_from_days(days);
        format!("{y:04}{m:02}{d:02}_{:02}{:02}{:02}", secs / 3600, (secs % 3600) / 60, secs % 60)
    };
    let slug: String = label.chars().filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-').take(32).collect();
    let mut dest = PathBuf::new();
    let mut allocated = false;
    for _ in 0..10 {
        let name = format!("{stamp}{}{}_{}", if slug.is_empty() { "" } else { "_" }, slug, &uid()[..6]);
        dest = backup_dir.join(name);
        if std::fs::create_dir(&dest).is_ok() {
            allocated = true;
            break;
        }
    }
    if !allocated {
        return json!({"ok": false, "backup": "", "copied": [],
            "error": "could not allocate a unique backup directory"});
    }
    let _ = std::fs::set_permissions(&dest, std::fs::Permissions::from_mode(0o700));
    let mut copied: Vec<String> = Vec::new();
    for src in [env_file(cfg), root(cfg).join("data/proxy_data")] {
        let is_link = std::fs::symlink_metadata(&src).map(|m| m.file_type().is_symlink()).unwrap_or(false);
        if is_link && !src.exists() {
            continue;
        }
        if src.exists() || is_link {
            let tgt = dest.join(src.file_name().unwrap_or_default());
            if copy_tree(&src, &tgt).is_ok() {
                copied.push(src.to_string_lossy().into_owned());
            }
        }
    }
    let keyfile = key_file(cfg, "openrouter");
    if keyfile.exists() || std::fs::symlink_metadata(&keyfile).is_ok() {
        let tgt = dest.join(keyfile.file_name().unwrap_or_default());
        if !tgt.exists() && std::fs::symlink_metadata(&tgt).is_err() && copy_tree(&keyfile, &tgt).is_ok() {
            copied.push(keyfile.to_string_lossy().into_owned());
        }
    }
    json!({"ok": true, "backup": dest.to_string_lossy(), "copied": copied})
}
fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}
async fn system_backup(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 3, 60, "/api/system/backup") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let label: String = s(&body, "label").trim().chars().take(32).collect();
    let cfg = app.cfg.clone();
    blocking(move || {
        let res = backup_config(&cfg, &label);
        let ok = res.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
        audit(&cfg, if ok { "config_backed_up" } else { "config_backup_failed" }, "", &ip,
            res.get("backup").and_then(|v| v.as_str()).unwrap_or(""));
        ok_json(res)
    }).await
}

// ---------------------------------------------------------------------------
// Harness verify/apply (routers/harness.py + harness_service). Verify
// is native (phase2::harness_verify_native, adapter probe+static
// parity). Apply still runs the CLI adapter layer in a subprocess:
// installers + per-adapter config orchestration/rollback for five
// harnesses is a remaining gap, not silently approximated here.
// ---------------------------------------------------------------------------

const HARNESSES: [&str; 5] = ["claude", "codex", "hermes", "opencode", "pi"];
const PY_HARNESS: &str = r#"
import sys, json
sys.path.insert(0, sys.argv[1])
from dashboard.api.services import harness_service
op, harness = sys.argv[2], sys.argv[3]
try:
    if op == "verify":
        print(json.dumps(harness_service.verify(harness), default=str))
    else:
        print(json.dumps(harness_service.apply(harness, install_missing=sys.argv[4] == "1"), default=str))
except Exception as exc:
    print(json.dumps({"__status": 502, "__error": str(exc)}))
"#;
fn install_state() -> &'static Mutex<Value> {
    static STATE: OnceLock<Mutex<Value>> = OnceLock::new();
    STATE.get_or_init(|| Mutex::new(json!({
        "running": false, "harness": "", "log": "", "ok": Value::Null,
        "started": 0.0, "finished": 0.0})))
}
async fn harness_verify(State(app): State<App>, Path(harness): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 10, 60, "/api/harness/{harness}/verify") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if !HARNESSES.contains(&harness.as_str()) {
        return err(404, "Unknown harness");
    }
    let app2 = app.clone();
    let cfg = app.cfg.clone();
    blocking(move || {
        let (ok, message) = crate::phase2::harness_verify_native(&app2, &harness);
        let res = json!({"ok": ok, "message": message, "harness": harness});
        audit(&cfg, "harness_verified", "", &ip,
            &format!("{harness}: {}", res.get("message").and_then(|v| v.as_str()).unwrap_or("").chars().take(120).collect::<String>()));
        ok_json(res)
    }).await
}
async fn harness_apply(State(app): State<App>, Path(harness): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 3, 60, "/api/harness/{harness}/apply") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    if !HARNESSES.contains(&harness.as_str()) {
        return err(404, "Unknown harness");
    }
    let install_missing = body.get("install_missing").and_then(|v| v.as_bool()).unwrap_or(true);
    {
        let mut state = install_state().lock().unwrap();
        if state.get("running").and_then(|v| v.as_bool()).unwrap_or(false) {
            let running = state.get("harness").and_then(|v| v.as_str()).unwrap_or("").to_string();
            return err(409, &format!("{running} is already running"));
        }
        *state = json!({"running": true, "harness": harness, "log": "", "ok": Value::Null,
            "started": now() as f64, "finished": 0.0});
    }
    let cfg = app.cfg.clone();
    let harness2 = harness.clone();
    std::thread::spawn(move || {
        let res = py_json(&cfg, PY_HARNESS,
            &[root(&cfg).to_string_lossy().into_owned(), "apply".into(), harness2,
              if install_missing { "1".into() } else { "0".into() }], 1800);
        let (ok, log) = match res {
            Ok(v) => (
                v.get("ok").and_then(|x| x.as_bool()).unwrap_or(false),
                v.get("log").and_then(|x| x.as_str()).unwrap_or("").to_string(),
            ),
            Err(_) => (false, "install failed".to_string()),
        };
        let mut state = install_state().lock().unwrap();
        if let Some(o) = state.as_object_mut() {
            o.insert("running".into(), json!(false));
            o.insert("ok".into(), json!(ok));
            o.insert("log".into(), json!(log));
            o.insert("finished".into(), json!(now() as f64));
        }
    });
    audit(&app.cfg, "harness_apply_started", "", &ip, &harness);
    let state = install_state().lock().unwrap().clone();
    ok_json(json!({"ok": true, "started": true, "harness": harness, "state": state}))
}

// ---------------------------------------------------------------------------
// Local models (routers/models.py local section +
// local_discovery_service). Load/unload/select/delete/runtime/probe/
// catalogue-update/get_job are native (below). Long install/benchmark
// work still runs as Rust-tracked jobs whose Python child prints
// progress JSON lines (cancel kills the child): downloads, hardware
// detection and the estimator are a remaining gap.
// ---------------------------------------------------------------------------

const PY_LOCAL_JOB: &str = r#"
import sys, json
sys.path.insert(0, sys.argv[1])
from dashboard.api.services import local_discovery_service as s
kind = sys.argv[2]
def progress(p, message=""):
    if isinstance(p, dict):
        message = message or str(p.get("message") or p.get("state") or "")
        p = p.get("fraction", p.get("progress", 0.0))
    try:
        frac = max(0.0, min(1.0, float(p)))
    except (TypeError, ValueError):
        frac = 0.0
    print(json.dumps({"progress": frac, "message": message}), flush=True)
import threading
cancel = threading.Event()
try:
    mgr = s._manager()
    if kind == "install_runtime":
        fn = s._first_attr(mgr, ("install_runtime", "install", "ensure_runtime", "update_runtime"))
        if fn is None:
            raise s.LocalDiscoveryError("Runtime manager does not support install_runtime yet.")
        profile = s.hardware().get("hardware")
        result = s._with_progress(fn, progress, cancel, ((), {"hardware": profile}), ((), {}))
    elif kind == "install_model":
        catalogue_id, quant = sys.argv[3], sys.argv[4]
        context, kv_quant = int(sys.argv[5]), sys.argv[6]
        fn = s._first_attr(mgr, ("install_model", "install", "download_model"))
        if fn is None:
            raise s.LocalDiscoveryError("Runtime manager does not support install_model yet.")
        entry = {"id": catalogue_id}
        cat_mod = s._load("catalogue")
        if cat_mod is not None:
            get_entry = s._first_attr(cat_mod, ("get_entry",))
            if get_entry is not None:
                try:
                    found = s._call(get_entry, ((catalogue_id,), {}))
                    if isinstance(found, dict) and found:
                        entry = found
                except Exception:
                    pass
        registry = s._registry_from_disk()
        if not registry.get("runtime"):
            rt_fn = s._first_attr(mgr, ("install_runtime",))
            if rt_fn is not None:
                progress(0.0, "installing managed runtime")
                s._with_progress(rt_fn, progress, cancel,
                                 ((), {"hardware": s.hardware().get("hardware")}), ((), {}))
        result = s._with_progress(
            fn, progress, cancel,
            ((entry, quant), {"context": context, "kv_quant": kv_quant}),
            ((catalogue_id, quant), {"context": context, "kv_quant": kv_quant}),
            ((), {"catalogue_id": catalogue_id, "quant": quant,
                  "context": context, "kv_quant": kv_quant}))
    elif kind == "benchmark":
        preset = sys.argv[3]
        fn = s._first_attr(mgr, ("benchmark", "run_benchmark", "bench"))
        if fn is None:
            raise s.LocalDiscoveryError("Runtime manager does not support benchmark yet.")
        result = s._with_progress(fn, progress, cancel, ((preset,), {}),
                                  ((), {"preset_name": preset}))
    else:
        raise s.LocalDiscoveryError("unknown job kind", 400)
    print(json.dumps({"result": s._plain(result)}, default=str), flush=True)
except s.LocalDiscoveryError as exc:
    print(json.dumps({"__status": exc.status, "__error": str(exc)}), flush=True)
except Exception as exc:
    print(json.dumps({"__status": 502, "__error": str(exc)}), flush=True)
"#;
struct LocalJob {
    view: Value,
    pid: u32,
}
fn local_jobs() -> &'static Mutex<HashMap<String, LocalJob>> {
    static JOBS: OnceLock<Mutex<HashMap<String, LocalJob>>> = OnceLock::new();
    JOBS.get_or_init(|| Mutex::new(HashMap::new()))
}
fn job_view(id: &str) -> Option<Value> {
    local_jobs().lock().unwrap().get(id).map(|j| j.view.clone())
}
fn start_local_job(cfg: &Cfg, kind: &str, label: &str, args: Vec<String>) -> Result<Value, Response> {
    // Fail fast like Python (manager must exist) before creating a job:
    // the child reports __status on its first line if not; we peek by
    // running a cheap manager probe first for install/benchmark kinds.
    let job_id = hex_id()[..12].to_string();
    let view = json!({
        "id": job_id, "kind": kind, "label": label, "state": "queued",
        "progress": 0.0, "message": "", "error": "",
        "created_at": now() as f64, "updated_at": now() as f64, "result": Value::Null,
    });
    let mut argv = vec![venv_python(cfg), "-c".into(), PY_LOCAL_JOB.into(),
        root(cfg).to_string_lossy().into_owned(), kind.into()];
    argv.extend(args);
    let mut child = Command::new(&argv[0]).args(&argv[1..])
        .current_dir(root(cfg))
        .env("PYTHONUNBUFFERED", "1").env("NO_COLOR", "1")
        .stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped())
        .spawn().map_err(|e| err(502, &e.to_string()))?;
    let pid = child.id();
    local_jobs().lock().unwrap().insert(job_id.clone(), LocalJob { view: view.clone(), pid });
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();
    let id2 = job_id.clone();
    std::thread::spawn(move || {
        let update = |f: &dyn Fn(&mut Map<String, Value>)| {
            if let Some(job) = local_jobs().lock().unwrap().get_mut(&id2) {
                if let Some(o) = job.view.as_object_mut() {
                    f(o);
                    o.insert("updated_at".into(), json!(now() as f64));
                }
            }
        };
        update(&|o| { o.insert("state".into(), json!("running")); });
        let mut final_result: Option<Value> = None;
        let mut failure: Option<String> = None;
        if let Some(out) = stdout {
            for line in BufReader::new(out).lines() {
                let Ok(line) = line else { break };
                let Ok(v) = serde_json::from_str::<Value>(&line) else { continue };
                if let Some(e) = v.get("__error").and_then(|x| x.as_str()) {
                    failure = Some(e.to_string());
                } else if v.get("result").is_some() {
                    final_result = Some(v.get("result").cloned().unwrap_or(Value::Null));
                } else if v.get("progress").is_some() {
                    let p = v.get("progress").cloned().unwrap_or(json!(0.0));
                    let m = v.get("message").and_then(|x| x.as_str()).unwrap_or("").to_string();
                    update(&move |o| {
                        if o.get("state").and_then(|x| x.as_str()) == Some("cancelling") {
                            return;
                        }
                        o.insert("state".into(), json!("running"));
                        o.insert("progress".into(), p.clone());
                        if !m.is_empty() {
                            o.insert("message".into(), json!(m.clone()));
                        }
                    });
                }
            }
        }
        let mut err_tail = String::new();
        if let Some(mut e) = stderr {
            let mut buf = Vec::new();
            let _ = e.read_to_end(&mut buf);
            err_tail = tail_text(&buf, 4000);
        }
        let status = child.wait();
        update(&move |o| {
            if o.get("state").and_then(|x| x.as_str()) == Some("cancelling") {
                o.insert("state".into(), json!("cancelled"));
                return;
            }
            if let Some(e) = &failure {
                o.insert("state".into(), json!("error"));
                o.insert("error".into(), json!(e.clone()));
                if !err_tail.is_empty() {
                    o.insert("log_excerpt".into(), json!(err_tail.clone()));
                }
                return;
            }
            match &final_result {
                Some(result) => {
                    let failed = result.get("ok").and_then(|x| x.as_bool()) == Some(false);
                    if let Some(m) = result.get("note").or_else(|| result.get("message")).and_then(|x| x.as_str()) {
                        o.insert("message".into(), json!(m));
                    }
                    o.insert("state".into(), json!(if failed { "error" } else { "ready" }));
                    o.insert("progress".into(), json!(1.0));
                    o.insert("result".into(), result.clone());
                    o.insert("error".into(), json!(if failed {
                        result.get("error").and_then(|x| x.as_str()).unwrap_or("")
                    } else { "" }));
                }
                None => {
                    o.insert("state".into(), json!("error"));
                    o.insert("error".into(), json!(if err_tail.is_empty() {
                        format!("job exited without a result ({:?})", status.as_ref().map(|s| s.code()))
                    } else { err_tail.clone() }));
                }
            }
        });
    });
    Ok(view)
}
async fn local_mutation(app: App, h: HeaderMap, ci: ConnectInfo<SocketAddr>, route: &'static str,
                        limit: i64, event: &'static str, detail: String,
                        f: impl FnOnce(&Cfg) -> Result<Value, Response> + Send + 'static) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, limit, 60, route) { Ok(v) => v, Err(r) => return r };
    let cfg = app.cfg.clone();
    blocking(move || match f(&cfg) {
        Ok(v) => {
            audit(&cfg, event, "", &ip, &detail);
            ok_json(v)
        }
        Err(r) => r,
    }).await
}
fn preset_of(body: &Value) -> Result<String, Response> {
    let preset = s(body, "preset_name").trim().to_string();
    if preset.is_empty() || preset == "default" {
        return Err(err(400, "preset_name is required"));
    }
    Ok(preset)
}
async fn local_runtime_install(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let _ = b;
    local_mutation(app, h, ci, "/api/models/local/runtime/install", 5,
        "local_runtime_install_started", "llama.cpp".into(),
        |cfg| start_local_job(cfg, "install_runtime", "Install managed runtime", vec![])).await
}
async fn local_install(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let catalogue_id = s(&body, "catalogue_id").trim().to_string();
    let quant = s(&body, "quant").trim().to_string();
    if catalogue_id.is_empty() || quant.is_empty() {
        // Auth still runs first in Python (_mutation before validation).
        let (_ip, _o) = match auth(&app, &h, ci, true, 5, 60, "/api/models/local/install") { Ok(v) => v, Err(r) => return r };
        return err(400, "catalogue_id and quant are required");
    }
    let context = body.get("context").and_then(|v| v.as_i64()).unwrap_or(32768);
    let kv_quant = {
        let k = s(&body, "kv_quant");
        if k.is_empty() { "q8_0".to_string() } else { k }
    };
    let detail = format!("{catalogue_id} {quant} ctx={context} kv={kv_quant}");
    let label = format!("Install {catalogue_id} ({quant})");
    local_mutation(app, h, ci, "/api/models/local/install", 5,
        "local_model_install_started", detail, move |cfg| {
            if !(1024..=1_048_576).contains(&context) {
                return Err(err(400, "context must be between 1024 and 1048576"));
            }
            if !["f16", "q8_0", "q4_0"].contains(&kv_quant.as_str()) {
                return Err(err(400, "kv_quant must be one of ['f16', 'q4_0', 'q8_0']"));
            }
            start_local_job(cfg, "install_model", &label,
                vec![catalogue_id, quant, context.to_string(), kv_quant])
        }).await
}
async fn local_job_get(State(app): State<App>, Path(job_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let (_ip, _owner) = match auth(&app, &h, ci, false, 120, 60, "/api/models/local/jobs/{job_id}") { Ok(v) => v, Err(r) => return r };
    if let Some(view) = job_view(&job_id) {
        return ok_json(json!({"job": view}));
    }
    // Manager-persisted job fallback (registry jobs; survives restart).
    let cfg = app.cfg.clone();
    blocking(move || match local_get_job_native(&cfg, &job_id) {
        Ok(v) => ok_json(v),
        Err(r) => r,
    }).await
}
async fn local_job_cancel(State(app): State<App>, Path(job_id): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let _ = b;
    let detail = job_id.clone();
    local_mutation(app, h, ci, "/api/models/local/jobs/{job_id}/cancel", 20,
        "local_job_cancelled", detail, move |_cfg| {
            let mut jobs = local_jobs().lock().unwrap();
            let Some(job) = jobs.get_mut(&job_id) else {
                return Err(err(404, &format!("Unknown job: {job_id}")));
            };
            let state = job.view.get("state").and_then(|v| v.as_str()).unwrap_or("").to_string();
            if ["ready", "done", "error", "cancelled", "failed"].contains(&state.as_str()) {
                return Ok(json!({"job": job.view.clone()}));
            }
            let pid = job.pid;
            if let Some(o) = job.view.as_object_mut() {
                o.insert("state".into(), json!("cancelling"));
                o.insert("updated_at".into(), json!(now() as f64));
            }
            let view = job.view.clone();
            drop(jobs);
            // Cooperative cancel is not shared with the child; terminate it.
            let _ = Command::new("kill").args(["-TERM", &pid.to_string()]).status();
            Ok(json!({"job": view}))
        }).await
}

// ---- Native local-model ops (RuntimeManager + service parity) ----
// Registry/preset/router/service semantics mirror
// atlas/bin/localmodels/runtime_manager.py and
// local_discovery_service.py. Install/benchmark jobs stay Python
// (downloads, hardware detection, estimator); everything else here
// no longer spawns a Python helper.
fn local_dir(cfg: &Cfg) -> PathBuf { data_dir(cfg).join("local_data") }
fn local_registry(cfg: &Cfg) -> Value {
    let raw = std::fs::read_to_string(local_dir(cfg).join("installed.json"))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| v.is_object())
        .unwrap_or(json!({}));
    let mut reg = raw;
    if reg.get("schema_version").is_none() { reg["schema_version"] = json!(1); }
    if reg.get("runtime").is_none() { reg["runtime"] = Value::Null; }
    if !reg["models"].is_array() { reg["models"] = json!([]); }
    if !reg["jobs"].is_array() { reg["jobs"] = json!([]); }
    reg
}
fn save_local_registry(cfg: &Cfg, reg: &Value) -> Result<(), String> {
    crate::native::write_json_atomic(&local_dir(cfg).join("installed.json"), reg)
        .map_err(|e| e.to_string())
}
fn safe_preset_id(v: &str) -> Result<String, String> {
    let ok = !v.is_empty() && v.len() <= 128 && !v.contains("..")
        && v.chars().next().map(|c| c.is_ascii_alphanumeric()).unwrap_or(false)
        && v.chars().all(|c| c.is_ascii_alphanumeric() || "._-".contains(c));
    if ok { Ok(v.to_string()) } else {
        Err(format!("unsafe preset_name: '{v}'"))
    }
}
fn local_preset_or_err(cfg: &Cfg, preset: &str) -> Result<Value, String> {
    let preset = safe_preset_id(preset)?;
    local_registry(cfg)["models"].as_array().cloned().unwrap_or_default()
        .into_iter()
        .find(|m| s(m, "preset_name") == preset)
        .ok_or_else(|| format!("model not installed: {preset}"))
}
fn local_port(cfg: &Cfg) -> i64 {
    let mut reg = local_registry(cfg);
    let port = reg["runtime"]["port"].as_i64().filter(|n| *n > 0)
        .or_else(|| reg["port"].as_i64().filter(|n| *n > 0));
    if let Some(p) = port { return p; }
    let p = std::net::TcpListener::bind("127.0.0.1:0")
        .ok()
        .and_then(|l| l.local_addr().ok())
        .map(|a| a.port() as i64)
        .unwrap_or(0);
    if p > 0 {
        reg["port"] = json!(p);
        if reg["runtime"].is_object() { reg["runtime"]["port"] = json!(p); }
        let _ = save_local_registry(cfg, &reg);
    }
    p
}
fn local_base_url(cfg: &Cfg) -> String {
    format!("http://127.0.0.1:{}/v1", local_port(cfg))
}
fn local_api_key(cfg: &Cfg) -> String {
    std::fs::read_to_string(local_dir(cfg).join("api_keys.txt"))
        .unwrap_or_default().lines().next().unwrap_or("").trim().to_string()
}
fn ensure_local_api_key(cfg: &Cfg) -> Result<PathBuf, String> {
    let dir = local_dir(cfg);
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let path = dir.join("api_keys.txt");
    let existing = std::fs::read_to_string(&path).unwrap_or_default();
    if existing.trim().is_empty() {
        let key = format!("{}-{}", uid(), uid());
        std::fs::write(&path, format!("{key}\n")).map_err(|e| e.to_string())?;
    }
    let _ = std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600));
    Ok(path)
}
fn write_local_preset(cfg: &Cfg) -> Result<PathBuf, String> {
    let reg = local_registry(cfg);
    let models_root = local_dir(cfg).join("models");
    let models_root_canon = models_root.canonicalize()
        .unwrap_or_else(|_| models_root.clone());
    let mut lines: Vec<String> = Vec::new();
    for m in reg["models"].as_array().cloned().unwrap_or_default() {
        let preset = safe_preset_id(&s(&m, "preset_name"))?;
        let files = m["files"].as_array().cloned().unwrap_or_default();
        if files.is_empty() { continue; }
        let model_path = if !s(&m, "external_path").is_empty() {
            PathBuf::from(s(&m, "external_path"))
        } else {
            let rel = files[0].as_str().unwrap_or("");
            let cand = local_dir(cfg).join(rel);
            let canon = cand.canonicalize().unwrap_or(cand);
            if !canon.starts_with(&models_root_canon) {
                return Err(format!("model path escapes models dir: {rel}"));
            }
            canon
        };
        if model_path.to_string_lossy().contains(['\r', '\n']) {
            return Err("model path contains a newline; refusing to write preset INI".into());
        }
        let ctx = m["context"].as_i64().filter(|n| *n != 0).unwrap_or(32768)
            .clamp(512, 1_048_576);
        let adv = &m["advanced"];
        let kv_raw = if !s(adv, "kv_quant").is_empty() { s(adv, "kv_quant") }
            else if !s(&m, "kv_quant").is_empty() { s(&m, "kv_quant") }
            else { "q8_0".into() };
        let kv = kv_raw.to_lowercase();
        if !["f16", "q8_0", "q5_0", "q5_1", "q4_0", "q4_1"].contains(&kv.as_str()) {
            return Err(format!("bad kv_quant in registry: '{kv}'"));
        }
        lines.push(format!("[{preset}]"));
        lines.push(format!("model = {}", model_path.display()));
        lines.push(format!("ctx-size = {ctx}"));
        let ngl = adv.get("gpu_layers").cloned()
            .unwrap_or_else(|| m.get("n_gpu_layers").cloned().unwrap_or(json!(999)));
        if ngl.as_str() != Some("auto") {
            lines.push(format!("n-gpu-layers = {}",
                ngl.as_i64().unwrap_or(999).clamp(0, 999)));
        }
        lines.push(format!("cache-type-k = {kv}"));
        lines.push(format!("cache-type-v = {kv}"));
        if let Some(th) = adv["cpu_threads"].as_i64().filter(|n| *n != 0) {
            lines.push(format!("threads = {}", th.clamp(1, 256)));
        }
        if let Some(bs) = adv["batch_size"].as_i64().filter(|n| *n != 0) {
            lines.push(format!("batch-size = {}", bs.clamp(32, 8192)));
        }
        let flash = {
            let f = s(adv, "flash_attention");
            if f.is_empty() { "auto".into() } else { f.to_lowercase() }
        };
        if !["auto", "on", "off"].contains(&flash.as_str()) {
            return Err(format!("bad flash_attention in registry: '{flash}'"));
        }
        if flash != "auto" {
            lines.push(format!("flash-attn = {flash}"));
        }
        lines.push("parallel = 1".into());
        let mmproj = s(&m, "mmproj_file");
        if !mmproj.is_empty() {
            let cand = local_dir(cfg).join(&mmproj);
            let canon = cand.canonicalize().unwrap_or(cand);
            if !canon.starts_with(&models_root_canon) {
                return Err(format!("mmproj path escapes models dir: {mmproj}"));
            }
            if canon.to_string_lossy().contains(['\r', '\n']) {
                return Err("mmproj path contains a newline; refusing to write preset INI".into());
            }
            lines.push(format!("mmproj = {}", canon.display()));
        }
        lines.push(String::new());
    }
    std::fs::create_dir_all(local_dir(cfg)).map_err(|e| e.to_string())?;
    let path = local_dir(cfg).join("models-preset.ini");
    std::fs::write(&path, lines.join("\n")).map_err(|e| e.to_string())?;
    Ok(path)
}
fn llama_spec(cfg: &Cfg) -> Result<crate::native::ServiceSpec, String> {
    let reg = local_registry(cfg);
    let runtime = &reg["runtime"];
    let binary = s(runtime, "binary");
    if binary.is_empty() {
        return Err("llama.cpp runtime not installed — install_runtime() first".into());
    }
    let preset_file = write_local_preset(cfg)?;
    let key_file = ensure_local_api_key(cfg)?;
    let port = local_port(cfg);
    let argv = vec![binary, "--host".into(), "127.0.0.1".into(),
        "--port".into(), port.to_string(),
        "--models-preset".into(), preset_file.to_string_lossy().into_owned(),
        "--models-max".into(), "1".into(),
        "--api-key-file".into(), key_file.to_string_lossy().into_owned()];
    let cwd = {
        let p = s(runtime, "path");
        if p.is_empty() { local_dir(cfg) } else { PathBuf::from(p) }
    };
    Ok(crate::native::ServiceSpec {
        name: "atlas-local-llama".into(),
        argv: argv.clone(),
        cwd,
        env: vec![],
        pid_file: Some(local_dir(cfg).join("run.pid")),
        log_file: Some(local_dir(cfg).join("logs/llama-server.log")),
        session_name: "atlas-local-llama".into(),
        unit_name: "atlas-local-llama.service".into(),
        identity_markers: vec!["llama-server".into()],
        choice_file: Some(local_dir(cfg).join("runtime_choice.json")),
        manual_hint: format!("Run llama-server manually: {}", argv.join(" ")),
        env_file_port: None,
    })
}
fn local_health(cfg: &Cfg, timeout_s: f64) -> (bool, String) {
    let port = local_port(cfg);
    if port == 0 { return (false, "no port".into()); }
    crate::native::check_health(&format!("http://127.0.0.1:{port}/health"), timeout_s)
}
fn local_log_excerpt(cfg: &Cfg) -> String {
    let text = std::fs::read_to_string(
        local_dir(cfg).join("logs/llama-server.log")).unwrap_or_default();
    let lines: Vec<&str> = text.lines().collect();
    let tail = &lines[lines.len().saturating_sub(50)..];
    let joined = tail.join("\n");
    joined.chars().rev().take(4000).collect::<String>()
        .chars().rev().collect()
}
fn local_runtime_status(cfg: &Cfg) -> Value {
    let reg = local_registry(cfg);
    let runtime = reg["runtime"].clone();
    let mut out = json!({"runtime": runtime,
        "models": reg["models"], "active_preset": reg["active_preset"],
        "jobs": reg["jobs"], "running": false, "healthy": false,
        "base_url": Value::Null, "port": Value::Null});
    if !runtime.is_object() {
        out["message"] = json!("runtime not installed");
        return out;
    }
    let port = local_port(cfg);
    out["port"] = json!(port);
    out["base_url"] = json!(local_base_url(cfg));
    match llama_spec(cfg) {
        Ok(spec) => {
            let (running, message, _mode, _session) =
                crate::native::runtime_status(&spec);
            out["running"] = json!(running);
            out["message"] = json!(message);
        }
        Err(e) => { out["message"] = json!(e); }
    }
    let healthy = local_health(cfg, 0.6).0;
    out["healthy"] = json!(healthy);
    if healthy {
        if let Ok(v) = local_router(cfg, "GET", "/models", None) {
            out["router_models"] = v;
        }
    }
    out
}
fn local_router(cfg: &Cfg, method: &str, path: &str, body: Option<Value>)
    -> Result<Value, String> {
    let port = local_port(cfg);
    let url = format!("http://127.0.0.1:{port}{path}");
    let mut headers = vec![("Content-Type".to_string(), "application/json".to_string())];
    let key = local_api_key(cfg);
    if !key.is_empty() {
        headers.push(("Authorization".to_string(), format!("Bearer {key}")));
    }
    let bytes = body.as_ref().map(|b| serde_json::to_vec(b).unwrap_or_default());
    let (status, _h, raw) = crate::native::http_request(
        method, &url, &headers, bytes.as_deref(), 120, 4_000_000)?;
    if !(200..300).contains(&status) {
        return Err(format!("HTTP {status}: {}",
            String::from_utf8_lossy(&raw).chars().take(300).collect::<String>()));
    }
    if raw.is_empty() { return Ok(json!({})); }
    serde_json::from_slice(&raw).map_err(|e| e.to_string())
}
fn local_load_native(cfg: &Cfg, preset: &str, load: bool) -> Result<Value, Response> {
    let result = (|| -> Result<Value, String> {
        local_preset_or_err(cfg, preset)?;
        local_router(cfg, "POST",
            if load { "/models/load" } else { "/models/unload" },
            Some(json!({"model": preset})))
    })();
    match result {
        Ok(mut v) => {
            if !v.is_object() { v = json!({}); }
            let ok = v.get("ok").and_then(|x| x.as_bool()).unwrap_or(true);
            v["ok"] = json!(ok);
            v["preset_name"] = json!(preset);
            Ok(v)
        }
        Err(e) => Ok(json!({"ok": false, "preset_name": preset,
            "error": e, "log_excerpt": local_log_excerpt(cfg)})),
    }
}
fn local_start_native(cfg: &Cfg) -> Result<Value, String> {
    let spec = llama_spec(cfg)?;
    let port = local_port(cfg);
    let health = format!("http://127.0.0.1:{port}/health");
    let (mode, ok, message) = crate::native::install_service(&spec, Some(&health));
    Ok(json!({"ok": ok, "mode": mode, "message": message,
        "base_url": local_base_url(cfg), "port": port}))
}
fn local_runtime_native(cfg: &Cfg, action: &str) -> Result<Value, Response> {
    let result: Result<Value, String> = match action {
        "start" => local_start_native(cfg),
        "stop" => llama_spec(cfg).map(|spec| {
            let v = crate::native::runtime_action(&spec, "stop");
            json!({"ok": v["ok"], "message": v["message"]})
        }),
        "restart" => {
            let _ = llama_spec(cfg).map(|spec| {
                crate::native::runtime_action(&spec, "stop")
            });
            local_start_native(cfg)
        }
        _ => return Err(err(400, &format!("Unknown runtime action: {action}"))),
    };
    match result {
        Ok(mut v) => {
            let ok = v.get("ok").and_then(|x| x.as_bool()).unwrap_or(true);
            v["ok"] = json!(ok);
            v["action"] = json!(action);
            v["runtime"] = local_runtime_status(cfg);
            if !ok {
                v["log_excerpt"] = json!(local_log_excerpt(cfg));
            }
            Ok(v)
        }
        Err(e) => Ok(json!({"ok": false, "action": action, "error": e,
            "runtime": local_runtime_status(cfg),
            "log_excerpt": local_log_excerpt(cfg)})),
    }
}
fn local_config_raw(cfg: &Cfg) -> Value {
    std::fs::read_to_string(local_dir(cfg).join("config.json"))
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| v.is_object())
        .unwrap_or(json!({}))
}
fn save_local_config(cfg: &Cfg, v: &Value) -> Result<(), String> {
    crate::native::write_json_atomic(&local_dir(cfg).join("config.json"), v)
        .map_err(|e| e.to_string())
}
fn local_env_overrides() -> Value {
    let mut vars = Map::new();
    for name in ["ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL", "ATLAS_LOCAL_API_KEY"] {
        let v = envs(name, "");
        if !v.is_empty() {
            vars.insert(name.into(),
                if name.ends_with("API_KEY") { json!(true) } else { json!(v) });
        }
    }
    let active = !vars.is_empty();
    let warning = if active {
        let mut names: Vec<String> = vars.keys().cloned().collect();
        names.sort();
        format!("Env override active: {} — stored local config is ignored until the env var is unset.",
            names.join(", "))
    } else { String::new() };
    json!({"active": active, "vars": vars, "warning": warning})
}
fn local_installed_view(cfg: &Cfg) -> Value {
    let reg = local_registry(cfg);
    let models: Vec<Value> = reg["models"].as_array().cloned().unwrap_or_default()
        .into_iter()
        .filter(|m| {
            let p = s(m, "preset_name");
            !p.is_empty() && p != "default"
        })
        .collect();
    let disk: i64 = models.iter()
        .map(|m| m["size_bytes"].as_i64().unwrap_or(0)).sum();
    let raw_cfg = local_config_raw(cfg);
    let (active_source, custom, managed) =
        if raw_cfg.get("custom").is_some() || raw_cfg.get("managed").is_some()
            || raw_cfg.get("active_source").is_some() {
            let a = s(&raw_cfg, "active_source");
            (if a == "managed" { a } else { "custom".into() },
             raw_cfg["custom"].clone(), raw_cfg["managed"].clone())
        } else {
            ("custom".into(), raw_cfg.clone(), json!({}))
        };
    let slot = |v: &Value| json!({
        "base_url": s(v, "base_url"), "model": s(v, "model"),
        "has_api_key": !s(v, "api_key").is_empty()
            || (!s(v, "base_url").is_empty() && !s(v, "api_key_ref").is_empty()),
        "runtime_version": v.get("runtime_version").cloned().unwrap_or(Value::Null)});
    let (c, m) = (slot(&custom), slot(&managed));
    let act = if active_source == "managed" { &m } else { &c };
    json!({"ok": true, "available": true, "error": "",
        "models": models, "count": models.len(),
        "disk_total_bytes": disk,
        "runtime": local_runtime_status(cfg),
        "config": {"active_source": active_source, "custom": c, "managed": m,
            "base_url": act["base_url"], "model": act["model"],
            "has_api_key": act["has_api_key"],
            "env_overrides": local_env_overrides()},
        "env_overrides": local_env_overrides()})
}
fn local_delete_native(cfg: &Cfg, preset: &str) -> Result<Value, Response> {
    let result = (|| -> Result<Value, String> {
        let record = local_preset_or_err(cfg, preset)?;
        let _ = local_router(cfg, "POST", "/models/unload",
            Some(json!({"model": preset})));
        let external = !s(&record, "external_path").is_empty();
        let mut reclaimed: i64 = 0;
        if !external {
            let mut all_files: Vec<String> = record["files"].as_array()
                .cloned().unwrap_or_default().iter()
                .filter_map(|v| v.as_str().map(|x| x.to_string())).collect();
            if !s(&record, "mmproj_file").is_empty() {
                all_files.push(s(&record, "mmproj_file"));
            }
            let mut shared: HashSet<String> = HashSet::new();
            for m in local_registry(cfg)["models"].as_array()
                .cloned().unwrap_or_default() {
                if s(&m, "preset_name") == preset { continue; }
                for f in m["files"].as_array().cloned().unwrap_or_default() {
                    if let Some(x) = f.as_str() { shared.insert(x.to_string()); }
                }
                if !s(&m, "mmproj_file").is_empty() {
                    shared.insert(s(&m, "mmproj_file"));
                }
            }
            let models_root = local_dir(cfg).join("models");
            let root_canon = models_root.canonicalize()
                .unwrap_or_else(|_| models_root.clone());
            for rel in all_files.iter().filter(|r| !shared.contains(*r)) {
                let cand = local_dir(cfg).join(rel);
                let canon = cand.canonicalize().unwrap_or(cand.clone());
                if !canon.starts_with(&root_canon) {
                    return Err(format!("refusing delete outside models dir: {rel}"));
                }
                for victim in [canon.clone(),
                    canon.with_file_name(format!("{}.part",
                        canon.file_name().unwrap_or_default().to_string_lossy()))] {
                    if victim.exists() {
                        reclaimed += victim.metadata().map(|m| m.len() as i64)
                            .unwrap_or(0);
                        std::fs::remove_file(&victim)
                            .map_err(|e| e.to_string())?;
                    }
                }
            }
        }
        let mut reg = local_registry(cfg);
        let was_active = s(&reg, "active_preset") == preset;
        reg["models"] = json!(reg["models"].as_array().cloned()
            .unwrap_or_default().into_iter()
            .filter(|m| s(m, "preset_name") != preset).collect::<Vec<_>>());
        if was_active { reg["active_preset"] = Value::Null; }
        save_local_registry(cfg, &reg)?;
        write_local_preset(cfg)?;
        let mut cleared = false;
        if was_active {
            let mut raw = local_config_raw(cfg);
            if s(&raw["managed"], "model") == preset {
                let base = s(&raw["managed"], "base_url");
                raw["managed"]["base_url"] = json!(base);
                raw["managed"]["model"] = json!("");
                if s(&raw, "active_source") == "managed" {
                    raw["active_source"] = json!("custom");
                }
                save_local_config(cfg, &raw)?;
                cleared = true;
            }
        }
        Ok(json!({"removed": preset, "reclaimed_bytes": reclaimed,
            "external_file_kept": external, "was_active": was_active,
            "managed_slot_cleared": cleared}))
    })();
    match result {
        Ok(v) => Ok(json!({"ok": true, "preset_name": preset,
            "result": v, "installed": local_installed_view(cfg)})),
        Err(e) => Err(err(502, &format!("Could not delete {preset}: {e}"))),
    }
}
async fn models_switch(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    // Python routers/models.py switch parity: session + CSRF, 5/min,
    // write runtime_provider.json, hot-apply in proxy, restart fallback.
    let (ip, _owner) = match auth(&app, &h, ci, true, 5, 60, "/api/models/switch") {
        Ok(v) => v,
        Err(r) => return r,
    };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let provider = normalize_provider(&s(&body, "provider"));
    let model = s(&body, "model").trim().to_string();
    if model.is_empty() {
        return err(400, "Pick a model first");
    }
    if !provider_names().contains(&provider) {
        return err(400, &format!("Unknown provider: {provider}"));
    }
    let cfg = app.cfg.clone();
    blocking(move || {
        let result = model_switch_native(&cfg, &provider, &model);
        if result["ok"].as_bool() != Some(true) {
            audit(&cfg, "model_switch_failed", "", &ip,
                  &format!("{provider} -> {model}"));
            let detail = result["restart"].as_str()
                .filter(|v| !v.is_empty())
                .or_else(|| result["error"].as_str().filter(|v| !v.is_empty()))
                .unwrap_or("restart failed");
            return err(502, detail);
        }
        audit(&cfg, "model_switched", "", &ip,
              &format!("{provider} -> {model}"));
        ok_json(result)
    }).await
}
fn model_switch_native(cfg: &Cfg, provider: &str, model: &str) -> Value {
    // model_service.switch parity: merge-write runtime_provider.json,
    // poll proxy root for hot switch (12s), restart only as fallback.
    let file = root(cfg).join("data/proxy_data/runtime_provider.json");
    let mut existing = std::fs::read_to_string(&file).ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| v.is_object()).unwrap_or(json!({}));
    existing["provider"] = json!(provider);
    existing["model"] = json!(model);
    existing["selected_at"] = json!(now());
    if let Some(parent) = file.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    if let Err(e) = atomic_write(&file,
        &format!("{}\n", serde_json::to_string_pretty(&existing)
            .unwrap_or_default()), 0o600) {
        return json!({"ok": false, "provider": provider, "model": model,
            "written": existing, "hot_switched": false, "restart": "",
            "error": format!("Could not write runtime_provider.json: {e}")});
    }
    let port = crate::native::env_file_port(&env_file(cfg), "LISTEN_PORT")
        .unwrap_or(8788);
    let deadline = Instant::now() + Duration::from_secs(12);
    let mut hot = false;
    loop {
        match crate::native::http_request("GET",
            &format!("http://127.0.0.1:{port}/"), &[], None, 3, 262_144) {
            Ok((200, _h, raw)) => {
                let info: Value = serde_json::from_slice(&raw)
                    .unwrap_or(json!({}));
                if s(&info, "provider") == provider
                    && (model.is_empty() || s(&info, "default_model") == model) {
                    hot = true;
                    break;
                }
            }
            _ => break, // unreachable: restart fallback immediately
        }
        if Instant::now() >= deadline { break; }
        std::thread::sleep(Duration::from_millis(400));
    }
    let paid = PROVIDERS.iter()
        .any(|p| p.0 == provider && p.1 == "paid");
    if hot {
        return json!({"ok": true, "provider": provider, "model": model,
            "written": existing, "hot_switched": true, "restart": "",
            "note": if paid {
                "PAID TIER: usage billed to your provider account; switched live, no proxy restart"
            } else {
                "switched live, no proxy restart"
            }});
    }
    let restart = runtime_action(cfg, "restart");
    json!({"ok": restart["ok"].as_bool().unwrap_or(false),
        "provider": provider, "model": model, "written": existing,
        "hot_switched": false,
        "restart": restart["message"].as_str().unwrap_or(""),
        "note": if paid {
            "PAID TIER: usage billed to your provider account; runtime_provider.json written; proxy restarted"
        } else {
            "runtime_provider.json written; proxy restarted"
        }})
}
fn local_select_native(cfg: &Cfg, preset: &str) -> Result<Value, Response> {
    let reg = local_registry(cfg);
    let found = reg["models"].as_array().cloned().unwrap_or_default()
        .iter().any(|m| s(m, "preset_name") == preset);
    if !found {
        return Err(err(404,
            &format!("{preset} is not installed as a managed model.")));
    }
    let runtime = local_runtime_status(cfg);
    let mut base_url = s(&runtime, "base_url");
    if base_url.is_empty() {
        if let Some(p) = runtime["port"].as_i64().filter(|n| *n > 0) {
            base_url = format!("http://127.0.0.1:{p}/v1");
        }
    }
    if base_url.is_empty() {
        base_url = s(&local_config_raw(cfg)["managed"], "base_url");
    }
    if base_url.is_empty() {
        return Err(err(502,
            "Managed runtime has no known port yet — install/start the runtime first, then select the model."));
    }
    // Manager select: start if unhealthy, load, register managed slot.
    let mut load_note = String::new();
    if !local_health(cfg, 0.6).0 {
        if let Err(e) = local_start_native(cfg) {
            load_note = format!("Load failed: {e}");
        }
    }
    if load_note.is_empty() {
        if let Err(e) = local_router(cfg, "POST", "/models/load",
            Some(json!({"model": preset}))) {
            load_note = format!("Load failed: {e}");
        }
    }
    let _ = ensure_local_api_key(cfg);
    let mut raw = local_config_raw(cfg);
    if raw.get("custom").is_none() && raw.get("managed").is_none()
        && raw.get("active_source").is_none() && !raw.as_object().map(|o| o.is_empty()).unwrap_or(true) {
        // Legacy flat shape: preserve as custom slot.
        let legacy = raw.clone();
        raw = json!({"custom": legacy, "managed": {},
                     "active_source": "custom"});
    }
    raw["managed"] = json!({"base_url": base_url, "model": preset,
        "api_key_ref": "api_keys.txt",
        "runtime_version": reg["runtime"]["version"].clone()});
    raw["active_source"] = json!("managed");
    if let Err(e) = save_local_config(cfg, &raw) {
        return Err(err(502, &e));
    }
    let mut reg2 = local_registry(cfg);
    reg2["active_preset"] = json!(preset);
    let _ = save_local_registry(cfg, &reg2);
    let switch = model_switch_native(cfg, "local", preset);
    let env = local_env_overrides();
    let warning = {
        let w = s(&env, "warning");
        if w.is_empty() { load_note } else { w }
    };
    Ok(json!({"ok": switch["ok"].as_bool().unwrap_or(false),
        "preset_name": preset, "active_source": "managed",
        "base_url": base_url, "switch": switch,
        "env_overrides": env, "warning": warning}))
}
fn local_probe_native(cfg: &Cfg, preset: &str) -> Result<Value, Response> {
    if let Err(e) = local_preset_or_err(cfg, preset) {
        return Ok(json!({"ok": false, "preset_name": preset,
            "passed": false, "error": e,
            "log_excerpt": local_log_excerpt(cfg)}));
    }
    if !local_health(cfg, 0.6).0 {
        match local_start_native(cfg) {
            Ok(v) if v["ok"].as_bool() == Some(true) => {}
            Ok(v) => return Ok(json!({"ok": false, "preset_name": preset,
                "passed": false,
                "error": format!("runtime failed to start: {v}")})),
            Err(e) => return Ok(json!({"ok": false, "preset_name": preset,
                "passed": false,
                "error": format!("runtime failed to start: {e}")})),
        }
    }
    let _ = local_router(cfg, "POST", "/models/load",
        Some(json!({"model": preset})));
    let mut result = tool_call_probe(&local_base_url(cfg), preset,
        &local_api_key(cfg));
    result["preset_name"] = json!(preset);
    result["ok"] = json!(result["passed"].as_bool().unwrap_or(false));
    Ok(result)
}
/// probes.run_tool_call_probe (OpenAI shape) parity: 4 checks, only a
/// full pass upgrades verification.
fn tool_call_probe(base_url: &str, model: &str, api_key: &str) -> Value {
    let root = base_url.trim_end_matches('/')
        .strip_suffix("/v1").unwrap_or(base_url.trim_end_matches('/'))
        .to_string();
    let url = format!("{root}/v1/chat/completions");
    let tool = json!({"type": "function", "function": {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "parameters": {"type": "object",
            "properties": {"city": {"type": "string"},
                "units": {"type": "string",
                          "enum": ["celsius", "fahrenheit"]}},
            "required": ["city"], "additionalProperties": false}}});
    let prompt = "Use the get_weather tool to check the weather in Paris in celsius. You must call the tool, do not answer from memory.";
    let started_all = Instant::now();
    let mut checks: Vec<Value> = Vec::new();
    let mut error: Value = Value::Null;
    let post = |body: &Value| -> Result<(u16, Value), String> {
        let mut headers = vec![("Accept".to_string(), "application/json".to_string()),
            ("Content-Type".to_string(), "application/json".to_string())];
        if !api_key.is_empty() {
            headers.push(("Authorization".to_string(),
                format!("Bearer {api_key}")));
        }
        let bytes = serde_json::to_vec(body).unwrap_or_default();
        let (status, _h, raw) = crate::native::http_request(
            "POST", &url, &headers, Some(&bytes), 300, 4_000_000)?;
        let v = serde_json::from_slice::<Value>(&raw)
            .unwrap_or_else(|_| json!(String::from_utf8_lossy(&raw).into_owned()));
        Ok((status, v))
    };
    let check = |checks: &mut Vec<Value>, name: &str, passed: bool,
                 detail: String, t: Instant| {
        checks.push(json!({"name": name, "passed": passed,
            "detail": detail,
            "latency_ms": ((t.elapsed().as_secs_f64() * 10000.0).round() / 10.0)}));
    };
    let finish = |checks: &Vec<Value>, error: &Value| -> Value {
        let passed = checks.len() == 4
            && checks.iter().all(|c| c["passed"].as_bool() == Some(true));
        let t = now();
        let (y, mo, d) = civil_from_days(t.div_euclid(86400));
        let secs = t.rem_euclid(86400);
        json!({"passed": passed, "checks": checks,
            "latency_ms": ((started_all.elapsed().as_secs_f64() * 10000.0).round() / 10.0),
            "verification_level": if passed { "probe_verified" } else { "unverified" },
            "verification_upgraded": passed,
            "shape": "openai", "model": model,
            "base_url": format!("{root}/v1"),
            "checked_at": format!("{y:04}-{mo:02}-{d:02}T{:02}:{:02}:{:02}Z",
                secs / 3600, (secs % 3600) / 60, secs % 60),
            "error": error})
    };
    let t = Instant::now();
    let body1 = json!({"model": model, "temperature": 0, "max_tokens": 512,
        "messages": [{"role": "user", "content": prompt}],
        "tools": [tool.clone()], "tool_choice": "auto"});
    let (status, resp) = match post(&body1) {
        Ok(v) => v,
        Err(e) => {
            error = json!(e.clone());
            check(&mut checks, "structured_tool_call", false, e, t);
            return finish(&checks, &error);
        }
    };
    if status != 200 {
        let e = format!("HTTP {status}: {}",
            resp.to_string().chars().take(300).collect::<String>());
        error = json!(e.clone());
        check(&mut checks, "structured_tool_call", false, e, t);
        return finish(&checks, &error);
    }
    let msg = resp["choices"][0]["message"].clone();
    let calls = msg["tool_calls"].as_array().cloned().unwrap_or_default();
    if msg.is_null() || calls.is_empty() {
        check(&mut checks, "structured_tool_call", false,
            if msg.is_null() { "response has no choices[0].message".into() }
            else { "no structured tool_calls in response (text/legacy only)".into() }, t);
        return finish(&checks, &error);
    }
    let fn_name = s(&calls[0]["function"], "name");
    if fn_name != "get_weather" {
        check(&mut checks, "structured_tool_call", false,
            format!("tool call name '{fn_name}' != 'get_weather'"), t);
        return finish(&checks, &error);
    }
    check(&mut checks, "structured_tool_call", true,
        "structured tool call emitted".into(), t);
    let call_id = {
        let id = s(&calls[0], "id");
        if id.is_empty() { "call_probe".into() } else { id }
    };
    // Args schema.
    let t = Instant::now();
    let args_raw = calls[0]["function"]["arguments"].clone();
    let args: Value = if let Some(text) = args_raw.as_str() {
        match serde_json::from_str::<Value>(text) {
            Ok(v) => v,
            Err(_) => {
                check(&mut checks, "args_valid_json_schema", false,
                    "tool arguments are not valid JSON".into(), t);
                return finish(&checks, &error);
            }
        }
    } else { args_raw };
    let city = s(&args, "city");
    let args_ok = args.is_object() && !city.trim().is_empty()
        && args.get("units").map(|u| ["celsius", "fahrenheit"]
            .contains(&u.as_str().unwrap_or(""))).unwrap_or(true)
        && args.as_object().map(|o| o.keys()
            .all(|k| k == "city" || k == "units")).unwrap_or(false);
    check(&mut checks, "args_valid_json_schema", args_ok,
        if args_ok { format!("arguments valid: city='{city}'") }
        else { "tool arguments failed schema validation".into() }, t);
    if !args_ok { return finish(&checks, &error); }
    // Tool-result round trip.
    let mut msgs = vec![
        json!({"role": "user", "content": prompt}),
        msg.clone(),
        json!({"role": "tool", "tool_call_id": call_id,
            "content": "{\"city\": \"Paris\", \"temperature_c\": 21, \"condition\": \"clear\"}"}),
        json!({"role": "user",
            "content": "What is the temperature in the tool result? Answer with the number."}),
    ];
    let t = Instant::now();
    let body2 = json!({"model": model, "temperature": 0, "max_tokens": 256,
        "messages": msgs, "tools": [tool.clone()]});
    let (status, resp2) = match post(&body2) {
        Ok(v) => v,
        Err(e) => {
            error = json!(e.clone());
            check(&mut checks, "tool_result_round_trip", false, e, t);
            return finish(&checks, &error);
        }
    };
    let text2 = if status == 200 {
        s(&resp2["choices"][0]["message"], "content")
    } else { String::new() };
    let ok2 = status == 200 && text2.contains("21");
    check(&mut checks, "tool_result_round_trip", ok2,
        format!("HTTP {status}, reply='{}'",
            text2.chars().take(200).collect::<String>()), t);
    if !ok2 { return finish(&checks, &error); }
    msgs.push(json!({"role": "assistant", "content": text2}));
    msgs.push(json!({"role": "user",
        "content": "Which city did you just check the weather for? One word."}));
    let t = Instant::now();
    let body3 = json!({"model": model, "temperature": 0, "max_tokens": 128,
        "messages": msgs, "tools": [tool]});
    let (status, resp3) = match post(&body3) {
        Ok(v) => v,
        Err(e) => {
            error = json!(e.clone());
            check(&mut checks, "multi_turn", false, e, t);
            return finish(&checks, &error);
        }
    };
    let text3 = if status == 200 {
        s(&resp3["choices"][0]["message"], "content")
    } else { String::new() };
    check(&mut checks, "multi_turn",
        status == 200 && text3.to_lowercase().contains("paris"),
        format!("HTTP {status}, reply='{}'",
            text3.chars().take(200).collect::<String>()), t);
    finish(&checks, &error)
}
fn local_catalogue_update_native(cfg: &Cfg, url: &str) -> Result<Value, Response> {
    let shipped = root(cfg).join("atlas/bin/localmodels/catalogue.json");
    let mut view = crate::native::catalogue_update_native(
        url, &data_dir(cfg), &shipped);
    let ok = ["updated", "not_modified", "cache_fresh", "kept_shipped_newer"]
        .contains(&view["status"].as_str().unwrap_or(""));
    view["ok"] = json!(ok);
    Ok(view)
}
fn local_get_job_native(cfg: &Cfg, job_id: &str) -> Result<Value, Response> {
    for j in local_registry(cfg)["jobs"].as_array().cloned().unwrap_or_default() {
        if s(&j, "id") == job_id {
            let mut job = j.clone();
            job["id"] = json!(job_id);
            return Ok(json!({"job": job}));
        }
    }
    Err(err(404, &format!("Unknown job: {job_id}")))
}
macro_rules! local_preset_route {
    ($name:ident, $route:literal, $limit:expr, $event:literal, $op:literal) => {
        async fn $name(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
            let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
            let preset = match preset_of(&body) {
                Ok(p) => p,
                Err(_) => {
                    let (_ip, _o) = match auth(&app, &h, ci, true, $limit, 60, $route) { Ok(v) => v, Err(r) => return r };
                    return err(400, "preset_name is required");
                }
            };
            let detail = preset.clone();
            local_mutation(app, h, ci, $route, $limit, $event, detail, move |cfg| {
                match $op {
                    "load" => local_load_native(cfg, &preset, true),
                    "unload" => local_load_native(cfg, &preset, false),
                    "select" => local_select_native(cfg, &preset),
                    "probe" => local_probe_native(cfg, &preset),
                    _ => Err(err(400, "unknown op")),
                }
            }).await
        }
    };
}
local_preset_route!(local_load, "/api/models/local/load", 20, "local_model_loaded", "load");
local_preset_route!(local_unload, "/api/models/local/unload", 20, "local_model_unloaded", "unload");
local_preset_route!(local_select, "/api/models/local/select", 5, "local_model_selected", "select");
local_preset_route!(local_probe, "/api/models/local/probe", 5, "local_model_probed", "probe");
async fn local_delete(State(app): State<App>, Path(preset_name): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let _ = b;
    let preset = preset_name.trim().to_string();
    if preset.is_empty() || preset == "default" {
        let (_ip, _o) = match auth(&app, &h, ci, true, 5, 60, "/api/models/local/installed/{preset_name}") { Ok(v) => v, Err(r) => return r };
        return err(400, "preset_name is required");
    }
    let detail = preset.clone();
    local_mutation(app, h, ci, "/api/models/local/installed/{preset_name}", 5,
        "local_model_deleted", detail, move |cfg| {
            local_delete_native(cfg, &preset)
        }).await
}
async fn local_runtime_action(State(app): State<App>, Path(action): Path<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let _ = b;
    if !["start", "stop", "restart"].contains(&action.as_str()) {
        let (_ip, _o) = match auth(&app, &h, ci, true, 10, 60, "/api/models/local/runtime/{action}") { Ok(v) => v, Err(r) => return r };
        return err(404, &format!("Unknown runtime action: {action}"));
    }
    let event: &'static str = match action.as_str() {
        "start" => "local_runtime_start",
        "stop" => "local_runtime_stop",
        _ => "local_runtime_restart",
    };
    local_mutation(app, h, ci, "/api/models/local/runtime/{action}", 10,
        event, "llama.cpp".into(), move |cfg| {
            local_runtime_native(cfg, &action)
        }).await
}
async fn local_benchmark(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let preset = match preset_of(&body) {
        Ok(p) => p,
        Err(_) => {
            let (_ip, _o) = match auth(&app, &h, ci, true, 5, 60, "/api/models/local/benchmark") { Ok(v) => v, Err(r) => return r };
            return err(400, "preset_name is required");
        }
    };
    let detail = preset.clone();
    let label = format!("Benchmark {preset}");
    local_mutation(app, h, ci, "/api/models/local/benchmark", 5,
        "local_benchmark_started", detail, move |cfg| {
            start_local_job(cfg, "benchmark", &label, vec![preset])
        }).await
}
async fn local_catalogue_update(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let url = s(&body, "url").trim().to_string();
    if url.is_empty() {
        let (_ip, _o) = match auth(&app, &h, ci, true, 5, 60, "/api/models/local/catalogue-update") { Ok(v) => v, Err(r) => return r };
        return err(400, "url is required");
    }
    let detail = url.clone();
    local_mutation(app, h, ci, "/api/models/local/catalogue-update", 5,
        "local_catalogue_update", detail, move |cfg| {
            local_catalogue_update_native(cfg, &url)
        }).await
}

// ---------------------------------------------------------------------------
// Security writes (routers/security.py)
// ---------------------------------------------------------------------------

fn verify_pw(pw: &str, hash: &str) -> bool {
    use argon2::{password_hash::{PasswordHash, PasswordVerifier}, Argon2};
    PasswordHash::new(hash)
        .map(|ph| Argon2::default().verify_password(pw.as_bytes(), &ph).is_ok())
        .unwrap_or(false)
}
fn hash_pw(pw: &str) -> Option<String> {
    use argon2::{
        password_hash::{rand_core::OsRng, PasswordHasher, SaltString},
        Algorithm, Argon2, Params, Version,
    };
    // Python PasswordHasher(time_cost=3, memory_cost=65536, parallelism=4,
    // hash_len=32, salt_len=16).
    let params = Params::new(65536, 3, 4, Some(32)).ok()?;
    let argon = Argon2::new(Algorithm::Argon2id, Version::V0x13, params);
    let salt = SaltString::generate(&mut OsRng);
    argon.hash_password(pw.as_bytes(), &salt).ok().map(|h| h.to_string())
}
async fn security_password(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 3, 60, "/api/security/password") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let new = s(&body, "new");
    let Some((username, old_hash, _email)) = admin(&app.cfg) else {
        return err(403, "No administrator configured");
    };
    if new.is_empty() {
        return err(400, "Password must not be empty.");
    }
    if new.chars().count() < 8 {
        return err(400, "Password must be at least 8 characters long.");
    }
    let cfg = app.cfg.clone();
    let sid = cookies(&h).get("atlas_session").cloned().unwrap_or_default();
    blocking(move || {
        if verify_pw(&new, &old_hash) {
            return err(400, "New password must differ from the current one.");
        }
        let history = envi("DASHBOARD_PASSWORD_HISTORY", 5);
        let rows = rows_json(&cfg, &format!(
            "SELECT password_hash FROM password_history ORDER BY id DESC LIMIT {history}"));
        if rows.iter().any(|r| r.get("password_hash").and_then(|v| v.as_str())
            .map(|hash| verify_pw(&new, hash)).unwrap_or(false)) {
            return err(400, "Password was used recently. Choose a different one.");
        }
        let Some(new_hash) = hash_pw(&new) else {
            return err(500, "could not hash password");
        };
        let x = conn(&cfg);
        let _ = x.execute(
            "INSERT INTO password_history(password_hash,created_at) VALUES(?,?)",
            params![old_hash, now()]);
        let _ = x.execute(
            "DELETE FROM password_history WHERE id NOT IN (SELECT id FROM password_history ORDER BY id DESC LIMIT ?)",
            params![history]);
        let _ = x.execute(
            "UPDATE admin SET password_hash=?, password_changed_at=? WHERE id=1",
            params![new_hash, now()]);
        let revoked = x.execute(
            "UPDATE sessions SET revoked=1 WHERE id != ? AND revoked=0",
            params![hash_token(&sid)]).unwrap_or(0);
        audit(&cfg, "password_changed", &username, &ip, &format!("revoked={revoked}"));
        ok_json(json!({"ok": true, "revoked_sessions": revoked}))
    }).await
}
async fn security_revoke(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    let (ip, _owner) = match auth(&app, &h, ci, true, 10, 60, "/api/security/sessions/revoke") { Ok(v) => v, Err(r) => return r };
    let body = match jbody(&b) { Ok(v) => v, Err(r) => return r };
    let session_id = s(&body, "session_id");
    let current = cookies(&h).get("atlas_session").cloned().unwrap_or_default();
    let x = conn(&app.cfg);
    if !session_id.is_empty() {
        let prefix = session_id.trim().to_lowercase();
        let current_prefix = if current.is_empty() { String::new() } else { hash_token(&current)[..8].to_string() };
        if session_id == current || (!current.is_empty() && prefix == current_prefix) {
            return err(400, "Cannot revoke the current session; log out instead");
        }
        let mut result: i64 = 0;
        if prefix.len() >= 8 && prefix.len() <= 64 && prefix.chars().all(|c| c.is_ascii_hexdigit()) {
            let rows = rows_json(&app.cfg, &format!(
                "SELECT id FROM sessions WHERE revoked=0 AND substr(id,1,{})='{}' LIMIT 2",
                prefix.len(), esc(&prefix)));
            if rows.len() > 1 {
                return err(409, "Session id prefix is ambiguous");
            }
            if let Some(id) = rows.first().and_then(|r| r.get("id")).and_then(|v| v.as_str()) {
                result = x.execute(
                    "UPDATE sessions SET revoked=1 WHERE id=? AND revoked=0", params![id])
                    .unwrap_or(0) as i64;
            }
        }
        if result == 0 && session_id.trim().len() > 16 {
            result = x.execute(
                "UPDATE sessions SET revoked=1 WHERE id=? AND revoked=0",
                params![hash_token(&session_id)]).unwrap_or(0) as i64;
        }
        if result == 0 {
            return err(404, "Session not found");
        }
        audit(&app.cfg, "session_revoked", "", &ip, &session_id.chars().take(8).collect::<String>());
        return ok_json(json!({"ok": true}));
    }
    let n = x.execute(
        "UPDATE sessions SET revoked=1 WHERE id != ? AND revoked=0",
        params![hash_token(&current)]).unwrap_or(0);
    audit(&app.cfg, "sessions_revoked", "", &ip, &format!("n={n}"));
    ok_json(json!({"ok": true, "revoked": n}))
}
async fn logout_all(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>, b: Bytes) -> Response {
    // Python: session+CSRF, revokes only the caller's session.
    let (ip, _owner) = match auth(&app, &h, ci, true, i64::MAX / 2, 60, "/api/auth/logout-all") { Ok(v) => v, Err(r) => return r };
    let _ = b;
    if let Some(sid) = cookies(&h).get("atlas_session") {
        let _ = conn(&app.cfg).execute(
            "UPDATE sessions SET revoked=1 WHERE id=? AND revoked=0", params![hash_token(sid)]);
    }
    audit(&app.cfg, "logout", "", &ip, "");
    ok_json(json!({"ok": true}))
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        // Room
        .route("/api/room/rooms", get(room_list).post(room_create))
        .route("/api/room/search", get(room_search))
        .route("/api/room/rooms/{room_id}", get(room_get).patch(room_patch).delete(room_delete))
        .route("/api/room/rooms/{room_id}/archive", post(room_archive))
        .route("/api/room/rooms/{room_id}/restore", post(room_restore))
        .route("/api/room/rooms/{room_id}/messages", post(room_post_message))
        .route("/api/room/rooms/{room_id}/timeline", get(room_timeline))
        .route("/api/room/rooms/{room_id}/tasks", get(room_tasks))
        .route("/api/room/rooms/{room_id}/tasks/{task_id}", get(room_task_get))
        .route("/api/room/rooms/{room_id}/approvals", get(room_approvals))
        .route("/api/room/rooms/{room_id}/approvals/{approval_id}", post(room_resolve_approval))
        .route("/api/room/rooms/{room_id}/stop", post(room_stop))
        .route("/api/room/rooms/{room_id}/stop-all", post(room_stop_all))
        .route("/api/room/rooms/{room_id}/resume", post(room_resume))
        .route("/api/room/rooms/{room_id}/redirect", post(room_redirect))
        .route("/api/room/rooms/{room_id}/members/{agent}", patch(room_member_permission))
        .route("/api/room/rooms/{room_id}/checkpoints", get(room_checkpoints))
        .route("/api/room/rooms/{room_id}/checkpoints/compare", get(room_compare))
        .route("/api/room/rooms/{room_id}/checkpoints/{checkpoint_id}/rollback-request", post(room_rollback_request))
        .route("/api/room/rooms/{room_id}/digest", get(room_digest))
        .route("/api/room/rooms/{room_id}/changes", get(room_changes))
        .route("/api/room/rooms/{room_id}/ws", get(room_ws))
        // Terminals
        .route("/api/chat/terminals", post(terminal_create).get(terminal_list))
        .route("/api/chat/terminals/{tid}", delete(terminal_delete))
        // System writes
        .route("/api/system/restart", post(system_restart))
        .route("/api/system/update", post(system_update))
        .route("/api/system/port", post(system_port))
        .route("/api/system/backup", post(system_backup))
        .route("/api/system/{unit}/{action}", post(system_unit))
        // Config
        .route("/api/config/provider", post(config_provider))
        .route("/api/config/env/preview", post(config_env_preview))
        .route("/api/config/env", post(config_env_write))
        // Git mutations
        .route("/api/git/stage", post(git_stage))
        .route("/api/git/unstage", post(git_unstage))
        .route("/api/git/commit", post(git_commit))
        .route("/api/git/push", post(git_push))
        .route("/api/git/pull", post(git_pull))
        // Keys
        .route("/api/keys/import", post(keys_import))
        .route("/api/keys/import-file", post(keys_import_file))
        .route("/api/keys/remove", post(keys_remove))
        .route("/api/keys/toggle", post(keys_toggle))
        .route("/api/keys/bulk-toggle", post(keys_bulk_toggle))
        // Harness
        .route("/api/harness/{harness}/verify", post(harness_verify))
        .route("/api/harness/{harness}/apply", post(harness_apply))
        // Model switch (hot-apply, restart fallback)
        .route("/api/models/switch", post(models_switch))
        // Local models
        .route("/api/models/local/runtime/install", post(local_runtime_install))
        .route("/api/models/local/install", post(local_install))
        .route("/api/models/local/jobs/{job_id}", get(local_job_get))
        .route("/api/models/local/jobs/{job_id}/cancel", post(local_job_cancel))
        .route("/api/models/local/load", post(local_load))
        .route("/api/models/local/unload", post(local_unload))
        .route("/api/models/local/select", post(local_select))
        .route("/api/models/local/installed/{preset_name}", delete(local_delete))
        .route("/api/models/local/runtime/{action}", post(local_runtime_action))
        .route("/api/models/local/benchmark", post(local_benchmark))
        .route("/api/models/local/probe", post(local_probe))
        .route("/api/models/local/catalogue-update", post(local_catalogue_update))
        // Security
        .route("/api/security/password", post(security_password))
        .route("/api/security/sessions/revoke", post(security_revoke))
        .route("/api/auth/logout-all", post(logout_all))
}

// ---------- integration surface for sibling lanes ----------
// Phase2 owns GET /api/harness/install/state; it should return this so an
// apply started here is visible there.
#[allow(dead_code)]
pub(crate) fn harness_state_json() -> Value { install_state().lock().unwrap().clone() }
// Phase3 owns the chat WS; terminal input/resize/output attach through these.
#[allow(dead_code)]
pub(crate) fn terminal_write(tid: &str, data: &[u8]) -> bool {
    use std::io::Write;
    let mut map = terminals().lock().unwrap();
    match map.get_mut(tid).and_then(|t| t.stdin.as_mut()) {
        Some(w) => w.write_all(data).is_ok(),
        None => false,
    }
}
#[allow(dead_code)]
pub(crate) fn terminal_output(tid: &str, drain: bool) -> Option<Vec<u8>> {
    let buf = terminals().lock().unwrap().get(tid)?.buf.clone();
    let mut guard = buf.lock().unwrap();
    let out = guard.clone();
    if drain { guard.clear(); }
    Some(out)
}
#[allow(dead_code)]
pub(crate) fn terminal_alive(tid: &str) -> bool {
    terminals().lock().unwrap().get(tid)
        .map(|t| t.alive.load(Ordering::SeqCst)).unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn models_switch_route_is_registered() {
        // Regression: Rust cutover omitted POST /api/models/switch, so the
        // dashboard picker 404'd before runtime_provider.json was written
        // and hot model reload appeared dead.
        let src = include_str!("phase5.rs");
        assert!(src.contains(
            ".route(\"/api/models/switch\", post(models_switch))"));
        assert!(src.contains("async fn models_switch"));
    }

    #[test]
    fn provider_tiers_regrouped_with_groq_free() {
        let tier = |n: &str| PROVIDERS.iter().find(|p| p.0 == n).map(|p| p.1);
        assert_eq!(tier("inferaft"), Some("paid"));
        assert_eq!(tier("dahl"), Some("paid"));
        assert_eq!(tier("groq"), Some("free"));
        assert!(MANAGED_KEYS.contains(&"ATLAS_GROQ_MODEL"));
    }
}
