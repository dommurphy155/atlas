// Phase 2 read APIs: analytics, config/env read, models, overview/system,
// live/logs, git read, harness read, keys read, security read, chat read.
// Real DB/fs/git/process/proxy reads; every route session-authenticated.
// Shapes mirror dashboard/api Python routers/services + contract golden.
use crate::*;
use axum::extract::Path as AxPath;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

// ---------- generic helpers ----------
fn qmap(uri: &Uri) -> HashMap<String, String> {
    let mut m = HashMap::new();
    if let Some(q) = uri.query() {
        for pair in q.split('&') {
            if pair.is_empty() { continue; }
            let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
            m.insert(urldec(k), urldec(v));
        }
    }
    m
}
fn urldec(s: &str) -> String {
    let b = s.as_bytes(); let mut out = Vec::new(); let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => { out.push(b' '); i += 1; }
            b'%' if i + 2 < b.len() => {
                let h = std::str::from_utf8(&b[i+1..i+3]).unwrap_or("");
                if let Ok(n) = u8::from_str_radix(h, 16) { out.push(n); i += 3; }
                else { out.push(b[i]); i += 1; }
            }
            c => { out.push(c); i += 1; }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}
fn qbool(q: &HashMap<String,String>, k: &str, d: bool) -> bool {
    match q.get(k).map(|s| s.to_lowercase()).as_deref() {
        Some("true"|"1"|"yes"|"on") => true,
        Some("false"|"0"|"no"|"off"|"") => false,
        _ => d,
    }
}
fn qi64(q: &HashMap<String,String>, k: &str, d: i64) -> i64 {
    q.get(k).and_then(|s| s.parse().ok()).unwrap_or(d)
}
fn auth(app: &App, h: &HeaderMap, ci: ConnectInfo<SocketAddr>) -> Result<String, Response> {
    let ip = client_ip(h, &peer(ci));
    require(app, h, &ip)?;
    Ok(ip)
}
fn rate(app: &App, ip: &str, route: &str, limit: i64) -> Option<Response> {
    let key = format!("{}:{}:{}", ip, route, limit);
    let ts = now();
    if let Ok(mut g) = app.rates.lock() {
        let e = g.entry(key).or_insert((ts, 0));
        if ts - e.0 >= 60 { *e = (ts, 0); }
        e.1 += 1;
        if e.1 > limit {
            let mut r = err(429, "Too many requests. Try again later.");
            r.headers_mut().insert(header::RETRY_AFTER, (60 - (ts - e.0)).max(1).to_string().parse().unwrap());
            return Some(r);
        }
    }
    None
}
macro_rules! guard {
    ($app:expr, $h:expr, $ci:expr, $route:expr, $limit:expr) => {{
        let ip = match auth($app, $h, $ci) { Ok(v) => v, Err(r) => return r };
        if let Some(r) = rate($app, &ip, $route, $limit) { return r; }
        ip
    }};
}
fn jresp(v: Value) -> Response { Json(v).into_response() }
fn s(v: &Value) -> String { v.as_str().unwrap_or("").to_string() }
fn fnum(v: &Value) -> f64 { v.as_f64().or_else(|| v.as_str().and_then(|x| x.parse().ok())).unwrap_or(0.0) }
fn inum(v: &Value) -> i64 { v.as_i64().unwrap_or_else(|| v.as_f64().unwrap_or(0.0) as i64) }
fn round1(x: f64) -> f64 { (x * 10.0).round() / 10.0 }
fn round2(x: f64) -> f64 { (x * 100.0).round() / 100.0 }
fn read_json(p: &Path) -> Option<Value> {
    serde_json::from_str(&std::fs::read_to_string(p).ok()?).ok()
}
fn run_cmd(argv: &[&str], cwd: Option<&Path>, timeout_s: u64, max_bytes: usize)
    -> (i32, Vec<u8>, Vec<u8>, bool)
{
    run_cmd_env(argv, cwd, timeout_s, max_bytes, &[])
}
fn run_cmd_env(argv: &[&str], cwd: Option<&Path>, timeout_s: u64, max_bytes: usize,
               extra_env: &[(&str, &str)]) -> (i32, Vec<u8>, Vec<u8>, bool)
{
    let mut cmd = std::process::Command::new(argv[0]);
    cmd.args(&argv[1..]).stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped()).stderr(std::process::Stdio::piped());
    if let Some(d) = cwd { cmd.current_dir(d); }
    for (k, v) in extra_env { cmd.env(k, v); }
    let mut child = match cmd.spawn() { Ok(c) => c, Err(_) => return (127, vec![], b"command not found".to_vec(), false) };
    let mut out_pipe = child.stdout.take().unwrap();
    let mut err_pipe = child.stderr.take().unwrap();
    let cap = max_bytes;
    let t_out = std::thread::spawn(move || {
        let mut buf = Vec::new(); let mut chunk = [0u8; 65536]; let mut trunc = false;
        loop { match out_pipe.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(n) => { let room = cap.saturating_sub(buf.len());
                if room > 0 { buf.extend_from_slice(&chunk[..n.min(room)]); }
                if n > room { trunc = true; }
            }
        }}
        (buf, trunc)
    });
    let t_err = std::thread::spawn(move || {
        let mut buf = Vec::new(); let mut chunk = [0u8; 65536];
        loop { match err_pipe.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(n) => { let room = 65536usize.saturating_sub(buf.len());
                if room > 0 { buf.extend_from_slice(&chunk[..n.min(room)]); } }
        }}
        buf
    });
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(timeout_s);
    let mut trunc_kill = false;
    let rc = loop {
        match child.try_wait() {
            Ok(Some(st)) => break st.code().unwrap_or(1),
            Ok(None) => {
                if std::time::Instant::now() > deadline {
                    let _ = child.kill(); trunc_kill = true;
                    break child.wait().map(|s| s.code().unwrap_or(124)).unwrap_or(124);
                }
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            Err(_) => break 1,
        }
    };
    let (out, trunc) = t_out.join().unwrap_or_default();
    let errb = t_err.join().unwrap_or_default();
    (if trunc_kill && rc != 124 { 124 } else { rc }, out, errb, trunc)
}
fn run_text(argv: &[&str], cwd: Option<&Path>, timeout_s: u64) -> (i32, String) {
    let (rc, out, errb, _) = run_cmd(argv, cwd, timeout_s, 1_000_000);
    let mut t = String::from_utf8_lossy(&out).into_owned();
    t.push_str(&String::from_utf8_lossy(&errb));
    (rc, t.trim().to_string())
}
fn which(name: &str) -> Option<PathBuf> {
    if name.contains('/') {
        let p = PathBuf::from(name);
        return if is_exec(&p) { Some(p) } else { None };
    }
    for d in envs("PATH", "").split(':') {
        if d.is_empty() { continue; }
        let p = Path::new(d).join(name);
        if is_exec(&p) { return Some(p); }
    }
    None
}
fn is_exec(p: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(p).map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0).unwrap_or(false)
}
fn home_dir() -> String {
    let h = envs("HOME", "");
    if !h.trim().is_empty() && Path::new(h.trim()).is_dir() { return h.trim().to_string(); }
    "/root".into()
}
fn username() -> String {
    for k in ["LOGNAME", "USER", "LNAME", "USERNAME"] {
        let u = envs(k, "");
        if !u.trim().is_empty() { return u.trim().to_string(); }
    }
    if let Ok(status) = std::fs::read_to_string("/proc/self/status") {
        if let Some(uid) = status.lines().find_map(|l| l.strip_prefix("Uid:")).and_then(|v| v.split_whitespace().next()) {
            if let Ok(passwd) = std::fs::read_to_string("/etc/passwd") {
                for line in passwd.lines() {
                    let f: Vec<&str> = line.split(':').collect();
                    if f.len() > 2 && f[2] == uid { return f[0].to_string(); }
                }
            }
        }
    }
    "user".into()
}
fn display_path(path: &str) -> String {
    let home = home_dir();
    if path == home { return "~".into(); }
    let prefix = format!("{}/", home.trim_end_matches('/'));
    if let Some(rest) = path.strip_prefix(&prefix) { return format!("~/{}", rest); }
    path.into()
}
fn expanduser(raw: &str) -> PathBuf {
    if raw == "~" { return PathBuf::from(home_dir()); }
    if let Some(rest) = raw.strip_prefix("~/") { return Path::new(&home_dir()).join(rest); }
    PathBuf::from(raw)
}
fn validate_folder(raw: &str) -> Result<String, String> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 4096 || raw.contains('\0') { return Err("invalid folder".into()); }
    let mut p = expanduser(raw);
    if !p.is_absolute() { p = Path::new(&home_dir()).join(p); }
    let resolved = p.canonicalize().map_err(|_| "folder does not exist".to_string())?;
    if !resolved.is_dir() { return Err("not a folder".into()); }
    Ok(resolved.to_string_lossy().into_owned())
}
fn owner_of(app: &App) -> String {
    let rows = rows_json(&app.cfg, "SELECT username,password_hash,COALESCE(owner_key,'') AS ok FROM admin WHERE id=1");
    let Some(r) = rows.first() else { return String::new() };
    let ok = s(&r["ok"]);
    if !ok.trim().is_empty() { return ok.trim().to_string(); }
    let pw = s(&r["password_hash"]);
    if pw.is_empty() { return String::new(); }
    let secret = Sha256::digest(pw.as_bytes());
    hmac_sha256_hex(&secret, format!("chat-owner:{}", s(&r["username"])).as_bytes())
}
fn hmac_sha256(key: &[u8], msg: &[u8]) -> Vec<u8> {
    let mut k = if key.len() > 64 { Sha256::digest(key).to_vec() } else { key.to_vec() };
    k.resize(64, 0);
    let ipad: Vec<u8> = k.iter().map(|b| b ^ 0x36).collect();
    let opad: Vec<u8> = k.iter().map(|b| b ^ 0x5c).collect();
    let mut inner = Sha256::new(); inner.update(&ipad); inner.update(msg);
    let ih = inner.finalize();
    let mut outer = Sha256::new(); outer.update(&opad); outer.update(ih);
    outer.finalize().to_vec()
}
fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String { hex(&hmac_sha256(key, msg)) }

// ---------- paths / env file ----------
fn data_dir(app: &App) -> PathBuf {
    match std::env::var("ATLAS_DATA_DIR") {
        Ok(v) if !v.is_empty() => PathBuf::from(v),
        _ => app.cfg.root.join("data"),
    }
}
fn env_file(app: &App) -> PathBuf {
    if let Ok(v) = std::env::var("ATLAS_ENV_FILE") { if !v.is_empty() { return PathBuf::from(v); } }
    if let Ok(v) = std::env::var("ATLAS_DATA_DIR") { if !v.is_empty() { return PathBuf::from(v).join(".env"); } }
    app.cfg.root.join(".env")
}
fn parse_env_text(text: &str) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    for line in text.lines() {
        let t = line.trim();
        if t.is_empty() || t.starts_with('#') { continue; }
        if let Some((k, v)) = t.split_once('=') {
            let k = k.trim();
            if !k.is_empty() && k.chars().next().map(|c| c.is_ascii_alphabetic() || c == '_').unwrap_or(false)
                && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
                out.insert(k.into(), v.trim().trim_matches('"').trim_matches('\'').to_string());
            }
        }
    }
    out
}
fn env_file_map(app: &App) -> BTreeMap<String, String> {
    std::fs::read_to_string(env_file(app)).map(|t| parse_env_text(&t)).unwrap_or_default()
}
fn penv(k: &str) -> Option<String> { std::env::var(k).ok() }
fn penv_or(k: &str, d: &str) -> String { penv(k).unwrap_or_else(|| d.into()) }
fn penv_int(keys: &[&str], d: i64) -> i64 {
    for k in keys { if let Some(v) = penv(k) { if let Ok(n) = v.trim().parse() { return n; } } }
    d
}
fn penv_float(keys: &[&str], d: f64) -> f64 {
    for k in keys { if let Some(v) = penv(k) { if let Ok(n) = v.trim().parse() { return n; } } }
    d
}
fn penv_bool(k: &str, d: bool) -> bool {
    match penv(k) { Some(v) => matches!(v.trim().to_lowercase().as_str(), "1"|"true"|"yes"|"on"), None => d }
}

// ---------- provider registry (proxy/providers.py + atlas/bin/models.py menu) ----------
struct Prov {
    name: &'static str, label: &'static str, menu_desc: &'static str, desc: &'static str,
    cat: &'static str, tier: &'static str, behavior: &'static str, requires: bool,
    prefix: &'static str, def_model: &'static str, model_env: &'static str,
    key_rel: &'static str, key_env: &'static str, base_url: &'static str, base_env: &'static str,
}
const PROVIDERS: &[Prov] = &[
    Prov{name:"openrouter",label:"OpenRouter",menu_desc:"50 requests per day, per API key.",desc:"",cat:"free",tier:"free",behavior:"openrouter",requires:true,prefix:"sk-",def_model:"nvidia/nemotron-3-ultra-550b-a55b:free",model_env:"ATLAS_OPENROUTER_MODEL",key_rel:"openrouter_data/openroute_keys.txt",key_env:"ATLAS_OPENROUTER_KEYS_FILE",base_url:"https://openrouter.ai/api/v1",base_env:"ATLAS_OPENROUTER_BASE_URL"},
    Prov{name:"nvidia",label:"NVIDIA",menu_desc:"Generous free usage and capable models, but slower response times.",desc:"",cat:"free",tier:"free",behavior:"nvidia",requires:true,prefix:"nvapi-",def_model:"nvidia/llama-3.3-70b-instruct",model_env:"ATLAS_NV_MODEL",key_rel:"nvda_data/keys.txt",key_env:"ATLAS_NV_KEYS_FILE",base_url:"https://integrate.api.nvidia.com/v1",base_env:"ATLAS_NV_BASE_URL"},
    Prov{name:"groq",label:"Groq",menu_desc:"Free tier, small limits: GPT-OSS 120B/20B and Qwen3.8 27B, roughly 10 RPM, 100 RPD, 8K TPM and 200K TPD per model. Not for huge contexts; preview models and limits may change. Free key from console.groq.com/keys.",desc:"Free tier, small limits: GPT-OSS 120B/20B and Qwen3.8 27B, roughly 10 RPM, 100 RPD, 8K TPM and 200K TPD per model. Not for huge contexts; preview models and limits may change. Free key from console.groq.com/keys.",cat:"free",tier:"free",behavior:"openrouter",requires:true,prefix:"gsk_",def_model:"openai/gpt-oss-120b",model_env:"ATLAS_GROQ_MODEL",key_rel:"groq_data/keys.txt",key_env:"ATLAS_GROQ_KEYS_FILE",base_url:"https://api.groq.com/openai/v1",base_env:"ATLAS_GROQ_BASE_URL"},
    Prov{name:"kilo",label:"Kilo",menu_desc:"200 requests per hour, per IP.",desc:"",cat:"no_api_key",tier:"no_api_key",behavior:"kilo",requires:false,prefix:"",def_model:"kilo-auto/free",model_env:"ATLAS_KILO_MODEL",key_rel:"kilo_data/keys.txt",key_env:"",base_url:"https://ai-gateway.kilo.ai/api/v1",base_env:"ATLAS_KILO_BASE_URL"},
    Prov{name:"inferaft",label:"Inferaft",menu_desc:"Credits / plan required: DeepSeek V4.1 Flash. Free daily text tokens ended 2026-12-30; prepaid credits, a plan or a pass is required.",desc:"Credits / plan required: DeepSeek V4.1 Flash. Free daily text tokens ended 2026-12-30; prepaid credits, a plan or a pass is required.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"rl_",def_model:"deepseek-v4.1-flash",model_env:"ATLAS_INFERAFT_MODEL",key_rel:"inferaft_data/keys.txt",key_env:"ATLAS_INFERAFT_KEYS_FILE",base_url:"https://inferaft.com/v1",base_env:"ATLAS_INFERAFT_BASE_URL"},
    Prov{name:"dahl",label:"Dahl",menu_desc:"Trial credits / prepaid: DeepSeek, GLM and MiniMax. $0.02 per 1M tokens prepaid; 100M one-time signup grant allocated to your key. Free signup/guest keys expire after 7 days without a request unless topped up. Decentralised operators; paid traffic gets priority, so expect 429s at capacity.",desc:"Trial credits / prepaid: DeepSeek, GLM and MiniMax. $0.02 per 1M tokens prepaid; 100M one-time signup grant allocated to your key. Free signup/guest keys expire after 7 days without a request unless topped up. Decentralised operators; paid traffic gets priority, so expect 429s at capacity.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"dahl_",def_model:"deepseek-ai/DeepSeek-V4-Flash-0731",model_env:"ATLAS_DAHL_MODEL",key_rel:"dahl_data/keys.txt",key_env:"ATLAS_DAHL_KEYS_FILE",base_url:"https://inference.dahl.global/v1",base_env:"ATLAS_DAHL_BASE_URL"},
    Prov{name:"openai",label:"OpenAI",menu_desc:"GPT models — PAID, billed to your OpenAI account.",desc:"GPT models — PAID, billed to your OpenAI account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"sk-",def_model:"gpt-6.2-sol",model_env:"ATLAS_OPENAI_MODEL",key_rel:"openai_data/keys.txt",key_env:"ATLAS_OPENAI_KEYS_FILE",base_url:"https://api.openai.com/v1",base_env:"ATLAS_OPENAI_BASE_URL"},
    Prov{name:"anthropic",label:"Anthropic",menu_desc:"Claude models — PAID, billed to your Anthropic account.",desc:"Claude models — PAID, billed to your Anthropic account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"sk-ant-",def_model:"claude-sonnet-5-6",model_env:"ATLAS_ANTHROPIC_MODEL",key_rel:"anthropic_data/keys.txt",key_env:"ATLAS_ANTHROPIC_KEYS_FILE",base_url:"https://api.anthropic.com/v1",base_env:"ATLAS_ANTHROPIC_BASE_URL"},
    Prov{name:"google",label:"Google",menu_desc:"Gemini models — PAID beyond any Google free quota.",desc:"Gemini models — PAID beyond any Google free quota.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"",def_model:"gemini-3.8-flash",model_env:"ATLAS_GOOGLE_MODEL",key_rel:"google_data/keys.txt",key_env:"ATLAS_GOOGLE_KEYS_FILE",base_url:"https://generativelanguage.googleapis.com/v1beta/openai",base_env:"ATLAS_GOOGLE_BASE_URL"},
    Prov{name:"xai",label:"xAI",menu_desc:"Grok models — PAID, billed to your xAI account.",desc:"Grok models — PAID, billed to your xAI account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"xai-",def_model:"grok-4.7",model_env:"ATLAS_XAI_MODEL",key_rel:"xai_data/keys.txt",key_env:"ATLAS_XAI_KEYS_FILE",base_url:"https://api.x.ai/v1",base_env:"ATLAS_XAI_BASE_URL"},
    Prov{name:"deepseek",label:"DeepSeek",menu_desc:"DeepSeek models — PAID, billed to your DeepSeek account.",desc:"DeepSeek models — PAID, billed to your DeepSeek account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"sk-",def_model:"deepseek-flash",model_env:"ATLAS_DEEPSEEK_MODEL",key_rel:"deepseek_data/keys.txt",key_env:"ATLAS_DEEPSEEK_KEYS_FILE",base_url:"https://api.deepseek.com",base_env:"ATLAS_DEEPSEEK_BASE_URL"},
    Prov{name:"zai",label:"Z.ai",menu_desc:"GLM models — PAID / Coding Plan, billed to your Z.ai account.",desc:"GLM models — PAID / Coding Plan, billed to your Z.ai account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"",def_model:"glm-5.3",model_env:"ATLAS_ZAI_MODEL",key_rel:"zai_data/keys.txt",key_env:"ATLAS_ZAI_KEYS_FILE",base_url:"https://api.z.ai/api/paas/v4",base_env:"ATLAS_ZAI_BASE_URL"},
    Prov{name:"moonshot",label:"Moonshot",menu_desc:"Kimi models — PAID, billed to your Moonshot account.",desc:"Kimi models — PAID, billed to your Moonshot account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"sk-",def_model:"kimi-k3.1-pro",model_env:"ATLAS_MOONSHOT_MODEL",key_rel:"moonshot_data/keys.txt",key_env:"ATLAS_MOONSHOT_KEYS_FILE",base_url:"https://api.moonshot.ai/v1",base_env:"ATLAS_MOONSHOT_BASE_URL"},
    Prov{name:"minimax",label:"MiniMax",menu_desc:"MiniMax models — PAID, billed to your MiniMax account.",desc:"MiniMax models — PAID, billed to your MiniMax account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"",def_model:"MiniMax-M4",model_env:"ATLAS_MINIMAX_MODEL",key_rel:"minimax_data/keys.txt",key_env:"ATLAS_MINIMAX_KEYS_FILE",base_url:"https://api.minimax.io/v1",base_env:"ATLAS_MINIMAX_BASE_URL"},
    Prov{name:"alibaba",label:"Alibaba",menu_desc:"Qwen models — PAID, billed to Alibaba Cloud Model Studio.",desc:"Qwen models — PAID, billed to Alibaba Cloud Model Studio.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"sk-",def_model:"qwen3.8-max",model_env:"ATLAS_ALIBABA_MODEL",key_rel:"alibaba_data/keys.txt",key_env:"ATLAS_ALIBABA_KEYS_FILE",base_url:"https://dashscope-intl.aliyuncs.com/compatible-mode/v1",base_env:"ATLAS_ALIBABA_BASE_URL"},
    Prov{name:"mistral",label:"Mistral",menu_desc:"Mistral models — PAID, billed to your Mistral account.",desc:"Mistral models — PAID, billed to your Mistral account.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"",def_model:"mistral-large-latest",model_env:"ATLAS_MISTRAL_MODEL",key_rel:"mistral_data/keys.txt",key_env:"ATLAS_MISTRAL_KEYS_FILE",base_url:"https://api.mistral.ai/v1",base_env:"ATLAS_MISTRAL_BASE_URL"},
    Prov{name:"cohere",label:"Cohere",menu_desc:"Command models — PAID beyond any trial limits.",desc:"Command models — PAID beyond any trial limits.",cat:"paid",tier:"paid",behavior:"paid",requires:true,prefix:"",def_model:"command-a-plus-05-2026",model_env:"ATLAS_COHERE_MODEL",key_rel:"cohere_data/keys.txt",key_env:"ATLAS_COHERE_KEYS_FILE",base_url:"https://api.cohere.ai/compatibility/v1",base_env:"ATLAS_COHERE_BASE_URL"},
    Prov{name:"local",label:"Local model",menu_desc:"Your own server (llama.cpp/Ollama/LM Studio/vLLM) — give Atlas its URL",desc:"Your own server — give Atlas its URL.",cat:"local",tier:"local",behavior:"openrouter",requires:false,prefix:"",def_model:"local-model",model_env:"ATLAS_LOCAL_MODEL",key_rel:"local_data/keys.txt",key_env:"",base_url:"http://127.0.0.1:8000/v1",base_env:"ATLAS_LOCAL_BASE_URL"},
];
fn normalize_provider(name: &str) -> String {
    let n = name.trim().to_lowercase();
    match n.as_str() {
        "nv" => "nvidia".into(), "or" => "openrouter".into(), "gemini" => "google".into(),
        "kimi" => "moonshot".into(), "qwen" => "alibaba".into(), "grok" => "xai".into(),
        "claude" => "anthropic".into(), "gpt" => "openai".into(), _ => n,
    }
}
fn prov(name: &str) -> Option<&'static Prov> {
    let n = normalize_provider(name);
    PROVIDERS.iter().find(|p| p.name == n)
}
fn key_file(app: &App, p: &Prov) -> PathBuf {
    if !p.key_env.is_empty() {
        if let Some(v) = penv(p.key_env) { if !v.is_empty() { return PathBuf::from(v); } }
    }
    if p.name == "openrouter" {
        if let Some(v) = penv("KEY_FILE") { if !v.is_empty() { return PathBuf::from(v); } }
    }
    data_dir(app).join(p.key_rel)
}
fn read_runtime_provider(app: &App) -> Value {
    // config_service reads REPO_ROOT/data/proxy_data/runtime_provider.json
    let p = app.cfg.root.join("data/proxy_data/runtime_provider.json");
    match read_json(&p) {
        Some(v) if v.is_object() => v,
        _ => json!({"provider":"openrouter","model":""}),
    }
}
fn active_provider(app: &App) -> String {
    let p = data_dir(app).join("proxy_data/runtime_provider.json");
    if let Some(v) = read_json(&p) {
        let name = normalize_provider(&s(&v["provider"]));
        if prov(&name).is_some() { return name; }
    }
    let envp = normalize_provider(&penv_or("ATLAS_PROVIDER", "openrouter"));
    if prov(&envp).is_some() { envp } else { "openrouter".into() }
}
fn runtime_model_for(app: &App, provider: &str) -> Option<String> {
    let p = data_dir(app).join("proxy_data/runtime_provider.json");
    let v = read_json(&p)?;
    let fp = normalize_provider(&s(&v["provider"]));
    if !fp.is_empty() && fp != provider { return None; }
    let m = s(&v["model"]); let m = m.trim().to_string();
    if m.is_empty() { None } else { Some(m) }
}
fn default_model_for(app: &App, p: &Prov) -> String {
    if let Some(m) = runtime_model_for(app, p.name) { return m; }
    if p.name == "local" { return local_resolved(app).1; }
    if let Some(v) = penv(p.model_env) { return v; }
    if p.name == "openrouter" { if let Some(v) = penv("OPENROUTER_MODEL") { return v; } }
    p.def_model.into()
}
fn normalize_local_url(url: &str) -> String {
    let mut u = url.trim().trim_end_matches('/').to_string();
    if u.is_empty() { return "http://127.0.0.1:8000/v1".into(); }
    if !u.contains("://") { u = format!("http://{}", u); }
    if !u.ends_with("/v1") { u.push_str("/v1"); }
    u
}
fn local_slots(app: &App) -> (String, Value, Value) {
    // (active_source, custom{base_url,model,api_key}, managed{base_url,model,api_key_ref,runtime_version})
    let raw = read_json(&data_dir(app).join("local_data/config.json")).unwrap_or(json!({}));
    let custom_raw = raw.get("custom").filter(|v| v.is_object()).cloned();
    let managed_raw = raw.get("managed").filter(|v| v.is_object()).cloned();
    let (active, custom_raw, managed_raw) = if custom_raw.is_none() && managed_raw.is_none() {
        ("custom".to_string(), Some(raw.clone()), None)
    } else {
        let a = s(&raw["active_source"]).trim().to_lowercase();
        (if a == "managed" { a } else { "custom".into() }, custom_raw, managed_raw)
    };
    let c = custom_raw.unwrap_or(json!({}));
    let model = s(&c["model"]); let model = model.trim();
    let custom = json!({
        "base_url": normalize_local_url(&s(&c["base_url"])),
        "model": if model.is_empty() { "local-model".into() } else { model.to_string() },
        "api_key": s(&c["api_key"]).trim(),
    });
    let m = managed_raw.unwrap_or(json!({}));
    let murl = s(&m["base_url"]); let murl = murl.trim();
    let aref = s(&m["api_key_ref"]); let aref = aref.trim();
    let managed = json!({
        "base_url": if murl.is_empty() { String::new() } else { normalize_local_url(murl) },
        "model": s(&m["model"]).trim(),
        "api_key_ref": if aref.is_empty() { "api_keys.txt".into() } else { aref.to_string() },
        "runtime_version": s(&m["runtime_version"]).trim(),
    });
    (active, custom, managed)
}
fn managed_key(app: &App, aref: &str) -> String {
    let local_dir = data_dir(app).join("local_data");
    let cand = if Path::new(aref).is_absolute() { PathBuf::from(aref) } else { local_dir.join(aref) };
    let (Ok(canon), Ok(base)) = (cand.canonicalize(), local_dir.canonicalize()) else { return String::new() };
    if !canon.starts_with(&base) { return String::new(); }
    std::fs::read_to_string(canon).unwrap_or_default().lines()
        .map(|l| l.trim()).find(|l| !l.is_empty()).unwrap_or("").to_string()
}
fn local_resolved(app: &App) -> (String, String, String) {
    // (base_url, model, api_key) env-applied — never serialised whole.
    let (active, custom, managed) = local_slots(app);
    let (mut base, mut model, mut key) = if active == "managed" {
        let b = s(&managed["base_url"]); let m = s(&managed["model"]);
        (if b.is_empty() { "http://127.0.0.1:8000/v1".into() } else { b },
         if m.is_empty() { "local-model".into() } else { m },
         managed_key(app, &s(&managed["api_key_ref"])))
    } else {
        (s(&custom["base_url"]), s(&custom["model"]), s(&custom["api_key"]))
    };
    if let Some(v) = penv("ATLAS_LOCAL_BASE_URL") { if !v.is_empty() { base = normalize_local_url(&v); } }
    if let Some(v) = penv("ATLAS_LOCAL_MODEL") { if !v.is_empty() { model = v; } }
    if let Some(v) = penv("ATLAS_LOCAL_API_KEY") { if !v.is_empty() { key = v; } }
    (base, model, key)
}
fn env_overrides() -> Value {
    let mut vars = Map::new();
    for name in ["ATLAS_LOCAL_BASE_URL", "ATLAS_LOCAL_MODEL", "ATLAS_LOCAL_API_KEY"] {
        if let Some(v) = penv(name) {
            if !v.is_empty() {
                vars.insert(name.into(), if name.ends_with("API_KEY") { json!(true) } else { json!(v) });
            }
        }
    }
    let active = !vars.is_empty();
    let warning = if active {
        let mut names: Vec<String> = vars.keys().cloned().collect(); names.sort();
        format!("Env override active: {} — stored local config is ignored until the env var is unset.", names.join(", "))
    } else { String::new() };
    json!({"active": active, "vars": vars, "warning": warning})
}
fn sanitise_slot(slot: &Value, is_managed: bool) -> Value {
    let has = !s(&slot["api_key"]).is_empty()
        || (!s(&slot["base_url"]).is_empty() && !s(&slot["api_key_ref"]).is_empty());
    json!({
        "base_url": s(&slot["base_url"]),
        "model": s(&slot["model"]),
        "has_api_key": has,
        "runtime_version": if is_managed { json!(s(&slot["runtime_version"])) } else { Value::Null },
    })
}
fn local_config(app: &App) -> Value {
    let (active, custom, managed) = local_slots(app);
    let c = sanitise_slot(&custom, false);
    let m = sanitise_slot(&managed, true);
    let act = if active == "managed" { &m } else { &c };
    json!({
        "active_source": active, "custom": c, "managed": m,
        "base_url": act["base_url"], "model": act["model"],
        "has_api_key": act["has_api_key"], "env_overrides": env_overrides(),
    })
}
fn resolved(app: &App) -> Value {
    let runtime = read_runtime_provider(app);
    let mut provider = s(&runtime["provider"]).to_lowercase();
    if prov(&provider).is_none() { provider = active_provider(app); }
    let p = prov(&provider).unwrap();
    let rmodel = s(&runtime["model"]);
    let def_model = if !rmodel.is_empty() { rmodel } else { default_model_for(app, p) };
    let active = active_provider(app);
    let ap = prov(&active).unwrap();
    let force_suffix = match p.name { "openrouter" => "OR".into(), "nvidia" => "NV".into(),
        n => n.to_uppercase() };
    let force = penv_bool(&format!("FORCE_DEFAULT_MODEL_{}", force_suffix),
                          penv_bool("FORCE_DEFAULT_MODEL", true));
    json!({
        "provider": provider,
        "default_model": def_model,
        "listen": format!("{}:{}", penv_or("LISTEN_HOST", "127.0.0.1"), penv_int(&["LISTEN_PORT"], 8788)),
        "key_file": key_file(app, ap).to_string_lossy(),
        "requires_key": p.requires,
        "tier": p.tier,
        "category": p.cat,
        "local": local_config(app),
        "runtime_provider_file": data_dir(app).join("proxy_data/runtime_provider.json").to_string_lossy(),
        "context_window": penv_int(&["ATLAS_MODEL_CONTEXT_WINDOW", "MODEL_CONTEXT_WINDOW"], 200000),
        "force_default_model": force,
        "max_input_tokens": penv_int(&["ATLAS_PROXY_MAX_INPUT_TOKENS", "MAX_INPUT_TOKENS"], 180000),
        "max_retries": penv_int(&["ATLAS_PROXY_MAX_RETRIES", "MAX_RETRIES"], 5),
        "max_concurrent_per_key": penv_int(&["ATLAS_PROXY_MAX_CONCURRENT_PER_KEY", "MAX_CONCURRENT_PER_KEY"], 24),
        "cooldown_base_seconds": penv_float(&["ATLAS_PROXY_COOLDOWN_SECONDS", "COOLDOWN_BASE_SECONDS"], 45.0),
        "suspend_seconds": penv_float(&["ATLAS_PROXY_SUSPEND_SECONDS", "SUSPEND_SECONDS"], 600.0),
    })
}
fn claude_classifier_available(app: &App) -> bool {
    if penv("ATLAS_CLAUDE_AUTO_MODE").map(|v| v.trim() == "1").unwrap_or(false) { return true; }
    let runtime = read_runtime_provider(app);
    if s(&runtime["provider"]).to_lowercase() != "anthropic" { return false; }
    let p = prov("anthropic").unwrap();
    std::fs::read_to_string(key_file(app, p)).unwrap_or_default().lines()
        .any(|l| { let t = l.trim(); !t.is_empty() && !t.starts_with('#') })
}

// ---------- keys (masked only) ----------
fn mask_key(k: &str) -> String {
    let chars: Vec<char> = k.chars().collect();
    if chars.len() <= 12 { return "••••".into(); }
    format!("{}…{}", chars[..6].iter().collect::<String>(),
            chars[chars.len()-4..].iter().collect::<String>())
}
fn fingerprint(k: &str) -> String { hex(&Sha256::digest(k.as_bytes()))[..12].to_string() }
fn key_lines(app: &App, p: &Prov) -> Vec<String> {
    std::fs::read_to_string(key_file(app, p)).unwrap_or_default()
        .lines().map(|l| l.to_string()).collect()
}
fn configured_counts(app: &App, p: &Prov) -> Value {
    if !p.requires { return json!({"total":0,"enabled":0,"disabled":0,"keyless":true}); }
    let (mut en, mut dis) = (0i64, 0i64);
    for ln in key_lines(app, p) {
        let t = ln.trim();
        if !t.is_empty() && !t.starts_with('#') && (p.prefix.is_empty() || t.starts_with(p.prefix)) { en += 1; }
        else if t.starts_with('#') {
            let rest = t[1..].trim();
            if !rest.is_empty() && (p.prefix.is_empty() || rest.starts_with(p.prefix)) { dis += 1; }
        }
    }
    json!({"total": en + dis, "enabled": en, "disabled": dis, "keyless": false})
}
fn list_keys(app: &App, p: &Prov, live: &HashMap<i64, Value>) -> Vec<Value> {
    if !p.requires { return vec![]; }
    let lines = key_lines(app, p);
    let mut out = Vec::new();
    let mut pool_index: i64 = -1;
    let mut seen: HashSet<String> = HashSet::new();
    for (i, ln) in lines.iter().enumerate() {
        let t = ln.trim();
        if t.is_empty() || t.starts_with('#') || (!p.prefix.is_empty() && !t.starts_with(p.prefix)) { continue; }
        let (this_pool, d) = if seen.contains(t) {
            (Value::Null, json!({}))
        } else {
            seen.insert(t.to_string()); pool_index += 1;
            (json!(pool_index), live.get(&pool_index).cloned().unwrap_or(json!({})))
        };
        out.push(json!({
            "provider": p.name,
            "last4": if t.chars().count() > 4 { t.chars().skip(t.chars().count()-4).collect::<String>() } else { String::new() },
            "index": i, "pool_index": this_pool, "masked": mask_key(t),
            "fingerprint": fingerprint(t), "enabled": true,
            "state": d.get("state").cloned().unwrap_or(json!("UNKNOWN")),
            "in_flight": d.get("in_flight").cloned().unwrap_or(json!(0)),
            "consecutive_errors": d.get("consecutive_errors").cloned().unwrap_or(json!(0)),
            "total_requests": d.get("total_requests").cloned().unwrap_or(json!(0)),
            "total_errors": d.get("total_errors").cloned().unwrap_or(json!(0)),
            "last_status": d.get("last_status").cloned().unwrap_or(Value::Null),
            "last_latency_ms": d.get("last_latency_ms").cloned().unwrap_or(Value::Null),
            "cooldown_remaining_s": d.get("cooldown_remaining_s").cloned().unwrap_or(json!(0)),
        }));
    }
    for (j, ln) in lines.iter().enumerate() {
        let t = ln.trim();
        if t.starts_with('#') {
            let rest = t[1..].trim();
            if !rest.is_empty() && (p.prefix.is_empty() || rest.starts_with(p.prefix)) {
                out.push(json!({
                    "provider": p.name,
                    "last4": if rest.chars().count() > 4 { rest.chars().skip(rest.chars().count()-4).collect::<String>() } else { String::new() },
                    "index": j, "pool_index": Value::Null, "masked": mask_key(rest),
                    "fingerprint": fingerprint(rest), "enabled": false, "state": "DISABLED",
                    "in_flight": 0, "consecutive_errors": 0, "total_requests": 0,
                    "total_errors": 0, "last_status": Value::Null,
                    "last_latency_ms": Value::Null, "cooldown_remaining_s": 0,
                }));
            }
        }
    }
    out
}
fn first_key(app: &App, p: &Prov) -> String {
    // Server-side only (catalogue fetch auth header); never serialised.
    let mut seen = HashSet::new();
    for ln in key_lines(app, p) {
        let t = ln.trim();
        if t.is_empty() || t.starts_with('#') || (!p.prefix.is_empty() && !t.starts_with(p.prefix)) { continue; }
        if seen.insert(t.to_string()) { return t.to_string(); }
    }
    String::new()
}

// ---------- proxy client ----------
fn proxy_addr(app: &App) -> (String, u16) {
    if let Ok(u) = std::env::var("ATLAS_PROXY_URL") {
        if !u.is_empty() {
            let rest = u.split("://").nth(1).unwrap_or(&u);
            let hostport = rest.split('/').next().unwrap_or("");
            if let Some((h, p)) = hostport.rsplit_once(':') {
                if let Ok(port) = p.parse() { return (h.trim_matches(['[', ']']).into(), port); }
            }
            return (hostport.into(), if u.starts_with("https") { 443 } else { 80 });
        }
    }
    let port = env_file_map(app).get("LISTEN_PORT")
        .and_then(|v| v.parse::<u16>().ok()).filter(|p| *p >= 1)
        .unwrap_or(8788);
    ("127.0.0.1".into(), port)
}
fn http_get_json(host: &str, port: u16, path: &str, timeout_ms: u64) -> Result<Value, String> {
    use std::net::ToSocketAddrs;
    let addr = (host, port).to_socket_addrs().map_err(|_| "unreachable".to_string())?
        .next().ok_or_else(|| "unreachable".to_string())?;
    let dur = std::time::Duration::from_millis(timeout_ms);
    let mut stream = std::net::TcpStream::connect_timeout(&addr, dur)
        .map_err(|e| if e.kind() == std::io::ErrorKind::TimedOut { "timeout".to_string() } else { "unreachable".to_string() })?;
    stream.set_read_timeout(Some(dur)).ok();
    stream.set_write_timeout(Some(dur)).ok();
    let req = format!("GET {} HTTP/1.1\r\nHost: {}:{}\r\nAccept: application/json\r\nConnection: close\r\n\r\n", path, host, port);
    stream.write_all(req.as_bytes()).map_err(|_| "unreachable".to_string())?;
    let mut raw = Vec::new();
    let mut buf = [0u8; 65536];
    loop {
        match stream.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => { raw.extend_from_slice(&buf[..n]); if raw.len() > 8_000_000 { break; } }
            Err(e) => {
                if raw.is_empty() {
                    return Err(if e.kind() == std::io::ErrorKind::WouldBlock
                        || e.kind() == std::io::ErrorKind::TimedOut { "timeout".to_string() } else { "unreachable".to_string() });
                }
                break;
            }
        }
    }
    let text = String::from_utf8_lossy(&raw).into_owned();
    let (head, body) = text.split_once("\r\n\r\n").ok_or("bad_json")?;
    let status: i64 = head.split_whitespace().nth(1).and_then(|s| s.parse().ok()).unwrap_or(0);
    if !(200..300).contains(&status) { return Err("http".into()); }
    let body = if head.to_lowercase().contains("transfer-encoding: chunked") {
        decode_chunked(body)
    } else { body.to_string() };
    let v: Value = serde_json::from_str(body.trim()).map_err(|_| "bad_json".to_string())?;
    if !v.is_object() { return Err("bad_json".into()); }
    Ok(v)
}
fn decode_chunked(body: &str) -> String {
    let mut out = String::new(); let mut rest = body;
    loop {
        let Some((line, after)) = rest.split_once("\r\n") else { break };
        let Ok(n) = usize::from_str_radix(line.trim(), 16) else { break };
        if n == 0 { break; }
        let take = n.min(after.len());
        out.push_str(&after[..take]);
        rest = &after[take.min(after.len())..];
        rest = rest.strip_prefix("\r\n").unwrap_or(rest);
    }
    out
}
fn proxy_get(app: &App, path: &str, timeout_ms: u64) -> Result<Value, String> {
    let (h, p) = proxy_addr(app);
    http_get_json(&h, p, path, timeout_ms)
}
struct ProxyCache { kh_at: f64, kh: Option<Value>, live_at: f64, live: Option<Value>, last_good: Option<(f64, Value)> }
fn proxy_cache() -> &'static Mutex<ProxyCache> {
    static C: OnceLock<Mutex<ProxyCache>> = OnceLock::new();
    C.get_or_init(|| Mutex::new(ProxyCache { kh_at: 0.0, kh: None, live_at: 0.0, live: None, last_good: None }))
}
fn mono() -> f64 {
    static START: OnceLock<std::time::Instant> = OnceLock::new();
    START.get_or_init(std::time::Instant::now).elapsed().as_secs_f64()
}
fn key_health(app: &App) -> Option<Value> {
    {
        let c = proxy_cache().lock().unwrap();
        if c.kh_at > 0.0 && mono() - c.kh_at < 2.0 { return c.kh.clone(); }
    }
    let v = proxy_get(app, "/health/keys", 3000).ok();
    let mut c = proxy_cache().lock().unwrap();
    c.kh_at = mono(); c.kh = v.clone();
    v
}
fn live_by_index(app: &App) -> HashMap<i64, Value> {
    let mut m = HashMap::new();
    if let Some(kh) = key_health(app) {
        if let Some(keys) = kh["keys"].as_array() {
            for d in keys {
                if let Some(i) = d["index"].as_i64() { m.insert(i, d.clone()); }
            }
        }
    }
    m
}
fn live_summary(app: &App) -> Value {
    {
        let c = proxy_cache().lock().unwrap();
        if c.live_at > 0.0 && mono() - c.live_at < 2.0 {
            if let Some(v) = &c.live { return v.clone(); }
        }
    }
    let app2 = app.clone(); let app3 = app.clone();
    let (h_res, kh, root_res) = std::thread::scope(|sc| {
        let fh = sc.spawn(|| proxy_get(app, "/health", 2000));
        let fk = sc.spawn(|| key_health(&app2));
        let fr = sc.spawn(|| proxy_get(&app3, "/", 2000));
        (fh.join().unwrap_or(Err("unreachable".into())),
         fk.join().unwrap_or(None),
         fr.join().unwrap_or(Err("unreachable".into())))
    });
    let (h, err) = match &h_res { Ok(v) => (Some(v.clone()), None), Err(e) => (None, Some(e.clone())) };
    let (root, root_err) = match &root_res { Ok(v) => (Some(v.clone()), None), Err(e) => (None, Some(e.clone())) };
    let reachable = h.is_some() || kh.is_some() || root.is_some();
    if !reachable {
        let c = proxy_cache().lock().unwrap();
        if let Some((at, good)) = &c.last_good {
            if mono() - at < 20.0 {
                let mut stale = good.clone();
                stale["stale"] = json!(true);
                stale["proxy_error"] = json!(err.clone().or(root_err).unwrap_or("unreachable".into()));
                return stale;
            }
        }
    }
    let h = h.unwrap_or(json!({}));
    let kh = kh.unwrap_or(json!({}));
    let root = root.unwrap_or(json!({}));
    let ks = if kh["summary"].is_object() { &kh["summary"] }
        else if h["keys"].is_object() { &h["keys"] } else { &Value::Null };
    let out = json!({
        "reachable": reachable,
        "stale": false,
        "proxy_error": if reachable && err.is_none() { Value::Null } else { json!(err) },
        "checked_at": now(),
        "proxy": {
            "status": if !s(&h["status"]).is_empty() { s(&h["status"]) }
                      else if reachable { "ok".into() } else { "unreachable".into() },
            "listen": s(&h["listen"]),
        },
        "keys": {
            "total": ks["total"].as_i64().unwrap_or(0),
            "healthy": ks["healthy"].as_i64().unwrap_or(0),
            "cooling": ks["cooling"].as_i64().unwrap_or(0),
            "suspended": ks["suspended"].as_i64().unwrap_or(0),
            "in_flight": ks["in_flight"].as_i64().unwrap_or(0),
        },
        "service": if s(&root["service"]).is_empty() { "Atlas Proxy".into() } else { s(&root["service"]) },
        "version": s(&root["version"]),
        "provider": s(&root["provider"]),
        "default_model": s(&root["default_model"]),
    });
    let mut c = proxy_cache().lock().unwrap();
    c.live_at = mono(); c.live = Some(out.clone());
    if reachable { c.last_good = Some((mono(), out.clone())); }
    out
}

// ---------- log tail ----------
fn proxy_log_path(app: &App) -> PathBuf {
    match penv("ATLAS_PROXY_LOG") {
        Some(v) if !v.is_empty() => PathBuf::from(v),
        _ => app.cfg.root.join("proxy/logs/atlas-proxy.log"),
    }
}
fn redact(text: &str) -> String {
    let mut out = text.to_string();
    for pat in ["sk-", "nvapi-"] {
        loop {
            let Some(i) = out.find(pat) else { break };
            // require 8+ token chars after prefix (and a boundary-ish start)
            let rest = &out[i + pat.len()..];
            let n = rest.chars().take_while(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-').count();
            if n >= 8 {
                out = format!("{}«redacted»{}", &out[..i], &rest[rest.char_indices().nth(n).map(|(j,_)| j).unwrap_or(rest.len())..]);
            } else { break; }
        }
    }
    // authorization/api_key assignments + bare bearer
    let lower = out.to_lowercase();
    for needle in ["authorization", "api_key", "api-key", "apikey"] {
        if let Some(i) = lower.find(needle) {
            let tail = &out[i..];
            if let Some(sep) = tail.find([':', '=']) {
                let after = &tail[sep + 1..];
                let after = after.trim_start_matches([' ', '\t', '"', '\'']);
                let after = if after.to_lowercase().starts_with("bearer ") { &after[7..] } else { after };
                let tok_len = after.chars().take_while(|c| !c.is_whitespace() && *c != '"' && *c != '\'' && *c != ',' && *c != '}').count();
                if tok_len > 0 {
                    let start = out.len() - after.len();
                    let end = start + after.char_indices().nth(tok_len).map(|(j,_)| j).unwrap_or(after.len());
                    out = format!("{}«redacted»{}", &out[..start], &out[end..]);
                }
            }
            break;
        }
    }
    let lower = out.to_lowercase();
    if let Some(i) = lower.find("bearer ") {
        let after = &out[i + 7..];
        let n = after.chars().take_while(|c| c.is_ascii_alphanumeric() || "._-~+/=".contains(*c)).count();
        if n >= 8 {
            let end = i + 7 + after.char_indices().nth(n).map(|(j,_)| j).unwrap_or(after.len());
            out = format!("{}«redacted»{}", &out[..i], &out[end..]);
        }
    }
    out
}
fn summarize_error_body(body: &str) -> String {
    let mut kept = Vec::new();
    for key in ["\"type\"", "\"message\""] {
        let mut rest = body;
        while let Some(i) = rest.find(key) {
            let tail = &rest[i..];
            if let Some(colon) = tail.find(':') {
                let after = tail[colon + 1..].trim_start();
                if after.starts_with('"') {
                    if let Some(end) = after[1..].find('"') {
                        kept.push(format!("{}: \"{}\"", key, &after[1..1 + end]));
                    }
                }
            }
            rest = &tail[key.len()..];
        }
    }
    let joined = if kept.is_empty() { "«body omitted»".to_string() } else { kept.join(" ") };
    redact(&joined).chars().take(300).collect()
}
fn tz_offset() -> i64 {
    static C: OnceLock<Mutex<(f64, i64)>> = OnceLock::new();
    let c = C.get_or_init(|| Mutex::new((0.0, 0)));
    let mut g = c.lock().unwrap();
    if g.0 > 0.0 && mono() - g.0 < 3600.0 { return g.1; }
    let (_, out) = run_text(&["date", "+%z"], None, 2);
    let off = if out.len() == 5 {
        let sign = if out.starts_with('-') { -1 } else { 1 };
        let hh: i64 = out[1..3].parse().unwrap_or(0);
        let mm: i64 = out[3..5].parse().unwrap_or(0);
        sign * (hh * 3600 + mm * 60)
    } else { 0 };
    *g = (mono(), off);
    off
}
fn wallclock(secs: i64) -> f64 {
    let ts = now();
    let local = ts + tz_offset();
    let base = ts - local.rem_euclid(86400);
    let mut t = base + secs;
    if t > ts + 60 { t -= 86400; }
    t as f64
}
fn parse_hms(line: &str) -> Option<(i64, &str)> {
    // "HH:MM:SS LEVEL rest"
    let b = line.as_bytes();
    if b.len() < 10 || b[2] != b':' || b[5] != b':' { return None; }
    let h: i64 = line[0..2].parse().ok()?;
    let m: i64 = line[3..5].parse().ok()?;
    let sec: i64 = line[6..8].parse().ok()?;
    Some((h * 3600 + m * 60 + sec, line[8..].trim_start()))
}
fn is_rid(s: &str) -> bool {
    (4..=12).contains(&s.len()) && s.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
}
fn normalize_level(level: &str, msg: &str) -> String {
    let mut lvl = level.to_uppercase();
    if lvl == "WARN" { lvl = "WARNING".into(); }
    if lvl == "FATAL" || lvl == "CRITICAL" { lvl = "ERROR".into(); }
    if lvl == "ERROR" || lvl == "SUCCESS" { return lvl; }
    let status = find_status(msg);
    if msg.contains("upstream_error_body") || msg.contains('✗') { return "ERROR".into(); }
    if let Some(st) = status {
        if st >= 400 {
            if st == 408 || st == 429 || msg.to_lowercase().contains("retry") { return "WARNING".into(); }
            return "ERROR".into();
        }
    }
    if msg.contains("upstream rejected") || msg.contains("all keys unhealthy") {
        return if lvl == "INFO" { "WARNING".into() } else { lvl };
    }
    if lvl.is_empty() { "INFO".into() } else { lvl }
}
fn find_status(msg: &str) -> Option<i64> {
    if let Some(i) = msg.find("status=") {
        let rest = &msg[i + 7..];
        let digits: String = rest.chars().take_while(|c| c.is_ascii_digit()).collect();
        if digits.len() == 3 { return digits.parse().ok(); }
    }
    for mark in ['✗', '⚠'] {
        if let Some(i) = msg.find(mark) {
            let tail = &msg[i + mark.len_utf8()..];
            for tok in tail.split_whitespace() {
                if tok.len() == 3 && tok.chars().all(|c| c.is_ascii_digit()) {
                    return tok.parse().ok();
                }
            }
        }
    }
    None
}
fn collapse_key(msg: &str) -> String {
    let mut statuses = Vec::new();
    let mut rest = msg;
    while let Some(i) = rest.find("status=") {
        let tail = &rest[i + 7..];
        let d: String = tail.chars().take_while(|c| c.is_ascii_digit()).collect();
        if d.len() == 3 { statuses.push(d); }
        rest = &tail[1.min(tail.len())..];
    }
    let mut key = String::new();
    let mut chars = msg.chars().peekable();
    let mut word = String::new();
    let flush = |word: &mut String, key: &mut String| {
        if word.is_empty() { return; }
        if let Some(stripped) = word.strip_prefix("req=") {
            if is_rid(stripped) { key.push_str("req=#"); word.clear(); return; }
        }
        if word.len() >= 8 && word.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()) {
            key.push('#'); word.clear(); return;
        }
        let mut last_digit = false;
        for c in word.chars() {
            if c.is_ascii_digit() { if !last_digit { key.push('#'); } last_digit = true; }
            else { key.push(c); last_digit = false; }
        }
        word.clear();
    };
    while let Some(c) = chars.next() {
        if c.is_whitespace() { flush(&mut word, &mut key); key.push(c); }
        else { word.push(c); }
    }
    flush(&mut word, &mut key);
    format!("{}|{}", key, statuses.join(","))
}
struct LogData { records: Vec<Value>, raw: Vec<Value>, errors: Vec<Value> }
fn parse_log_lines(lines: &[String]) -> LogData {
    let mut records: Vec<Value> = Vec::new();
    let mut by_id: HashMap<String, usize> = HashMap::new();
    let mut raw: Vec<Value> = Vec::new();
    let mut errors: Vec<Value> = Vec::new();
    for line in lines {
        let line = line.trim_end_matches('\n');
        if line.trim().is_empty() { continue; }
        let Some((secs, rest)) = parse_hms(line) else { continue };
        let ts = wallclock(secs);
        let mut parts = rest.splitn(2, char::is_whitespace);
        let level_raw = parts.next().unwrap_or("");
        let msg_raw = parts.next().unwrap_or("").trim_start();
        // raw entry
        let mut msg = redact(msg_raw).chars().take(300).collect::<String>();
        if let Some(parsed) = parse_req_line(secs, rest) {
            if parsed["kind"] == "error" {
                msg = format!("req={} upstream_error_body status={} {}",
                    s(&parsed["id"]), inum(&parsed["status"]), s(&parsed["detail"]));
            }
            let level = normalize_level(level_raw, &msg);
            raw.push(json!({"ts": ts, "level": level, "msg": msg,
                            "_ck": collapse_key(&msg)}));
            if parsed["kind"] == "warn" || parsed["kind"] == "error" {
                errors.push(parsed.clone());
            }
            let rid = s(&parsed["id"]);
            if rid.is_empty() { continue; }
            let idx = match by_id.get(&rid) {
                Some(&i) if i < records.len() && s(&records[i]["id"]) == rid => i,
                _ => {
                    records.push(json!({
                        "id": rid, "ts": ts, "provider": "", "format": "", "model": "",
                        "stream": false, "key_index": Value::Null, "status": Value::Null,
                        "ok": Value::Null, "duration_ms": Value::Null, "detail": "",
                        "state": "open",
                    }));
                    let i = records.len() - 1;
                    by_id.insert(rid.clone(), i);
                    i
                }
            };
            let rec = &mut records[idx];
            match s(&parsed["kind"]).as_str() {
                "start" => {
                    rec["provider"] = parsed["provider"].clone();
                    rec["format"] = parsed["format"].clone();
                    rec["model"] = parsed["model"].clone();
                    rec["stream"] = parsed["stream"].clone();
                }
                "keyreq" => {
                    rec["key_index"] = parsed["key_index"].clone();
                    rec["status"] = parsed["status"].clone();
                }
                "warn" | "error" => {
                    if inum(&parsed["status"]) != 0 { rec["status"] = parsed["status"].clone(); }
                    if !parsed["key_index"].is_null() { rec["key_index"] = parsed["key_index"].clone(); }
                    rec["detail"] = parsed["detail"].clone();
                    let st = parsed["status"].as_i64();
                    if parsed["kind"] == "error"
                        || st.map(|x| x >= 400 && x != 408 && x != 429).unwrap_or(false) {
                        rec["ok"] = json!(false);
                    }
                }
                "done" => {
                    if inum(&parsed["status"]) != 0 { rec["status"] = parsed["status"].clone(); }
                    rec["ok"] = parsed["ok"].clone();
                    rec["state"] = json!(if parsed["ok"].as_bool().unwrap_or(false) { "done" } else { "failed" });
                    let start = fnum(&rec["ts"]);
                    rec["duration_ms"] = json!(((ts - start) * 1000.0).max(0.0) as i64);
                }
                _ => {}
            }
        } else {
            let level = normalize_level(level_raw, &msg);
            raw.push(json!({"ts": ts, "level": level, "msg": msg,
                            "_ck": collapse_key(&msg)}));
        }
    }
    if records.len() > 400 { records = records.split_off(records.len() - 400); }
    if raw.len() > 5000 { raw = raw.split_off(raw.len() - 5000); }
    if errors.len() > 200 { errors = errors.split_off(errors.len() - 200); }
    LogData { records, raw, errors }
}
fn parse_req_line(secs: i64, rest: &str) -> Option<Value> {
    // rest = "LEVEL body"
    let mut it = rest.splitn(2, char::is_whitespace);
    let level = it.next().unwrap_or("");
    let body = it.next().unwrap_or("").trim_start();
    let ts = wallclock(secs);
    // start: ▶ <id> <TAG> <model> [provider=x] [STREAM]
    if let Some(after) = body.strip_prefix('▶') {
        let toks: Vec<&str> = after.split_whitespace().collect();
        if toks.len() >= 3 && is_rid(toks[0]) {
            let tag = toks[1];
            let provider = body.split_whitespace()
                .find_map(|t| t.strip_prefix("provider="))
                .map(|p| p.chars().take_while(|c| c.is_ascii_alphanumeric() || "._-".contains(*c)).collect::<String>())
                .unwrap_or_else(|| if ["OPENAI","ANTHROPIC","KILO"].contains(&tag.to_uppercase().as_str()) {
                    String::new() } else { tag.to_lowercase() });
            let format = if ["OPENAI","ANTHROPIC","KILO"].contains(&tag.to_uppercase().as_str()) {
                tag.to_uppercase() } else { String::new() };
            return Some(json!({"kind":"start","ts":ts,"id":toks[0],"provider":provider,
                "format":format,"model":toks[2],
                "stream": body.split_whitespace().any(|t| t.to_uppercase() == "STREAM")}));
        }
        return None;
    }
    // done: ✓/✗/⚠ [REQ] <id> [status] [tail]
    for mark in ['✓', '✗', '⚠'] {
        if let Some(after) = body.strip_prefix(mark) {
            let toks: Vec<&str> = after.split_whitespace().collect();
            let mut i = 0;
            if toks.get(0) == Some(&"REQ") { i = 1; }
            if let Some(rid) = toks.get(i) {
                if is_rid(rid) {
                    let status = toks.get(i + 1)
                        .and_then(|t| if t.chars().all(|c| c.is_ascii_digit()) { t.parse::<i64>().ok() } else { None });
                    let tail = if status.is_some() { toks.get(i + 2).copied().unwrap_or("") }
                        else { toks.get(i + 1).copied().unwrap_or("") };
                    let ok = (level == "SUCCESS" || level == "INFO")
                        && !status.map(|x| x >= 400).unwrap_or(false);
                    return Some(json!({"kind":"done","ts":ts,"id":rid,"ok":ok,
                        "status": status.map(|x| json!(x)).unwrap_or(Value::Null), "tail": tail}));
                }
            }
            return None;
        }
    }
    // req=<id> ...
    if let Some(after) = body.strip_prefix("req=") {
        let rid: String = after.chars().take_while(|c| c.is_ascii_hexdigit()).collect();
        if !is_rid(&rid) { return None; }
        let tail = after[rid.len()..].trim_start();
        if let Some(eb) = tail.strip_prefix("upstream_error_body") {
            let eb = eb.trim_start();
            if let Some(st) = eb.strip_prefix("status=") {
                let digits: String = st.chars().take_while(|c| c.is_ascii_digit()).collect();
                let body_part = st[digits.len()..].trim_start().strip_prefix("body=").unwrap_or("");
                return Some(json!({"kind":"error","ts":ts,"id":rid,
                    "status": digits.parse::<i64>().unwrap_or(0),
                    "detail": summarize_error_body(body_part)}));
            }
            return None;
        }
        if let Some(ki) = tail.strip_prefix("key_idx=") {
            let digits: String = ki.chars().take_while(|c| c.is_ascii_digit()).collect();
            let key_index: i64 = digits.parse().unwrap_or(0);
            let rest2 = ki[digits.len()..].trim_start();
            if let Some(st) = rest2.strip_prefix("status=") {
                let sd: String = st.chars().take_while(|c| c.is_ascii_digit()).collect();
                // RE_KEYREQ requires status right after key_idx; warn form has
                // other text before status=. Distinguish by what follows:
                // keyreq line ends/continues with stream= etc. Python tries
                // KEYREQ first, so status= here is always keyreq.
                return Some(json!({"kind":"keyreq","ts":ts,"id":rid,
                    "key_index":key_index,"status":sd.parse::<i64>().unwrap_or(0)}));
            }
            return Some(json!({"kind":"warn","ts":ts,"id":rid,"key_index":key_index,
                "status": find_status(rest2).map(|x| json!(x)).unwrap_or(Value::Null),
                "detail": redact(rest2).chars().take(200).collect::<String>()}));
        }
    }
    None
}
fn log_data(app: &App) -> std::sync::Arc<LogData> {
    static C: OnceLock<Mutex<Option<(String, u128, u64, std::sync::Arc<LogData>)>>> = OnceLock::new();
    let cache = C.get_or_init(|| Mutex::new(None));
    let path = proxy_log_path(app);
    let meta = std::fs::metadata(&path).ok();
    let (mtime, size) = meta.as_ref().map(|m| (
        m.modified().ok().and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_nanos()).unwrap_or(0), m.len())).unwrap_or((0, 0));
    {
        let g = cache.lock().unwrap();
        if let Some((p, mt, sz, data)) = &*g {
            if *p == path.to_string_lossy() && *mt == mtime && *sz == size {
                return data.clone();
            }
        }
    }
    let lines = read_log_tail(&path, 4000, 16 * 1024 * 1024);
    let data = std::sync::Arc::new(parse_log_lines(&lines));
    *cache.lock().unwrap() = Some((path.to_string_lossy().into_owned(), mtime, size, data.clone()));
    data
}
fn read_log_tail(path: &Path, max_lines: usize, max_bytes: u64) -> Vec<String> {
    use std::io::{Seek, SeekFrom};
    let Ok(mut f) = std::fs::File::open(path) else { return vec![] };
    let size = f.metadata().map(|m| m.len()).unwrap_or(0);
    if size == 0 { return vec![]; }
    let start = size.saturating_sub(max_bytes);
    if f.seek(SeekFrom::Start(start)).is_err() { return vec![]; }
    let mut buf = Vec::new();
    if f.read_to_end(&mut buf).is_err() { return vec![]; }
    let text = String::from_utf8_lossy(&buf).into_owned();
    let mut lines: Vec<&str> = text.split('\n').collect();
    lines.pop(); // trailing partial / empty
    if start > 0 && !lines.is_empty() { lines.remove(0); }
    let skip = lines.len().saturating_sub(max_lines);
    lines[skip..].iter().map(|l| l.to_string()).collect()
}
fn derived_state(rec: &Value) -> String {
    let state = s(&rec["state"]);
    let state = if state.is_empty() { "open".into() } else { state };
    if state != "open" { return state; }
    let status = rec["status"].as_i64();
    if rec["ok"].as_bool() == Some(false)
        || status.map(|x| x >= 400 && x != 408 && x != 429).unwrap_or(false) {
        return "failed".into();
    }
    if now() as f64 - fnum(&rec["ts"]) > 900.0 { return "stalled".into(); }
    state
}
fn log_requests(app: &App, limit: usize) -> Vec<Value> {
    let data = log_data(app);
    let mut out: Vec<Value> = data.records.iter().map(|r| {
        let mut d = r.clone();
        d["state"] = json!(derived_state(r));
        d
    }).collect();
    out.reverse();
    out.truncate(limit);
    out
}
fn log_summary(app: &App) -> Value {
    let data = log_data(app);
    let total = data.records.len();
    let failed = data.records.iter()
        .filter(|r| ["failed", "stalled"].contains(&derived_state(r).as_str())).count();
    let lat: Vec<f64> = data.records.iter()
        .filter_map(|r| r["duration_ms"].as_f64()).filter(|x| *x != 0.0).collect();
    json!({
        "total": total, "failed": failed,
        "avg_latency_ms": if lat.is_empty() { Value::Null }
            else { json!(round1(lat.iter().sum::<f64>() / lat.len() as f64)) },
        "window": "session",
    })
}
fn log_recent_errors(app: &App, limit: usize) -> Vec<Value> {
    let data = log_data(app);
    let skip = data.errors.len().saturating_sub(limit);
    data.errors[skip..].to_vec()
}
fn log_raw_lines(app: &App, limit: usize, level: &str, query: &str) -> Vec<Value> {
    let data = log_data(app);
    let mut items: Vec<&Value> = data.raw.iter().collect();
    if !level.is_empty() {
        let lv = level.to_uppercase();
        items.retain(|r| s(&r["level"]) == lv);
    }
    if !query.is_empty() {
        let q = query.to_lowercase();
        items.retain(|r| s(&r["msg"]).to_lowercase().contains(&q));
    }
    let mut order: Vec<String> = Vec::new();
    let mut by_key: HashMap<String, Value> = HashMap::new();
    for r in items {
        let key = format!("{}|{}", s(&r["level"]), s(&r["_ck"]));
        if let Some(hit) = by_key.get_mut(&key) {
            hit["count"] = json!(inum(&hit["count"]) + 1);
            hit["ts"] = r["ts"].clone();
            hit["msg"] = r["msg"].clone();
            order.retain(|k| k != &key);
            order.push(key);
        } else {
            by_key.insert(key.clone(), json!({
                "ts": r["ts"], "level": r["level"], "msg": r["msg"],
                "count": 1, "first_ts": r["ts"],
            }));
            order.push(key);
        }
    }
    let skip = order.len().saturating_sub(limit);
    order[skip..].iter().map(|k| by_key[k].clone()).collect()
}

// ---------- analytics ----------
// Python analytics_service.Sampler ticks sample_now() immediately at
// startup then every 30s; it is the only writer of metric_samples.
// Lane C: a native sampler thread (start_sampler, hooked in main)
// ticks the same sample; the lazy on-read call stays as a belt-and-
// braces top-up when the newest row is at least one interval old.
// Row values mirror sample_now() exactly (dead proxy -> zeroes, latency
// NULL, throughput = tail total / 5).
fn analytics_sample_now(app: &App) {
    static LOCK: OnceLock<Mutex<()>> = OnceLock::new();
    let _g = LOCK.get_or_init(|| Mutex::new(())).lock().unwrap();
    let ts = now();
    let latest = rows_json(&app.cfg, "SELECT MAX(ts) AS ts FROM metric_samples");
    if let Some(l) = latest.first().and_then(|r| r["ts"].as_i64()) {
        if ts - l < 30 { return; }
    }
    let live = live_summary(app);
    let detail: Vec<Value> = key_health(app)
        .and_then(|kh| kh["keys"].as_array().cloned()).unwrap_or_default()
        .into_iter().filter(|d| d.is_object()).collect();
    let lat: Vec<f64> = detail.iter()
        .filter_map(|d| d["last_latency_ms"].as_f64())
        .filter(|x| *x != 0.0).collect();
    let total_req: i64 = detail.iter().map(|d| inum(&d["total_requests"])).sum();
    let total_err: i64 = detail.iter().map(|d| inum(&d["total_errors"])).sum();
    let avg_latency: Option<f64> = if lat.is_empty() { None }
        else { Some(round1(lat.iter().sum::<f64>() / lat.len() as f64)) };
    let error_rate = if total_req > 0 {
        round2(total_err as f64 / total_req as f64 * 100.0)
    } else { 0.0 };
    let throughput = round2(inum(&log_summary(app)["total"]) as f64 / 5.0);
    let x = conn(&app.cfg);
    let _ = x.execute(
        "INSERT INTO metric_samples (ts,active_reqs,total_keys,healthy_keys,\
         avg_latency_ms,error_rate,throughput) VALUES (?,?,?,?,?,?,?)",
        params![ts, inum(&live["keys"]["in_flight"]), inum(&live["keys"]["total"]),
                inum(&live["keys"]["healthy"]), avg_latency, error_rate, throughput]);
    let _ = x.execute("DELETE FROM metric_samples WHERE ts < ?",
                      params![ts - 60 * 24 * 3600]);
}
pub(crate) fn start_sampler(app: App) {
    static STARTED: OnceLock<()> = OnceLock::new();
    if STARTED.set(()).is_err() {
        return;
    }
    std::thread::Builder::new()
        .name("atlas-sampler".into())
        .spawn(move || loop {
            // sample_now() itself de-dupes rows younger than 30s, so a
            // restart inside the interval does not double-write.
            analytics_sample_now(&app);
            std::thread::sleep(std::time::Duration::from_secs(30));
        })
        .ok();
}
fn analytics_series(app: &App, hours: i64, bucket: i64) -> Vec<Value> {
    analytics_sample_now(app);
    let since = now() - hours * 3600;
    let rows = rows_json(&app.cfg, &format!(
        "SELECT ts,active_reqs,total_keys,healthy_keys,avg_latency_ms,error_rate \
         FROM metric_samples WHERE ts>={} ORDER BY ts", since));
    let mut out = Vec::new();
    let mut cur: Option<i64> = None;
    let (mut ar, mut hk, mut lat, mut er, mut n) = (0f64, 0f64, 0f64, 0f64, 0i64);
    let flush = |out: &mut Vec<Value>, b: i64, ar: f64, hk: f64, lat: f64, er: f64, n: i64| {
        if n > 0 {
            out.push(json!({"ts": b * bucket, "active_reqs": round2(ar / n as f64),
                "healthy_keys": round2(hk / n as f64),
                "avg_latency_ms": round2(lat / n as f64),
                "error_rate": round2(er / n as f64), "samples": n}));
        }
    };
    for r in &rows {
        let b = inum(&r["ts"]) / bucket;
        if cur != Some(b) {
            if let Some(cb) = cur { flush(&mut out, cb, ar, hk, lat, er, n); }
            cur = Some(b); ar = 0.0; hk = 0.0; lat = 0.0; er = 0.0; n = 0;
        }
        ar += fnum(&r["active_reqs"]); hk += fnum(&r["healthy_keys"]);
        lat += fnum(&r["avg_latency_ms"]); er += fnum(&r["error_rate"]); n += 1;
    }
    if let Some(cb) = cur { flush(&mut out, cb, ar, hk, lat, er, n); }
    out
}
fn model_usage(app: &App, limit: usize) -> Vec<Value> {
    // Python: counts dict insertion order is first-seen in
    // TAIL.requests(limit=2000) (newest first) and sorted(-requests) is
    // stable, so ties keep first-seen order, not alphabetical.
    let mut out: Vec<Value> = Vec::new();
    let mut pos: HashMap<String, usize> = HashMap::new();
    for r in log_requests(app, 2000) {
        let model = if s(&r["model"]).is_empty() { "unknown".into() } else { s(&r["model"]) };
        let i = match pos.get(&model) {
            Some(&i) => i,
            None => {
                pos.insert(model.clone(), out.len());
                out.push(json!({"model": model, "requests": 0, "errors": 0,
                                "provider": s(&r["provider"])}));
                out.len() - 1
            }
        };
        let e = &mut out[i];
        e["requests"] = json!(inum(&e["requests"]) + 1);
        if s(&r["state"]) == "failed" { e["errors"] = json!(inum(&e["errors"]) + 1); }
    }
    out.sort_by(|a, b| inum(&b["requests"]).cmp(&inum(&a["requests"])));
    out.truncate(limit);
    for e in &mut out {
        let req = inum(&e["requests"]);
        e["error_rate"] = json!(if req > 0 { round1(inum(&e["errors"]) as f64 / req as f64 * 100.0) } else { 0.0 });
    }
    out
}
fn key_utilisation(app: &App, limit: usize) -> Vec<Value> {
    let live = live_by_index(app);
    // Python RE_KEYREQ/RE_WARNREQ require key_idx=(\d+), so key_idx=-1
    // (the no-key lane) matches neither and the record's key_index stays
    // None; parse_req_line maps -1 to key 0, inflating it. Re-derive the
    // assignments from the same tail with Python semantics: the last
    // req=<id> key_idx=<digits> <rest> line per id wins, -1 assigns
    // nothing (and does not clear an earlier assignment).
    let mut assigned: HashMap<String, i64> = HashMap::new();
    for line in read_log_tail(&proxy_log_path(app), 4000, 16 * 1024 * 1024) {
        let toks: Vec<&str> = line.split_whitespace().collect();
        if toks.len() < 5 { continue; }
        let Some(rid) = toks[2].strip_prefix("req=") else { continue };
        if !(4..=12).contains(&rid.len())
            || !rid.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()) {
            continue;
        }
        let Some(ki) = toks[3].strip_prefix("key_idx=") else { continue };
        if ki.is_empty() || !ki.chars().all(|c| c.is_ascii_digit()) { continue; }
        if let Ok(n) = ki.parse::<i64>() { assigned.insert(rid.to_string(), n); }
    }
    // First-seen order over TAIL.requests (newest first); the stable
    // sort below keeps it for ties, like Python's dict + sorted.
    let mut pairs: Vec<(i64, i64)> = Vec::new();
    let mut pos: HashMap<i64, usize> = HashMap::new();
    for r in log_requests(app, 2000) {
        let Some(&ki) = assigned.get(&s(&r["id"])) else { continue };
        match pos.get(&ki) {
            Some(&i) => pairs[i].1 += 1,
            None => { pos.insert(ki, pairs.len()); pairs.push((ki, 1)); }
        }
    }
    let active = active_provider(app);
    let ap = prov(&active).unwrap();
    let mut masked: HashMap<i64, String> = HashMap::new();
    for k in list_keys(app, ap, &HashMap::new()) {
        if let Some(pi) = k["pool_index"].as_i64() { masked.insert(pi, s(&k["masked"])); }
    }
    pairs.sort_by(|a, b| b.1.cmp(&a.1));
    pairs.truncate(limit);
    pairs.iter().map(|(idx, n)| {
        let d = live.get(idx).cloned().unwrap_or(json!({}));
        json!({
            "index": idx,
            "masked": masked.get(idx).cloned().unwrap_or_else(|| format!("#{}", idx)),
            "requests": n,
            "errors": d.get("total_errors").cloned().unwrap_or(json!(0)),
            "state": d.get("state").cloned().unwrap_or(json!("UNKNOWN")),
            "last_latency_ms": d.get("last_latency_ms").cloned().unwrap_or(Value::Null),
        })
    }).collect()
}
fn harness_usage(app: &App, owner: &str) -> Value {
    let displays = [("claude","Claude Code"),("codex","Codex"),("hermes","Hermes"),
                    ("opencode","OpenCode"),("pi","Pi")];
    let mut out: BTreeMap<String, Value> = displays.iter().map(|(a, d)| (a.to_string(), json!({
        "agent": a, "display": d, "sessions": 0, "owned_sessions": 0,
        "discovered_sessions": 0, "requests": 0, "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_creation_tokens": 0, "total_tokens": Value::Null,
        "cost_usd": Value::Null, "has_usage": false, "last_activity": Value::Null,
    }))).collect();
    let owner_esc = owner.replace('\'', "''");
    let mut owned_refs: HashMap<String, HashSet<String>> = HashMap::new();
    for r in rows_json(&app.cfg, &format!(
        "SELECT agent,agent_ref,updated_at FROM chat_session WHERE (owner='{}' OR owner='')", owner_esc)) {
        let agent = s(&r["agent"]);
        if let Some(e) = out.get_mut(&agent) {
            e["owned_sessions"] = json!(inum(&e["owned_sessions"]) + 1);
            let aref = s(&r["agent_ref"]);
            if !aref.is_empty() { owned_refs.entry(agent).or_default().insert(aref); }
            let ts = inum(&r["updated_at"]);
            if ts != 0 && (e["last_activity"].is_null() || ts > inum(&e["last_activity"])) {
                e["last_activity"] = json!(ts);
            }
        }
    }
    for r in rows_json(&app.cfg, "SELECT agent,agent_ref,updated_at FROM chat_discovered") {
        let agent = s(&r["agent"]);
        if owned_refs.get(&agent).map(|set| set.contains(&s(&r["agent_ref"]))).unwrap_or(false) { continue; }
        if let Some(e) = out.get_mut(&agent) {
            e["discovered_sessions"] = json!(inum(&e["discovered_sessions"]) + 1);
            let ts = inum(&r["updated_at"]);
            if ts != 0 && (e["last_activity"].is_null() || ts > inum(&e["last_activity"])) {
                e["last_activity"] = json!(ts);
            }
        }
    }
    for r in rows_json(&app.cfg, &format!(
        "SELECT s.agent AS agent, COUNT(*) AS n FROM chat_message m \
         JOIN chat_session s ON s.id=m.session_id \
         WHERE m.role='user' AND (s.owner='{}' OR s.owner='') GROUP BY s.agent", owner_esc)) {
        if let Some(e) = out.get_mut(&s(&r["agent"])) { e["requests"] = json!(inum(&r["n"])); }
    }
    for r in rows_json(&app.cfg, &format!(
        "SELECT s.agent AS agent, e.meta AS meta FROM chat_event e \
         JOIN chat_session s ON s.id=e.session_id \
         WHERE e.kind='done' AND e.meta!='' AND (s.owner='{}' OR s.owner='') \
         ORDER BY e.ts DESC LIMIT 50000", owner_esc)) {
        let agent = s(&r["agent"]);
        let Some(e) = out.get_mut(&agent) else { continue };
        let Ok(payload) = serde_json::from_str::<Value>(&s(&r["meta"])) else { continue };
        let usage = &payload["usage"];
        if !usage.is_object() { continue; }
        let mut counted = false;
        for k in ["input_tokens","output_tokens","cache_read_tokens","cache_creation_tokens"] {
            let v = fnum(&usage[k]);
            if v > 0.0 { e[k] = json!(inum(&e[k]) + v as i64); counted = true; }
        }
        let cost = fnum(&payload["cost_usd"]);
        if cost > 0.0 {
            e["cost_usd"] = json!(fnum(&e["cost_usd"]) + cost); counted = true;
        }
        if counted { e["has_usage"] = json!(true); }
    }
    let harnesses: Vec<Value> = displays.iter().map(|(a, _)| {
        let mut e = out[*a].clone();
        e["sessions"] = json!(inum(&e["owned_sessions"]) + inum(&e["discovered_sessions"]));
        if e["has_usage"].as_bool().unwrap_or(false) {
            e["total_tokens"] = json!(inum(&e["input_tokens"]) + inum(&e["output_tokens"]));
        }
        e
    }).collect();
    json!({"harnesses": harnesses,
           "source": "stored chat sessions, messages and provider-reported usage"})
}
async fn analytics(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "analytics", 30);
    jresp(json!({
        "series": analytics_series(&app, 6, 300),
        "models": model_usage(&app, 20),
        "keys": key_utilisation(&app, 15),
        "samples": analytics_series(&app, 24, 300).len(),
        "interval_seconds": 30,
    }))
}
async fn analytics_series_route(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "analytics", 30);
    let q = qmap(&uri);
    let hours = qi64(&q, "hours", 6).clamp(1, 72);
    jresp(json!({"series": analytics_series(&app, hours, 300)}))
}
async fn analytics_models(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "analytics", 30);
    jresp(json!({"models": model_usage(&app, 20)}))
}
async fn analytics_keys(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "analytics", 30);
    jresp(json!({"keys": key_utilisation(&app, 15)}))
}
async fn analytics_harness(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "analytics", 30);
    let owner = owner_of(&app);
    jresp(harness_usage(&app, &owner))
}

// ---------- config ----------
async fn config_get(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "config", 60);
    let health = proxy_get(&app, "/health", 3000).ok();
    jresp(json!({
        "proxy": {"reachable": health.is_some()},
        "resolved": resolved(&app),
        "runtime_provider": read_runtime_provider(&app),
        "providers": PROVIDERS.iter().map(|p| p.name).collect::<Vec<_>>(),
    }))
}
const MANAGED_KEYS: &[&str] = &[
    "LISTEN_HOST","LISTEN_PORT","ATLAS_OPENROUTER_MODEL","ATLAS_NV_MODEL","ATLAS_KILO_MODEL",
    "ATLAS_GROQ_MODEL","ATLAS_DAHL_MODEL","ATLAS_INFERAFT_MODEL","ATLAS_OPENAI_MODEL","ATLAS_ANTHROPIC_MODEL",
    "ATLAS_GOOGLE_MODEL","ATLAS_XAI_MODEL","ATLAS_DEEPSEEK_MODEL","ATLAS_ZAI_MODEL",
    "ATLAS_MOONSHOT_MODEL","ATLAS_MINIMAX_MODEL","ATLAS_ALIBABA_MODEL","ATLAS_MISTRAL_MODEL",
    "ATLAS_COHERE_MODEL","FORCE_DEFAULT_MODEL","MAX_RETRIES","MAX_CONCURRENT_PER_KEY",
    "COOLDOWN_BASE_SECONDS","SUSPEND_SECONDS","MODEL_CONTEXT_WINDOW","MAX_INPUT_TOKENS",
    "LOG_LEVEL","LOG_JSON",
];
async fn config_env(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "config", 60);
    let file = env_file(&app);
    let raw = env_file_map(&app);
    let or_default = {
        let p = prov("openrouter").unwrap();
        // cfg.get_default_model() = resolved model for ACTIVE provider
        let active = active_provider(&app);
        default_model_for(&app, prov(&active).unwrap_or(p))
    };
    let mut defaults: HashMap<&str, String> = HashMap::new();
    defaults.insert("LISTEN_HOST", "127.0.0.1".into());
    defaults.insert("LISTEN_PORT", penv_int(&["LISTEN_PORT"], 8788).to_string());
    defaults.insert("MAX_RETRIES", "5".into());
    defaults.insert("MAX_CONCURRENT_PER_KEY", "24".into());
    defaults.insert("COOLDOWN_BASE_SECONDS", "45.0".into());
    defaults.insert("SUSPEND_SECONDS", "600.0".into());
    defaults.insert("MODEL_CONTEXT_WINDOW", "200000".into());
    defaults.insert("MAX_INPUT_TOKENS", "180000".into());
    defaults.insert("LOG_LEVEL", "INFO".into());
    defaults.insert("LOG_JSON", "0".into());
    defaults.insert("FORCE_DEFAULT_MODEL", "0".into());
    defaults.insert("ATLAS_OPENROUTER_MODEL", or_default);
    let int_keys = ["LISTEN_PORT","MAX_RETRIES","MAX_CONCURRENT_PER_KEY","MODEL_CONTEXT_WINDOW","MAX_INPUT_TOKENS"];
    let float_keys = ["COOLDOWN_BASE_SECONDS","SUSPEND_SECONDS"];
    let bool_keys = ["FORCE_DEFAULT_MODEL","LOG_JSON"];
    let items: Vec<Value> = MANAGED_KEYS.iter().map(|k| {
        let v = raw.get(*k);
        let def = defaults.get(k).cloned().unwrap_or_default();
        let overridden = v.map(|x| !x.is_empty()).unwrap_or(false);
        json!({
            "key": k,
            "value": v.map(|x| json!(x)).unwrap_or(Value::Null),
            "default": def,
            "effective": if overridden { v.unwrap().clone() } else { def.clone() },
            "overridden": overridden,
            "kind": if int_keys.contains(k) { "int" } else if float_keys.contains(k) { "float" }
                    else if bool_keys.contains(k) { "bool" } else { "str" },
        })
    }).collect();
    jresp(json!({"file": file.to_string_lossy(), "exists": file.exists(), "items": items}))
}

// ---------- models ----------
async fn models_providers(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "models", 60);
    let providers: Vec<Value> = PROVIDERS.iter().map(|p| {
        let has_key = if !p.requires { true }
            else { inum(&configured_counts(&app, p)["enabled"]) > 0 };
        json!({"key": p.name, "label": p.label, "description": p.menu_desc,
               "category": p.cat, "tier": p.tier, "behavior_profile": p.behavior,
               "requires_key": p.requires, "has_key": has_key})
    }).collect();
    cached(&h, json!({
        "providers": providers,
        "active": read_runtime_provider(&app),
        "resolved": resolved(&app),
        "claude_classifier_available": claude_classifier_available(&app),
    }), 10, vec![])
}
fn ctx_label(n: i64) -> String {
    if n <= 0 { "—".into() }
    else if n >= 1_000_000 { format!("{}M", n / 1_000_000) }
    else if n >= 1000 { format!("{}k", n / 1000) }
    else { n.to_string() }
}
fn serialise_model(m: &Value) -> Value {
    let pricing = &m["pricing"];
    let pricing_known = pricing.is_object()
        && !pricing["prompt"].is_null() && s(&pricing["prompt"]) != ""
        && !pricing["completion"].is_null() && s(&pricing["completion"]) != "";
    let raw = if m["raw"].is_object() { &m["raw"] } else { &Value::Null };
    let supported: Vec<String> = raw["supported_parameters"].as_array()
        .map(|a| a.iter().map(|x| s(x).to_lowercase()).collect()).unwrap_or_default();
    let prompt_price = fnum(&pricing["prompt"]);
    let completion_price = fnum(&pricing["completion"]);
    // Inferaft/Dahl are credits/prepaid lanes now: never free, even
    // if a pre-regrouping catalogue cache still says zero pricing.
    let paid = raw["paid"].as_bool().unwrap_or(false)
        || matches!(s(&m["provider"]).as_str(), "inferaft" | "dahl");
    let tasks: Vec<String> = m["tasks"].as_array()
        .map(|a| a.iter().map(|x| s(x)).filter(|t| t != "conversational").collect())
        .unwrap_or_default();
    json!({
        "id": s(&m["id"]), "name": s(&m["name"]), "provider": s(&m["provider"]),
        "context_length": inum(&m["context_length"]),
        "context": ctx_label(inum(&m["context_length"])),
        "tasks": if tasks.is_empty() { vec!["chat".to_string()] } else { tasks },
        "prompt_price": prompt_price, "completion_price": completion_price,
        "is_free": !paid && prompt_price == 0.0 && completion_price == 0.0,
        "pricing_known": pricing_known, "paid": paid,
        "supported_parameters": supported,
        "tool_calling": if supported.iter().any(|x| x == "tools") { json!(true) }
                        else if !supported.is_empty() { json!(false) } else { Value::Null },
        "score_hint": (fnum(&m["score_hint"]) * 1000.0).round() / 1000.0,
        "modalities": m["modalities"].as_array().cloned().unwrap_or_default(),
    })
}
fn rank_models(models: &mut Vec<Value>) {
    let score = |m: &Value| -> f64 {
        let mut sc = 0.0;
        if let Some(tasks) = m["tasks"].as_array() {
            for t in tasks {
                sc += match s(t).as_str() {
                    "conversational" => 100.0, "coding" => 25.0, "agentic" => 15.0, _ => 0.0,
                };
            }
        }
        let id = s(&m["id"]).to_lowercase();
        let last = id.rsplit('/').next().unwrap_or("");
        if last.contains("reasoning") || last.ends_with("-r1") || last.contains("-r1-")
            || last.contains("thinking") { sc -= 30.0; }
        sc += inum(&m["context_length"]) as f64 * 0.00002;
        let ser = serialise_model(m);
        if ser["is_free"].as_bool().unwrap_or(false) { sc += 5.0; }
        sc += fnum(&m["score_hint"]) * 10.0;
        sc
    };
    models.sort_by(|a, b| score(b).partial_cmp(&score(a)).unwrap_or(std::cmp::Ordering::Equal));
}
fn catalogue_cache(app: &App, slug: &str) -> Option<Vec<Value>> {
    let dir = app.cfg.root.join(".cache");
    let meta = read_json(&dir.join(format!("{}_models.meta.json", slug)))?;
    let fetched = fnum(&meta["fetched_at"]);
    if now() as f64 - fetched > 6.0 * 3600.0 { return None; }
    let data = read_json(&dir.join(format!("{}_models.json", slug)))?;
    data.as_array().cloned()
}
fn save_catalogue_cache(app: &App, slug: &str, models: &[Value]) {
    let dir = app.cfg.root.join(".cache");
    if std::fs::create_dir_all(&dir).is_ok() {
        let _ = std::fs::write(dir.join(format!("{}_models.json", slug)),
            serde_json::to_string_pretty(models).unwrap_or_default());
        let _ = std::fs::write(dir.join(format!("{}_models.meta.json", slug)),
            serde_json::to_string_pretty(&json!({"fetched_at": now(), "provider": slug, "full": true})).unwrap_or_default());
    }
}
fn curl_json(url: &str, headers: &[(&str, String)], timeout_s: u64) -> Result<Value, String> {
    let mut argv: Vec<String> = vec!["curl".into(), "-fsS".into(), "--max-time".into(),
        timeout_s.to_string(), "-H".into(), "Accept: application/json".into()];
    for (k, v) in headers { argv.push("-H".into()); argv.push(format!("{}: {}", k, v)); }
    argv.push(url.into());
    let refs: Vec<&str> = argv.iter().map(|s| s.as_str()).collect();
    let (rc, out, errb, _) = run_cmd(&refs, None, timeout_s + 5, 32_000_000);
    if rc != 0 {
        return Err(format!("curl exit {}: {}", rc,
            String::from_utf8_lossy(&errb).trim().chars().take(200).collect::<String>()));
    }
    serde_json::from_slice(&out).map_err(|e| e.to_string())
}

// Per-provider catalogue parsers (atlas/bin/models.py parity). The
// generic OpenAI /models shape used to flatten kilo/dahl/nvidia/paid
// rows to text/conversational with no free inference, which poisoned
// the brain catalogue (paid rows looking free, embed heads looking
// chat-usable). These ports keep pricing/modalities/tasks honest.
fn infer_or_tasks(item: &Value) -> Vec<String> {
    let blob = format!("{} {} {} {}", s(&item["description"]), s(&item["name"]),
        s(&item["id"]), s(&item["canonical_slug"])).to_lowercase();
    let mut tasks: Vec<&str> = Vec::new();
    if ["coding","code","programming","developer","codex"].iter().any(|k| blob.contains(k)) { tasks.push("coding"); }
    if ["agentic","agent","tool use","tool calling"].iter().any(|k| blob.contains(k)) { tasks.push("agentic"); }
    if ["reasoning","reason","deep","math","logic","thinking"].iter().any(|k| blob.contains(k)) { tasks.push("reasoning"); }
    if blob.contains("instruct") || blob.contains("chat") { tasks.push("conversational"); }
    if tasks.is_empty() { tasks.push("conversational"); }
    tasks.sort();
    tasks.iter().map(|x| x.to_string()).collect()
}
fn arch_modalities(item: &Value) -> (Vec<Value>, Vec<Value>) {
    let arch = &item["architecture"];
    let mut modalities: Vec<Value> = arch["input_modalities"].as_array().cloned().unwrap_or_default();
    let mut output: Vec<Value> = arch["output_modalities"].as_array().cloned().unwrap_or_default();
    let mod_str = s(&arch["modality"]);
    if modalities.is_empty() && mod_str.contains("->") {
        modalities = mod_str.split("->").next().unwrap_or("").split('+')
            .map(|x| json!(x.trim())).filter(|x| s(x) != "").collect();
    }
    if output.is_empty() && mod_str.contains("->") {
        output = mod_str.rsplit("->").next().unwrap_or("").split('+')
            .map(|x| json!(x.trim())).filter(|x| s(x) != "").collect();
    }
    (modalities, output)
}
fn kilo_is_free(item: &Value) -> bool {
    if item["isFree"].as_bool() == Some(true) { return true; }
    let mid = s(&item["id"]);
    mid.ends_with(":free") || mid == "kilo-auto/free" || mid == "openrouter/free"
}
fn parse_kilo(item: &Value) -> Value {
    let (mut modalities, output) = arch_modalities(item);
    if modalities.is_empty() { modalities = vec![json!("text")]; }
    let mut pricing = if item["pricing"].is_object() { item["pricing"].clone() } else { json!({}) };
    if kilo_is_free(item) {
        pricing["prompt"] = json!("0");
        pricing["completion"] = json!("0");
    }
    json!({"id": s(&item["id"]),
        "name": if s(&item["name"]).is_empty() { s(&item["id"]) } else { s(&item["name"]) },
        "provider": "kilo", "pricing": pricing,
        "context_length": inum(&item["context_length"]),
        "modalities": modalities, "output_modalities": output,
        "tasks": infer_or_tasks(item),
        "architecture": s(&item["architecture"]["modality"]),
        "benchmarks": {}, "score_hint": 0.0, "raw": item})
}
fn parse_dahl(item: &Value) -> Value {
    let mid = s(&item["id"]);
    let ctx = {
        let c = inum(&item["context_length"]);
        if c != 0 { c } else {
            match mid.as_str() {
                "deepseek-ai/DeepSeek-V4-Flash-0731" => 380_000,
                "zai-org/GLM-5.3-Flash" => 390_000,
                "MiniMaxAI/MiniMax-M2.7" => 180_000,
                _ => 0,
            }
        }
    };
    let mut tasks = infer_or_tasks(item);
    for extra in ["coding", "conversational", "reasoning"] {
        if !tasks.iter().any(|x| x == extra) { tasks.push(extra.into()); }
    }
    tasks.sort();
    let mut raw = item.clone();
    raw["paid"] = json!(true);
    raw["billing"] = json!("trial_credits_prepaid");
    json!({"id": mid,
        "name": mid.split('/').nth(1).unwrap_or(&mid).to_string(),
        "provider": "dahl",
        // Official prepaid rate $0.02/1M tokens, per-token pricing.
        // Trial signup grant does not make this a free lane.
        "pricing": {"prompt": "0.00000002", "completion": "0.00000002"},
        "context_length": ctx,
        "modalities": ["text"], "output_modalities": ["text"],
        "tasks": tasks, "architecture": "", "benchmarks": {},
        "score_hint": 0.0, "raw": raw})
}
fn parse_nvidia(item: &Value) -> Value {
    let mid = s(&item["id"]);
    let name = mid.rsplit('/').next().unwrap_or(&mid).to_string();
    let lower = mid.to_lowercase();
    let (modalities, output, mut tasks): (Vec<&str>, Vec<&str>, Vec<&str>) =
        if lower.contains("embed") {
            (vec!["embeddings"], vec!["embeddings"], vec![])
        } else if lower.contains("rerank") {
            (vec!["rerank"], vec!["rerank"], vec![])
        } else if ["asr","parakeet","canary","whisper"].iter().any(|k| lower.contains(k)) {
            (vec!["audio"], vec!["text"], vec![])
        } else if lower.contains("tts") || lower.contains("speech") {
            (vec!["text"], vec!["speech"], vec![])
        } else if ["detect","detector","guard","safety"].iter().any(|k| lower.contains(k)) {
            (vec!["text"], vec!["text"], vec![])
        } else if lower.contains("vision") || lower.rsplit('/').next().unwrap_or("").contains("vl")
            || lower.contains("omni") {
            (vec!["text", "image"], vec!["text"], vec![])
        } else {
            (vec!["text"], vec!["text"], vec![])
        };
    if output == ["text"] && modalities.contains(&"text") && tasks.is_empty() {
        if lower.contains("coder") || lower.contains("code") { tasks.push("coding"); }
        let last = lower.rsplit('/').next().unwrap_or("");
        let reasoning_name = last.contains("reasoning") || last.contains("thinking")
            || last.ends_with("-r1");
        if lower.contains("instruct") || lower.contains("chat") || lower.contains("-it")
            || !reasoning_name {
            tasks.push("conversational");
        }
    }
    json!({"id": mid, "name": name, "provider": "nvidia", "pricing": {},
        "context_length": 0, "modalities": modalities,
        "output_modalities": output, "tasks": tasks, "architecture": "",
        "benchmarks": {}, "score_hint": 0.0, "raw": item})
}
fn parse_paid(item: &Value, slug: &str) -> Option<Value> {
    let mut mid = {
        let a = s(&item["id"]);
        if a.trim().is_empty() { s(&item["name"]) } else { a }
    }.trim().to_string();
    if let Some(rest) = mid.strip_prefix("models/") { mid = rest.to_string(); }
    let lower = mid.to_lowercase();
    if mid.is_empty()
        || ["embedding","embed-","whisper","tts","audio","image","video",
            "moderation","rerank","transcribe","speech"]
            .iter().any(|x| lower.contains(x)) {
        return None;
    }
    let mut ctx = 0i64;
    for field in ["context_length","context_window","max_input_tokens",
                  "input_token_limit","max_context_length"] {
        ctx = inum(&item[field]);
        if ctx != 0 { break; }
    }
    let mut raw = item.clone();
    raw["paid"] = json!(true);
    let name = {
        let a = s(&item["display_name"]);
        let b = s(&item["name"]);
        if !a.is_empty() { a } else if !b.is_empty() { b } else { mid.clone() }
    };
    Some(json!({"id": mid, "name": name, "provider": slug,
        "pricing": if item["pricing"].is_object() { item["pricing"].clone() } else { json!({}) },
        "context_length": ctx,
        "modalities": if ["openai","anthropic","google","xai","moonshot","alibaba"].contains(&slug) {
            json!(["text", "image"]) } else { json!(["text"]) },
        "output_modalities": ["text"],
        "tasks": ["coding", "conversational", "reasoning"],
        "architecture": "", "benchmarks": {}, "score_hint": 0.0, "raw": raw}))
}
fn inferaft_catalogue() -> Vec<Value> {
    // Credits/plan lane since free daily text tokens ended
    // 2026-12-30: no zero pricing, raw.paid set, so free-only
    // filters and Auto-Free never pick it up.
    vec![json!({"id": "deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash",
        "provider": "inferaft",
        "pricing": {},
        "context_length": 1_000_000,
        "modalities": ["text"], "output_modalities": ["text"],
        "tasks": ["coding", "conversational", "reasoning"],
        "architecture": "", "benchmarks": {}, "score_hint": 0.0,
        "raw": {"id": "deepseek-v4.1-flash", "paid": true,
                "billing": "credits_or_plan_required",
                "supported_parameters": ["tools", "temperature", "max_tokens"]}})]
}
fn groq_catalogue() -> Vec<Value> {
    // Curated Groq free lane (static like Inferaft, so the picker
    // works before a key exists and never lists paid/preview rows
    // from the live /models feed). Free limits are small, roughly
    // 10 RPM / 100 RPD / 8K TPM / 200K TPD per model: not for huge
    // contexts, and preview models/limits may change.
    let limits = json!({"rpm": 10, "rpd": 100, "tpm": 8000, "tpd": 200000});
    [("openai/gpt-oss-120b", "GPT-OSS 120B"),
     ("openai/gpt-oss-20b", "GPT-OSS 20B"),
     ("qwen/qwen3.8-27b", "Qwen3.8 27B")].iter().map(|(id, name)| {
        json!({"id": id, "name": name, "provider": "groq",
            "pricing": {"prompt": "0", "completion": "0"},
            "context_length": 0,
            "modalities": ["text"], "output_modalities": ["text"],
            "tasks": ["coding", "conversational", "reasoning"],
            "architecture": "", "benchmarks": {}, "score_hint": 0.0,
            "raw": {"id": id, "free_tier": true, "preview": true,
                    "free_limits": limits,
                    "key_url": "https://console.groq.com/keys",
                    "supported_parameters": ["tools", "temperature", "max_tokens"]}})
    }).collect()
}
/// Brain-lane catalogue refresh: fetch + filter + rank + save cache
/// when the on-disk cache is stale/missing (or forced). Returns the
/// fresh rows, or None when the fetch failed (caller keeps stale).
/// Paid lanes with no fetchable rows fall back to the registry default
/// as a single PAID entry, exactly like models.paid_models.
pub(crate) fn refresh_catalogue(app: &App, slug: &str, force: bool) -> Option<Vec<Value>> {
    let p = prov(slug)?;
    // Static catalogues first: a pre-regrouping cache must not keep
    // serving Inferaft as zero-priced/free.
    if p.name == "inferaft" || p.name == "groq" {
        let models = if p.name == "groq" { groq_catalogue() } else { inferaft_catalogue() };
        save_catalogue_cache(app, p.name, &models);
        return Some(models);
    }
    if !force {
        if let Some(cached) = catalogue_cache(app, p.name) {
            return Some(cached);
        }
    }
    match fetch_catalogue(app, p) {
        Ok(mut fetched) => {
            if p.name != "dahl" {
                fetched.retain(chat_usable);
            }
            rank_models(&mut fetched);
            if p.name != "local" {
                save_catalogue_cache(app, p.name, &fetched);
            }
            Some(fetched)
        }
        Err(_) => {
            if p.cat == "paid" {
                let models = vec![json!({
                    "id": p.def_model, "name": p.def_model, "provider": p.name,
                    "pricing": {}, "context_length": 0,
                    "modalities": ["text"], "output_modalities": ["text"],
                    "tasks": ["coding", "conversational", "reasoning"],
                    "architecture": "", "benchmarks": {}, "score_hint": 0.0,
                    "raw": {"id": p.def_model, "paid": true,
                            "fallback_default": true}})];
                save_catalogue_cache(app, p.name, &models);
                Some(models)
            } else {
                None
            }
        }
    }
}
fn fetch_catalogue(app: &App, p: &Prov) -> Result<Vec<Value>, String> {
    // Live fetch with per-provider parsers (models.py parity): kilo
    // free inference, dahl context/task union, nvidia slug inference,
    // paid non-chat filtering + paid flag, inferaft/groq static lanes.
    let mut models: Vec<Value> = Vec::new();
    if p.name == "inferaft" {
        return Ok(inferaft_catalogue());
    }
    if p.name == "groq" {
        return Ok(groq_catalogue());
    }
    if p.name == "openrouter" {
        let mut by_id: BTreeMap<String, Value> = BTreeMap::new();
        for sort in ["agentic-high-to-low","coding-high-to-low","intelligence-high-to-low","top-weekly","most-popular"] {
            let mut rows: Vec<Value> = Vec::new();
            for page in 0..12 {
                let url = format!("https://openrouter.ai/api/v1/models?output_modalities=text&sort={}&limit=100&offset={}",
                    sort, page * 100);
                match curl_json(&url, &[], 20) {
                    Ok(v) => {
                        let batch = v["data"].as_array().cloned().unwrap_or_default();
                        let n = batch.len();
                        rows.extend(batch);
                        if n < 100 { break; }
                    }
                    Err(_) => break,
                }
            }
            let total = rows.len().max(1) as f64;
            for (i, item) in rows.into_iter().enumerate() {
                let mid = s(&item["id"]);
                if mid.is_empty() { continue; }
                let hint = (1.0 - i as f64 / total).max(0.0);
                let existing = by_id.get(&mid).map(|m| fnum(&m["score_hint"])).unwrap_or(-1.0);
                if hint > existing {
                    by_id.insert(mid, parse_or_model(&item, hint));
                }
            }
        }
        if by_id.is_empty() { return Err("OpenRouter catalogue fetch returned no models".into()); }
        models = by_id.into_values().collect();
    } else if p.name == "local" {
        let (base, _model, key) = local_resolved(app);
        let url = format!("{}/models", base.trim_end_matches('/'));
        let headers = if key.is_empty() { vec![] }
            else { vec![("Authorization", format!("Bearer {}", key))] };
        let v = curl_json(&url, &headers, 10)
            .map_err(|e| format!("Local endpoint unreachable at {} — is your local model server running? ({})", base, e))?;
        for item in v["data"].as_array().cloned().unwrap_or_default() {
            let mid = s(&item["id"]);
            if mid.is_empty() || mid == "default" { continue; }
            // Phantom router entries carry an empty path (models.py).
            if ["path", "model_path", "preset_path"].iter().any(|k| {
                item.get(*k).map(|v| s(v).trim().is_empty()).unwrap_or(false)
            }) { continue; }
            let mut ctx = 0i64;
            for k in ["context_length", "max_model_len", "context_window"] {
                ctx = inum(&item[k]);
                if ctx != 0 { break; }
            }
            models.push(json!({"id": mid,
                "name": mid.rsplit('/').next().unwrap_or(&mid).to_string(),
                "provider": "local", "pricing": {"prompt": "0", "completion": "0"},
                "context_length": ctx,
                "modalities": ["text"], "output_modalities": ["text"],
                "tasks": ["coding", "conversational", "reasoning"],
                "architecture": "", "benchmarks": {},
                "score_hint": 0.0, "raw": item}));
        }
        return Ok(models);
    } else {
        let base = penv(p.base_env).filter(|v| !v.is_empty()).unwrap_or_else(|| p.base_url.into());
        let url = format!("{}/models", base.trim_end_matches('/'));
        let key = first_key(app, p);
        let mut headers: Vec<(&str, String)> = vec![];
        if !key.is_empty() && p.requires {
            if p.name == "anthropic" {
                headers.push(("x-api-key", key.clone()));
                headers.push(("anthropic-version", "2023-06-01".into()));
            } else {
                headers.push(("Authorization", format!("Bearer {}", key)));
            }
        }
        let v = curl_json(&url, &headers, 20)?;
        let rows = v["data"].as_array().cloned()
            .or_else(|| v["models"].as_array().cloned()).unwrap_or_default();
        for item in rows {
            if s(&item["id"]).is_empty() && p.cat != "paid" { continue; }
            let parsed = match p.name {
                "kilo" => Some(parse_kilo(&item)),
                "dahl" => Some(parse_dahl(&item)),
                "nvidia" => Some(parse_nvidia(&item)),
                _ if p.cat == "paid" => parse_paid(&item, p.name),
                _ => Some(json!({"id": s(&item["id"]),
                    "name": if s(&item["name"]).is_empty() { s(&item["id"]) } else { s(&item["name"]) },
                    "provider": p.name,
                    "pricing": if item["pricing"].is_object() { item["pricing"].clone() } else { json!({}) },
                    "context_length": inum(&item["context_length"]),
                    "modalities": ["text"], "output_modalities": ["text"],
                    "tasks": ["conversational"], "architecture": "", "benchmarks": {},
                    "score_hint": 0.0, "raw": item})),
            };
            if let Some(m) = parsed { models.push(m); }
        }
        if models.is_empty() { return Err(format!("{} catalogue fetch returned no models", p.label)); }
    }
    Ok(models)
}
fn parse_or_model(item: &Value, hint: f64) -> Value {
    let arch = &item["architecture"];
    let mut modalities: Vec<Value> = arch["input_modalities"].as_array().cloned().unwrap_or_default();
    let mut output: Vec<Value> = arch["output_modalities"].as_array().cloned().unwrap_or_default();
    if modalities.is_empty() {
        if let Some(mod_str) = arch["modality"].as_str() {
            let lhs = mod_str.split("->").next().unwrap_or("");
            modalities = lhs.split('+').map(|x| json!(x.trim())).filter(|x| s(x) != "").collect();
        }
    }
    if output.is_empty() {
        if let Some(mod_str) = arch["modality"].as_str() {
            let rhs = mod_str.rsplit("->").next().unwrap_or("");
            output = rhs.split('+').map(|x| json!(x.trim())).filter(|x| s(x) != "").collect();
        }
    }
    let blob = format!("{} {} {} {}", s(&item["description"]), s(&item["name"]),
        s(&item["id"]), s(&item["canonical_slug"])).to_lowercase();
    let mut tasks: Vec<&str> = Vec::new();
    if ["coding","code","programming","developer","codex"].iter().any(|k| blob.contains(k)) { tasks.push("coding"); }
    if ["agentic","agent","tool use","tool calling"].iter().any(|k| blob.contains(k)) { tasks.push("agentic"); }
    if ["reasoning","reason","deep","math","logic","thinking"].iter().any(|k| blob.contains(k)) { tasks.push("reasoning"); }
    if blob.contains("instruct") || blob.contains("chat") { tasks.push("conversational"); }
    if tasks.is_empty() { tasks.push("conversational"); }
    tasks.sort();
    json!({
        "id": s(&item["id"]),
        "name": if s(&item["name"]).is_empty() { s(&item["id"]) } else { s(&item["name"]) },
        "provider": "openrouter",
        "pricing": if item["pricing"].is_object() { item["pricing"].clone() } else { json!({}) },
        "context_length": inum(&item["context_length"]),
        "modalities": modalities, "output_modalities": output,
        "tasks": tasks,
        "architecture": if s(&arch["modality"]).is_empty() { s(&arch["architecture"]) } else { s(&arch["modality"]) },
        "benchmarks": if item["benchmarks"].is_object() { item["benchmarks"].clone() } else { json!({}) },
        "score_hint": hint, "raw": item,
    })
}
fn chat_usable(m: &Value) -> bool {
    let modalities: Vec<String> = m["modalities"].as_array()
        .map(|a| a.iter().map(|x| s(x)).collect()).unwrap_or_default();
    if !modalities.iter().any(|x| x == "text") { return false; }
    if modalities.iter().any(|x| ["embeddings","rerank","moderation","transcription"].contains(&x.as_str())) { return false; }
    let output: Vec<String> = m["output_modalities"].as_array()
        .map(|a| a.iter().map(|x| s(x)).collect()).unwrap_or_default();
    if !output.is_empty() && !output.iter().any(|x| x == "text") { return false; }
    if output.len() > 1 && output[0] != "text" { return false; }
    let blob = format!("{} {} {}", s(&m["id"]), s(&m["name"]),
        s(&m["raw"]["description"])).to_lowercase();
    let mid = s(&m["id"]).to_lowercase();
    if ["never generates text","only returns","constrained decoding","toolcall is a constrained",
        "requires a non-empty 'tools'"].iter().any(|k| blob.contains(k)) { return false; }
    if mid.contains("toolcall") || mid.contains("/tool") { return false; }
    if ["classifier","classification model","detector","guard model","safety model",
        "content moderation","pii","named entity","entity extraction","gliner",
        "synthetic video","ising","calibration model","translate-","-translate",
        "translation model","speech-to-text","text-to-speech","audio generation",
        "image generation","video generation","music generation","decider",
        "topic control"].iter().any(|k| blob.contains(k)) { return false; }
    if ["guard","safety","gliner","detector","decider","translate","ising","nvclip","clip",
        "cosmos","pii"].iter().any(|k| mid.contains(k)) { return false; }
    if ["decision-only","decision only","reasoning-only","reasoning only","only reasons",
        "does not answer","no chat"].iter().any(|k| blob.contains(k)) { return false; }
    let tasks: Vec<String> = m["tasks"].as_array()
        .map(|a| a.iter().map(|x| s(x)).collect()).unwrap_or_default();
    if tasks.iter().any(|t| t == "conversational") { return true; }
    let params: Vec<String> = m["raw"]["supported_parameters"].as_array()
        .map(|a| a.iter().map(|x| s(x).to_lowercase()).collect()).unwrap_or_default();
    if params.iter().any(|x| ["temperature","max_tokens","max_completion_tokens"].contains(&x.as_str())) { return true; }
    let last = mid.rsplit('/').next().unwrap_or("");
    ["instruct","chat","-it","inst"].iter().any(|k| last.contains(k))
}
async fn models_catalogue(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "catalogue", 30);
    let q = qmap(&uri);
    let provider = q.get("provider").cloned().unwrap_or("openrouter".into());
    let refresh = qbool(&q, "refresh", false);
    let free_only = qbool(&q, "free_only", true);
    let slug = provider.to_lowercase();
    let Some(p) = prov(&slug) else {
        return jresp(json!({"ok": false, "error": format!("Unknown provider: {}", provider),
                            "models": [], "provider": slug}));
    };
    let mut source = "cache";
    let mut models: Vec<Value>;
    if !refresh {
        if let Some(cached_models) = catalogue_cache(&app, p.name) {
            models = cached_models;
        } else {
            match fetch_catalogue(&app, p) {
                Ok(mut fetched) => {
                    fetched.retain(chat_usable);
                    rank_models(&mut fetched);
                    if p.name != "local" { save_catalogue_cache(&app, p.name, &fetched); }
                    models = fetched; source = "live";
                }
                Err(e) => {
                    // Stale cache beats an error page when we have one.
                    let dir = app.cfg.root.join(".cache");
                    if let Some(stale) = read_json(&dir.join(format!("{}_models.json", p.name)))
                        .and_then(|v| v.as_array().cloned()) {
                        models = stale;
                    } else {
                        return jresp(json!({"ok": false, "error": format!("Fetch failed: {}", e),
                                            "models": [], "provider": slug}));
                    }
                }
            }
        }
    } else {
        match fetch_catalogue(&app, p) {
            Ok(mut fetched) => {
                fetched.retain(chat_usable);
                rank_models(&mut fetched);
                if p.name != "local" { save_catalogue_cache(&app, p.name, &fetched); }
                models = fetched; source = "live";
            }
            Err(e) => {
                let msg = if p.name == "local" { e } else { format!("Fetch failed: {}", e) };
                return jresp(json!({"ok": false, "error": msg, "models": [], "provider": slug}));
            }
        }
    }
    if p.name == "local" { models.retain(|m| s(&m["id"]) != "default"); }
    if free_only && p.cat != "paid" {
        models.retain(|m| serialise_model(m)["is_free"].as_bool().unwrap_or(false));
    }
    rank_models(&mut models);
    let items: Vec<Value> = models.iter().map(serialise_model).collect();
    let payload = json!({
        "ok": true, "provider": slug, "tier": p.tier, "category": p.cat,
        "count": items.len(), "models": items, "free_only": free_only,
        "source": source,
    });
    if refresh { jresp(payload) } else { cached(&h, payload, 60, vec![]) }
}
async fn models_local(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "models", 60);
    cached(&h, json!({"local": local_config(&app)}), 10,
        vec![("cache-control".into(),
              "private, max-age=10, stale-while-revalidate=120".into())])
}

// ---------- local models: hardware / catalogue / installed ----------
fn proc_meminfo() -> (i64, i64) {
    let text = std::fs::read_to_string("/proc/meminfo").unwrap_or_default();
    let get = |k: &str| -> i64 {
        text.lines().find(|l| l.starts_with(k))
            .and_then(|l| l.split_whitespace().nth(1))
            .and_then(|v| v.parse::<i64>().ok()).unwrap_or(0) * 1024
    };
    (get("MemTotal:"), get("MemAvailable:"))
}
fn hardware_profile(app: &App, refresh: bool) -> Value {
    let cache_path = data_dir(app).join("local_data/hardware_cache.json");
    if !refresh {
        if let Ok(meta) = std::fs::metadata(&cache_path) {
            let age = meta.modified().ok()
                .and_then(|t| t.elapsed().ok()).map(|d| d.as_secs()).unwrap_or(u64::MAX);
            if age <= 3600 {
                if let Some(v) = read_json(&cache_path) {
                    if v.get("host").is_some() && v.get("gpus").is_some() { return v; }
                }
            }
        }
    }
    let cpuinfo = std::fs::read_to_string("/proc/cpuinfo").unwrap_or_default();
    let model = cpuinfo.lines().find(|l| l.starts_with("model name"))
        .and_then(|l| l.split_once(':')).map(|(_, v)| v.trim().to_string()).unwrap_or_default();
    let flags = cpuinfo.lines().find(|l| l.starts_with("flags"))
        .and_then(|l| l.split_once(':')).map(|(_, v)| v.trim().to_string()).unwrap_or_default();
    let features: Vec<&str> = ["avx512f","avx2","avx","fma","f16c","sse4_2","neon"]
        .iter().filter(|f| flags.split_whitespace().any(|x| x == **f)).cloned().collect();
    let threads = cpuinfo.matches("processor\t:").count().max(1);
    let cores = {
        let phys: HashSet<String> = cpuinfo.lines()
            .filter(|l| l.starts_with("core id")).map(|l| l.to_string()).collect();
        if phys.is_empty() { threads } else { phys.len() }
    };
    let (ram_total, ram_avail) = proc_meminfo();
    let mut gpus: Vec<Value> = Vec::new();
    let mut cuda_version: Value = Value::Null;
    if let Some(smi) = which("nvidia-smi") {
        let (rc, out) = run_text(&[smi.to_string_lossy().as_ref(),
            "--query-gpu=name,memory.total,memory.free,compute_cap,driver_version",
            "--format=csv,noheader,nounits"], None, 10);
        if rc == 0 {
            for line in out.lines() {
                let f: Vec<&str> = line.split(',').map(|x| x.trim()).collect();
                if f.len() >= 3 {
                    let total_mb: i64 = f[1].parse().unwrap_or(0);
                    let free_mb: i64 = f[2].parse().unwrap_or(0);
                    gpus.push(json!({
                        "vendor": "nvidia", "name": f[0],
                        "memory": {"kind": "dedicated",
                            "total_bytes": total_mb * 1024 * 1024,
                            "free_bytes": free_mb * 1024 * 1024},
                        "compute_capability": f.get(3).copied().unwrap_or(""),
                        "driver_version": f.get(4).copied().unwrap_or(""),
                        "usable_for_compute": true, "notes": [],
                    }));
                }
            }
        }
        let (rc2, out2) = run_text(&[smi.to_string_lossy().as_ref()], None, 10);
        if rc2 == 0 {
            if let Some(i) = out2.find("CUDA Version:") {
                let v: String = out2[i + 13..].trim_start().chars()
                    .take_while(|c| c.is_ascii_digit() || *c == '.').collect();
                if !v.is_empty() { cuda_version = json!(v); }
            }
        }
    }
    if gpus.is_empty() {
        // PCI display devices as a last resort (vendor only, no VRAM guess).
        if let Ok(entries) = std::fs::read_dir("/sys/bus/pci/devices") {
            for e in entries.flatten() {
                let class = std::fs::read_to_string(e.path().join("class")).unwrap_or_default();
                if class.trim().starts_with("0x03") {
                    let vendor_id = std::fs::read_to_string(e.path().join("vendor")).unwrap_or_default();
                    let vendor = match vendor_id.trim() {
                        "0x10de" => "nvidia", "0x1002" => "amd", "0x8086" => "intel", _ => "unknown",
                    };
                    gpus.push(json!({"vendor": vendor, "name": "unknown",
                        "memory": {"kind": "dedicated", "total_bytes": Value::Null, "free_bytes": Value::Null},
                        "usable_for_compute": vendor != "unknown", "notes": []}));
                }
            }
        }
    }
    let disk_free = {
        let (_, out) = run_text(&["df", "-B1", "--output=avail",
            data_dir(app).to_string_lossy().as_ref()], None, 5);
        out.lines().nth(1).and_then(|l| l.trim().parse::<i64>().ok())
    };
    let hostname = std::fs::read_to_string("/etc/hostname").unwrap_or_default().trim().to_string();
    let container = Path::new("/.dockerenv").exists()
        || std::fs::read_to_string("/proc/1/cgroup").unwrap_or_default().contains("docker");
    let existing: Vec<Value> = ["ollama","llama-server","lmstudio","vllm"].iter()
        .filter_map(|n| which(n).map(|p| json!({"name": n, "path": p.to_string_lossy(), "running": false})))
        .collect();
    let arch = match std::env::consts::ARCH { "x86_64" => "x86_64", "aarch64" => "arm64", a => a };
    let profile = json!({
        "cuda_version": cuda_version,
        "rocm_present": Path::new("/opt/rocm").is_dir() || which("rocminfo").is_some(),
        "detected_at": iso_now(),
        "host": {"os": if cfg!(target_os = "macos") { "macos" } else { "linux" },
                 "arch": arch, "hostname": if hostname.is_empty() { Value::Null } else { json!(hostname) },
                 "container": container},
        "cpu": {"model": {"value": model}, "cores": cores, "threads": threads,
                "features": features},
        "ram": {"total_bytes": ram_total, "available_bytes": ram_avail},
        "gpus": gpus,
        "disk": {"data_dir_free_bytes": disk_free.map(|x| json!(x)).unwrap_or(Value::Null)},
        "existing_runtimes": existing,
        "runtime_binaries": {},
    });
    if let Some(parent) = cache_path.parent() { let _ = std::fs::create_dir_all(parent); }
    let _ = std::fs::write(&cache_path, profile.to_string());
    profile
}
fn iso_now() -> String {
    let (_, out) = run_text(&["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], None, 2);
    if out.is_empty() { format!("{}", now()) } else { out }
}
fn gib(n: f64) -> String {
    if n > 0.0 { format!("{:.1} GiB", n / 1073741824.0) } else { "unknown".into() }
}
fn hardware_summary(profile: &Value) -> Vec<String> {
    let mut lines = Vec::new();
    let host = &profile["host"];
    if !s(&host["hostname"]).is_empty() || !s(&host["os"]).is_empty() {
        lines.push(format!("Host: {}({}/{}{})",
            if s(&host["hostname"]).is_empty() { String::new() } else { format!("{} ", s(&host["hostname"])) },
            if s(&host["os"]).is_empty() { "unknown".into() } else { s(&host["os"]) },
            if s(&host["arch"]).is_empty() { "unknown".into() } else { s(&host["arch"]) },
            if host["container"].as_bool().unwrap_or(false) { ", container" } else { "" }));
    }
    let gpus = profile["gpus"].as_array().cloned().unwrap_or_default();
    let cpu = &profile["cpu"];
    if gpus.is_empty() {
        let feats: Vec<String> = cpu["features"].as_array()
            .map(|a| a.iter().map(|x| s(x).to_uppercase()).collect()).unwrap_or_default();
        lines.push(format!("GPU: none detected (CPU-only{})",
            if feats.is_empty() { String::new() } else { format!(", {}", feats.join(", ")) }));
    }
    for gpu in &gpus {
        let mem = &gpu["memory"];
        let kind = s(&mem["kind"]);
        let pool = match kind.as_str() { "unified" => "unified memory", "shared" => "shared memory", _ => "VRAM" };
        let free = if fnum(&mem["free_bytes"]) > 0.0 {
            format!(", {} free", gib(fnum(&mem["free_bytes"]))) } else { String::new() };
        let vendor = s(&gpu["vendor"]).to_lowercase();
        let name = if s(&gpu["name"]).is_empty() { "unknown".into() } else { s(&gpu["name"]) };
        let vendor_text = if !vendor.is_empty() && vendor != "unknown"
            && !name.to_lowercase().contains(&vendor) { format!("{} ", vendor) } else { String::new() };
        lines.push(format!("GPU: {}{} ({} {}{})", vendor_text, name,
            gib(fnum(&mem["total_bytes"])), pool, free));
    }
    let mut backends: Vec<String> = Vec::new();
    let vendors: HashSet<String> = gpus.iter().map(|g| s(&g["vendor"]).to_lowercase()).collect();
    if vendors.contains("nvidia") {
        let cuda = s(&profile["cuda_version"]);
        backends.push(if cuda.is_empty() { "cuda".into() } else { format!("cuda {}", cuda) });
    }
    if vendors.contains("amd") && profile["rocm_present"].as_bool().unwrap_or(false) {
        backends.push("rocm".into());
    }
    if vendors.iter().any(|v| ["nvidia","amd","intel"].contains(&v.as_str())) {
        backends.push("vulkan".into());
    }
    backends.push("cpu".into());
    lines.push(format!("Acceleration: {}", backends.join(", ")));
    let ram = &profile["ram"];
    if fnum(&ram["total_bytes"]) > 0.0 {
        lines.push(format!("RAM: {}{}", gib(fnum(&ram["total_bytes"])),
            if fnum(&ram["available_bytes"]) > 0.0 {
                format!(" ({} available)", gib(fnum(&ram["available_bytes"]))) } else { String::new() }));
    }
    let model = if cpu["model"].is_object() { s(&cpu["model"]["value"]) } else { s(&cpu["model"]) };
    if !model.is_empty() || inum(&cpu["cores"]) > 0 {
        lines.push(format!("CPU: {} ({} cores / {} threads)", model,
            inum(&cpu["cores"]), inum(&cpu["threads"])));
    }
    if fnum(&profile["disk"]["data_dir_free_bytes"]) > 0.0 {
        lines.push(format!("Disk free: {}", gib(fnum(&profile["disk"]["data_dir_free_bytes"]))));
    }
    lines
}
async fn local_hardware(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "local_hardware", 30);
    let q = qmap(&uri);
    let refresh = qbool(&q, "refresh", false);
    let profile = hardware_profile(&app, refresh);
    let payload = json!({"ok": true, "available": true, "hardware": profile,
        "summary": hardware_summary(&profile), "env_overrides": env_overrides()});
    if refresh { jresp(payload) } else { cached(&h, payload, 60, vec![]) }
}
fn normalise_local_entry(e: &Value) -> Value {
    if !e.is_object() { return json!({"id": s(e), "name": s(e), "quants": []}); }
    let mut out = e.clone();
    let id = [s(&e["catalogue_id"]), s(&e["id"]), s(&e["name"])]
        .into_iter().find(|x| !x.is_empty()).unwrap_or_default();
    out["id"] = json!(id.clone());
    out["catalogue_id"] = json!(id);
    out["name"] = json!([s(&e["display_name"]), s(&e["name"]), id]
        .into_iter().find(|x| !x.is_empty()).unwrap_or_default());
    let params = &e["params"];
    out["params_total"] = if !e["params_total"].is_null() { e["params_total"].clone() }
        else if !params["total"].is_null() { params["total"].clone() }
        else { e["total_params"].clone() };
    out["params_active"] = if !e["params_active"].is_null() { e["params_active"].clone() }
        else if !params["active"].is_null() { params["active"].clone() }
        else { e["active_params"].clone() };
    let ctx = &e["context"];
    out["context_native"] = if !e["context_native"].is_null() { e["context_native"].clone() }
        else { ctx["native"].clone() };
    out["context_recommended"] = if !e["context_recommended"].is_null() { e["context_recommended"].clone() }
        else { ctx["recommended"].clone() };
    let licence = if e["licence"].is_object() { e["licence"].clone() }
        else if e["license"].is_object() { e["license"].clone() }
        else if e["licence"].is_string() { json!({"name": e["licence"]}) }
        else if e["license"].is_string() { json!({"name": e["license"]}) }
        else { json!({}) };
    out["gated"] = json!(e["gated"].as_bool().unwrap_or(false)
        || licence["gated"].as_bool().unwrap_or(false));
    out["licence"] = licence;
    let quants: Vec<Value> = e["quants"].as_array().cloned().unwrap_or_default().iter().map(|q| {
        let mut q = if q.is_string() { json!({"name": q}) } else { q.clone() };
        if s(&q["name"]).is_empty() { q["name"] = json!(s(&q["quant"])); }
        if inum(&q["size_bytes"]) == 0 {
            let total: i64 = q["files"].as_array().map(|fs| fs.iter()
                .map(|f| inum(&f["size_bytes"])).sum()).unwrap_or(0);
            q["size_bytes"] = if total != 0 { json!(total) } else { q["download_size_bytes"].clone() };
        }
        q
    }).collect();
    out["quants"] = json!(quants);
    out
}
async fn local_catalogue(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "local_catalogue", 30);
    let q = qmap(&uri);
    let show_all = qbool(&q, "show_all", false);
    let context = qi64(&q, "context", 32768);
    let kv_quant = q.get("kv_quant").cloned().unwrap_or("q8_0".into());
    if !(1024..=1048576).contains(&context) {
        return err(400, "context must be between 1024 and 1048576");
    }
    if !["f16","q8_0","q4_0"].contains(&kv_quant.as_str()) {
        return err(400, "kv_quant must be one of ['f16', 'q4_0', 'q8_0']");
    }
    // Verified remote-update cache wins only when ATLAS_DATA_DIR set (Python
    // _verified_cache); shipped catalogue otherwise. Schema validation of
    // the cache is TODO(parity) — basic shape check here.
    let mut raw: Option<Value> = None;
    if std::env::var("ATLAS_DATA_DIR").map(|v| !v.is_empty()).unwrap_or(false) {
        if let Some(v) = read_json(&data_dir(&app).join("local_data/catalogue_cache.json")) {
            if v["entries"].is_array() || v["models"].is_array() { raw = Some(v); }
        }
    }
    let raw = match raw.or_else(|| read_json(&app.cfg.root.join("atlas/bin/localmodels/catalogue.json"))) {
        Some(v) => v,
        None => return cached(&h, json!({"ok": false, "available": false, "models": [],
            "count": 0, "error": "Local model catalogue is not available yet.",
            "context": context, "kv_quant": kv_quant, "show_all": show_all,
            "env_overrides": env_overrides()}), 60, vec![]),
    };
    let items = raw["models"].as_array().cloned()
        .or_else(|| raw["entries"].as_array().cloned()).unwrap_or_default();
    let mut entries: Vec<Value> = items.iter().map(normalise_local_entry).collect();
    // Simplified estimator: rating from quant size vs usable memory
    // (VRAM if present else RAM), KV cache allowance by context/quant.
    // TODO(parity): localmodels.estimator exact verdicts/ranking.
    let profile = hardware_profile(&app, false);
    let vram = profile["gpus"].as_array().map(|gs| gs.iter()
        .map(|g| fnum(&g["memory"]["total_bytes"])).fold(0.0, f64::max)).unwrap_or(0.0);
    let ram = fnum(&profile["ram"]["total_bytes"]);
    let usable = if vram > 0.0 { vram } else { ram * 0.8 };
    let kv_bytes_per_tok = match kv_quant.as_str() { "f16" => 2.0, "q4_0" => 0.5, _ => 1.0 };
    for e in &mut entries {
        let layers = fnum(&e["architecture"]["layers"]).max(1.0);
        let kv_heads = fnum(&e["architecture"]["kv_heads"]).max(1.0);
        let head_dim = fnum(&e["architecture"]["head_dim"]).max(1.0);
        let kv = context as f64 * layers * kv_heads * head_dim * 2.0 * kv_bytes_per_tok;
        let mut best_rating = "";
        let tool_native = s(&e["tool_calling"]["level"]) == "native";
        if let Some(quants) = e["quants"].as_array_mut() {
            for quant in quants.iter_mut() {
                let size = fnum(&quant["size_bytes"]);
                let need = size + kv;
                let rating = if usable <= 0.0 || size <= 0.0 { "unknown" }
                    else if need <= usable * 0.85 { "runs_well" }
                    else if need <= usable { "limitations" }
                    else if size <= usable { "limitations" }
                    else { "too_large" };
                quant["rating"] = json!(rating);
                quant["estimated_memory_bytes"] = json!(need as i64);
                quant["agent_ready"] = json!(rating == "runs_well" && tool_native);
                if best_rating.is_empty()
                    || (rating == "runs_well" && best_rating != "runs_well") {
                    best_rating = rating;
                }
            }
        }
        e["rating"] = json!(best_rating);
        e["agent_ready"] = json!(best_rating == "runs_well"
            && s(&e["tool_calling"]["level"]) == "native");
        e["recommended_context"] = json!(context.min(
            if inum(&e["context_native"]) > 0 { inum(&e["context_native"]) } else { context }));
    }
    let total = entries.len();
    if !show_all {
        entries.retain(|e| {
            if e["agent_ready"].as_bool().unwrap_or(false) { return true; }
            let ratings: Vec<String> = e["quants"].as_array()
                .map(|qs| qs.iter().map(|x| s(&x["rating"])).collect()).unwrap_or_default();
            if ratings.iter().all(|r| r.is_empty() || r == "unknown") { return true; }
            ratings.iter().any(|r| ["runs_well","limitations","runs_with_limitations"].contains(&r.as_str()))
        });
    }
    let mut payload = json!({"ok": true, "available": true, "models": entries,
        "count": entries.len(), "total": total, "context": context,
        "kv_quant": kv_quant, "show_all": show_all,
        "estimator_error": "", "hardware_ok": true,
        "env_overrides": env_overrides()});
    for k in ["schema_version","catalogue_version","generated_at","version"] {
        if !raw[k].is_null() { payload[k] = raw[k].clone(); }
    }
    cached(&h, payload, 60, vec![])
}
async fn local_installed(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "models", 60);
    let registry = read_json(&data_dir(&app).join("local_data/installed.json")).unwrap_or(json!({}));
    let items = registry["models"].as_array().cloned()
        .or_else(|| registry["installed"].as_array().cloned()).unwrap_or_default();
    let mut models: Vec<Value> = Vec::new();
    for m in items {
        if !m.is_object() { continue; }
        let preset = [s(&m["preset_name"]), s(&m["preset"]), s(&m["name"]), s(&m["id"])]
            .into_iter().find(|x| !x.is_empty()).unwrap_or_default();
        if preset.is_empty() || preset == "default" { continue; }
        let mut m = m;
        m["preset_name"] = json!(preset);
        models.push(m);
    }
    let mut runtime = if registry["runtime"].is_object() { registry["runtime"].clone() } else { json!({}) };
    // Live runtime probe: managed slot base_url /models health.
    let (_active, _c, managed) = local_slots(&app);
    let mbase = s(&managed["base_url"]);
    let (running, healthy) = if !mbase.is_empty() {
        let stripped = mbase.trim_end_matches("/v1").trim_end_matches('/');
        match parse_host_port(stripped) {
            Some((host, port)) => {
                let ok = http_get_json(&host, port, "/health", 1500).is_ok()
                    || http_get_json(&host, port, "/v1/models", 1500).is_ok();
                (ok, ok)
            }
            None => (false, false),
        }
    } else { (false, false) };
    if runtime.as_object().map(|o| o.is_empty()).unwrap_or(true) {
        runtime = json!({
            "active_preset": Value::Null,
            "base_url": if mbase.is_empty() { Value::Null } else { json!(mbase) },
            "healthy": healthy,
            "message": if running { "running" } else if mbase.is_empty() { "runtime not installed" } else { "runtime not running" },
            "port": parse_host_port(&mbase).map(|(_, p)| json!(p)).unwrap_or(Value::Null),
            "running": running,
        });
    } else {
        runtime["running"] = json!(running);
        runtime["healthy"] = json!(healthy);
    }
    let disk_total: i64 = models.iter().map(|m| inum(&m["size_bytes"])).sum();
    cached(&h, json!({
        "ok": true, "available": true, "error": "",
        "models": models, "count": models.len(),
        "disk_total_bytes": disk_total, "runtime": runtime,
        "config": local_config(&app), "env_overrides": env_overrides(),
    }), 10, vec![("cache-control".into(),
              "private, max-age=10, stale-while-revalidate=60".into())])
}
fn parse_host_port(url: &str) -> Option<(String, u16)> {
    let rest = url.split("://").nth(1).unwrap_or(url);
    let hostport = rest.split('/').next().unwrap_or("");
    if let Some((h, p)) = hostport.rsplit_once(':') {
        return p.parse().ok().map(|port| (h.trim_matches(['[', ']']).to_string(), port));
    }
    if hostport.is_empty() { None } else { Some((hostport.into(), 80)) }
}

// ---------- overview / system ----------
fn runtime_status(app: &App) -> Value {
    // Native runtime_pkg parity (lane C): mode selection + status
    // without spawning the Python runtime_service helper.
    let spec = crate::native::proxy_spec(
        &app.cfg, &app.cfg.root, &data_dir(app), &env_file(app));
    let (running, message, mode, session) = crate::native::runtime_status(&spec);
    json!({"running": running, "message": message, "mode": mode,
           "session": session})
}
fn unit_status(unit: &str) -> Value {
    let scope: Vec<&str> = {
        let (rc, _) = run_text(&["systemctl", "--user", "cat", unit], None, 15);
        if rc == 0 { vec!["--user"] } else { vec![] }
    };
    let mut argv: Vec<&str> = vec!["systemctl"];
    argv.extend(&scope);
    argv.extend(["show", unit,
        "--property=ActiveState,SubState,MainPID,ExecMainStartTimestamp", "--no-pager"]);
    let (rc, out) = run_text(&argv, None, 20);
    let fields: HashMap<String, String> = out.lines()
        .filter_map(|l| l.split_once('=').map(|(k, v)| (k.into(), v.into()))).collect();
    json!({
        "unit": unit,
        "active": if rc == 0 { fields.get("ActiveState").cloned().unwrap_or("unknown".into()) } else { "unknown".into() },
        "sub": fields.get("SubState").cloned().unwrap_or_default(),
        "pid": fields.get("MainPID").and_then(|v| v.parse::<i64>().ok()).unwrap_or(0),
        "since": fields.get("ExecMainStartTimestamp").cloned().unwrap_or_default(),
        "loaded": rc == 0,
    })
}
fn proxy_unit_status(app: &App) -> Value {
    let rt = runtime_status(app);
    let unit = unit_status("atlas-proxy.service");
    if s(&unit["active"]) == "active" {
        let mut u = unit;
        u["supervisor"] = json!("systemd");
        u["mode"] = rt["mode"].clone();
        return u;
    }
    let mode = s(&rt["mode"]).replace(" (tmux)", "").trim().to_string();
    json!({
        "unit": mode,
        "active": if rt["running"].as_bool().unwrap_or(false) { "active" } else { "inactive" },
        "sub": s(&rt["session"]), "pid": 0, "since": s(&rt["message"]),
        "loaded": true, "supervisor": mode, "mode": s(&rt["mode"]),
    })
}
fn dashboard_unit_status() -> Value {
    let unit = unit_status("atlas-dashboard.service");
    if s(&unit["active"]) == "active" {
        let mut u = unit;
        u["supervisor"] = json!("systemd");
        return u;
    }
    json!({
        "unit": "atlas-dashboard.service", "active": "active",
        "sub": "running (not under systemd)", "pid": std::process::id(),
        "since": "", "loaded": unit["loaded"], "supervisor": "direct",
    })
}
fn process_info(pid: i64) -> Value {
    if pid == 0 { return json!({}); }
    let Ok(stat) = std::fs::read_to_string(format!("/proc/{}/status", pid)) else { return json!({}) };
    let get = |k: &str| stat.lines().find(|l| l.starts_with(k))
        .and_then(|l| l.split_once(':')).map(|(_, v)| v.trim().to_string()).unwrap_or_default();
    let cmdline = std::fs::read(format!("/proc/{}/cmdline", pid))
        .map(|b| String::from_utf8_lossy(&b).replace('\0', " ").trim().to_string())
        .unwrap_or_default();
    json!({"pid": pid, "state": get("State"), "vms": get("VmRSS"),
           "threads": get("Threads"), "cmdline": cmdline})
}
fn version_info(app: &App) -> Value {
    static C: OnceLock<Mutex<(f64, Option<Value>)>> = OnceLock::new();
    let c = C.get_or_init(|| Mutex::new((0.0, None)));
    {
        let g = c.lock().unwrap();
        if g.0 > 0.0 && mono() - g.0 < 10.0 {
            if let Some(v) = &g.1 { return v.clone(); }
        }
    }
    let root = app.cfg.root.to_string_lossy().into_owned();
    let (rc, commit) = run_text(&["git", "-C", &root, "log", "-1", "--format=%h %s"], None, 20);
    let (_, branch) = run_text(&["git", "-C", &root, "rev-parse", "--abbrev-ref", "HEAD"], None, 20);
    let (_, dirty) = run_text(&["git", "-C", &root, "status", "--porcelain"], None, 20);
    let v = json!({
        "dashboard": "0.6.0",
        "commit": if rc == 0 { commit } else { "unknown".into() },
        "branch": branch,
        "dirty": !dirty.is_empty(),
    });
    *c.lock().unwrap() = (mono(), Some(v.clone()));
    v
}
fn health_checks(app: &App) -> Value {
    let h = proxy_get(app, "/health", 3000).ok();
    let mut checks = vec![json!({
        "name": "proxy reachable", "ok": h.is_some(),
        "detail": h.as_ref().map(|v| if s(&v["status"]).is_empty() { "unreachable".into() } else { s(&v["status"]) })
            .unwrap_or("unreachable".into()),
    })];
    let kh = key_health(app).unwrap_or(json!({}));
    let summary = &kh["summary"];
    if h.is_none() {
        checks.push(json!({"name": "keypool has healthy keys", "ok": Value::Null,
            "state": "unknown", "detail": "unknown — proxy down, not zero"}));
    } else {
        let healthy = inum(&summary["healthy"]);
        let total = inum(&summary["total"]);
        checks.push(json!({"name": "keypool has healthy keys", "ok": healthy > 0,
            "detail": format!("{}/{} healthy", healthy, total)}));
    }
    let db_ok = !rows_json(&app.cfg, "SELECT 1 AS one").is_empty();
    checks.push(json!({"name": "dashboard database", "ok": db_ok,
        "detail": if db_ok { "write/read ok" } else { "unavailable" }}));
    let (perms_ok, perms_detail) = perms_check(app);
    checks.push(json!({"name": "file permissions", "ok": perms_ok, "detail": perms_detail}));
    let known: Vec<&Value> = checks.iter().filter(|c| !c["ok"].is_null()).collect();
    json!({
        "checks": checks,
        "ok": known.iter().all(|c| c["ok"].as_bool().unwrap_or(false)),
        "unknown": known.len() != checks.len(),
    })
}
fn perms_check(app: &App) -> (bool, String) {
    use std::os::unix::fs::PermissionsExt;
    let active = active_provider(app);
    let ap = prov(&active).unwrap();
    let mut issues = Vec::new();
    for p in [app.cfg.db.clone(), env_file(app), key_file(app, ap)] {
        if let Ok(meta) = std::fs::metadata(&p) {
            let mode = meta.permissions().mode() & 0o777;
            if mode & 0o077 != 0 {
                issues.push(format!("{}={:#o}", p.file_name().unwrap_or_default().to_string_lossy(), mode));
            }
        }
    }
    (issues.is_empty(), if issues.is_empty() { "all 0600".into() } else { issues.join(", ") })
}
fn recent_audit(app: &App, limit: i64) -> Vec<Value> {
    rows_json(&app.cfg, &format!(
        "SELECT ts,event,actor,ip,detail,hmac FROM audit_log ORDER BY id DESC LIMIT {}", limit))
}
async fn overview(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "overview", 600);
    let live = live_summary(&app);
    let detail: Vec<Value> = key_health(&app)
        .and_then(|kh| kh["keys"].as_array().cloned()).unwrap_or_default()
        .into_iter().filter(|d| d.is_object()).collect();
    let latencies: Vec<f64> = detail.iter()
        .filter_map(|d| d["last_latency_ms"].as_f64()).filter(|x| *x != 0.0).collect();
    let avg_latency = if latencies.is_empty() { Value::Null }
        else { json!(round1(latencies.iter().sum::<f64>() / latencies.len() as f64)) };
    let total_req: i64 = detail.iter().map(|d| inum(&d["total_requests"])).sum();
    let total_err: i64 = detail.iter().map(|d| inum(&d["total_errors"])).sum();
    let error_rate = if total_req > 0 { round2(total_err as f64 / total_req as f64 * 100.0) } else { 0.0 };
    let tail = log_summary(&app);
    let reachable = live["reachable"].as_bool().unwrap_or(false);
    let active = active_provider(&app);
    cached(&h, json!({
        "live": live,
        "keypool": configured_counts(&app, prov(&active).unwrap()),
        "runtime": runtime_status(&app),
        "config": resolved(&app),
        "runtime_provider": read_runtime_provider(&app),
        "metrics": {
            "active_requests": if reachable { live["keys"]["in_flight"].clone() } else { Value::Null },
            "total_requests": if reachable { json!(total_req) } else { Value::Null },
            "avg_latency_ms": if reachable { avg_latency } else { Value::Null },
            "error_rate_pct": if reachable { json!(error_rate) } else { Value::Null },
            "session_requests": tail["total"],
            "session_failed": tail["failed"],
        },
        "series": analytics_series(&app, 3, 300),
        "models": model_usage(&app, 6),
        "errors": log_recent_errors(&app, 5),
        "audit": recent_audit(&app, 8),
        "has_latency_history": !latencies.is_empty(),
    }), 2, vec![])
}
async fn system_status(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "system_status", 300);
    let unit = proxy_unit_status(&app);
    jresp(json!({
        "runtime": runtime_status(&app),
        "proxy": proxy_get(&app, "/health", 3000).unwrap_or(json!({"status": "unreachable"})),
        "proxy_unit": unit.clone(),
        "dashboard_unit": dashboard_unit_status(),
        "process": process_info(inum(&unit["pid"])),
        "version": version_info(&app),
        "health": health_checks(&app),
        "provider": read_runtime_provider(&app),
    }))
}
async fn system_diagnostics(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "diagnostics", 30);
    let disk_free_gb = {
        let (_, out) = run_text(&["df", "-B1", "--output=avail",
            app.cfg.root.to_string_lossy().as_ref()], None, 5);
        out.lines().nth(1).and_then(|l| l.trim().parse::<f64>().ok())
            .map(|b| round2(b / 1e9)).unwrap_or(0.0)
    };
    jresp(json!({
        "version": version_info(&app),
        "proxy_unit": proxy_unit_status(&app),
        "dashboard_unit": dashboard_unit_status(),
        "proxy": proxy_get(&app, "/health", 3000).map(|v| json!(v)).unwrap_or(Value::Null),
        "health": health_checks(&app),
        "env_file": env_file(&app).to_string_lossy(),
        "env_present": env_file(&app).exists(),
        "log": proxy_log_path(&app).to_string_lossy(),
        "disk_free_gb": disk_free_gb,
        "port": app.cfg.port,
    }))
}
fn check_updates(app: &App) -> Value {
    static C: OnceLock<Mutex<(f64, Option<Value>)>> = OnceLock::new();
    let c = C.get_or_init(|| Mutex::new((0.0, None)));
    {
        let g = c.lock().unwrap();
        if g.0 > 0.0 && mono() - g.0 < 60.0 {
            if let Some(v) = &g.1 { return v.clone(); }
        }
    }
    let root = app.cfg.root.to_string_lossy().into_owned();
    let (rc, _) = run_text(&["git", "-C", &root, "fetch", "--quiet"], None, 30);
    let v = if rc != 0 {
        json!({"available": false, "behind": 0, "ok": false,
               "detail": format!("update check failed (git fetch exit {})", rc)})
    } else {
        let (rc2, out) = run_text(&["git", "-C", &root, "rev-list", "--count", "HEAD..@{u}"], None, 20);
        if rc2 != 0 {
            json!({"available": false, "behind": 0, "ok": false,
                   "detail": "update check failed (no upstream comparison)"})
        } else if let Ok(n) = out.trim().parse::<i64>() {
            json!({"available": n > 0, "behind": n, "ok": true,
                   "detail": if n > 0 { "update available" } else { "up to date" }})
        } else {
            json!({"available": false, "behind": 0, "ok": false,
                   "detail": "update check failed (unparseable git output)"})
        }
    };
    *c.lock().unwrap() = (mono(), Some(v.clone()));
    v
}
async fn system_updates(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "updates", 6);
    jresp(check_updates(&app))
}
async fn system_backups(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "backups", 60);
    let dir = app.cfg.data.join("backups");
    let mut out: Vec<(f64, Value)> = Vec::new();
    if let Ok(entries) = std::fs::read_dir(&dir) {
        for e in entries.flatten() {
            let p = e.path();
            if p.is_symlink() { continue; }
            if let Ok(meta) = e.metadata() {
                if meta.is_dir() {
                    let mtime = meta.modified().ok()
                        .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
                        .map(|d| d.as_secs_f64()).unwrap_or(0.0);
                    out.push((mtime, json!({
                        "name": e.file_name().to_string_lossy(),
                        "ts": mtime as i64,
                        "path": p.to_string_lossy(),
                    })));
                }
            }
        }
    }
    out.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    let backups: Vec<Value> = out.into_iter().take(20).map(|(_, v)| v).collect();
    jresp(json!({"backups": backups}))
}
fn run_cli(app: &App, args: &[&str], timeout_s: u64) -> Value {
    let script = app.cfg.root.join("atlas/bin/atlas");
    let venv_py = app.cfg.root.join(".venv/bin/python");
    let py = if venv_py.exists() { venv_py.to_string_lossy().into_owned() }
        else { which("python3").map(|p| p.to_string_lossy().into_owned()).unwrap_or("python3".into()) };
    let mut argv: Vec<&str> = vec![&py, script.to_str().unwrap_or("")];
    argv.extend(args);
    let (rc, out, errb, _) = run_cmd(&argv, Some(&app.cfg.root), timeout_s, 1_000_000);
    let mut text = String::from_utf8_lossy(&out).into_owned();
    text.push_str(&String::from_utf8_lossy(&errb));
    json!({"ok": rc == 0, "code": rc, "output": text.trim(), "argv": args})
}
async fn system_doctor(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "doctor", 6);
    jresp(run_cli(&app, &["doctor"], 60))
}
async fn system_update(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "update_info", 30);
    let method = if penv("ATLAS_NPM_INSTALL").map(|v| v == "1").unwrap_or(false) {
        "npm"
    } else if Path::new(&home_dir()).join(".atlas/runtime.json").is_file()
        && !app.cfg.root.join(".git").exists() { "npm" } else { "github" };
    let root = app.cfg.root.to_string_lossy().into_owned();
    let (rc, current) = run_text(&["git", "-C", &root, "describe", "--tags", "--always"], None, 10);
    let current = if rc == 0 && !current.is_empty() { current } else { "unknown".into() };
    let res = check_updates(&app);
    jresp(json!({
        "ok": true, "method": method, "current": current,
        "available": res["available"], "behind": res["behind"], "detail": res["detail"],
    }))
}

// ---------- live / logs ----------
async fn live(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "live", 300);
    cached(&h, json!({
        "requests": log_requests(&app, 120),
        "summary": log_summary(&app),
        "proxy": live_summary(&app),
    }), 2, vec![])
}
async fn live_errors(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "live", 300);
    cached(&h, json!({"errors": log_recent_errors(&app, 30)}), 2, vec![])
}
async fn logs(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "live", 300);
    let q = qmap(&uri);
    let limit = qi64(&q, "limit", 200).clamp(10, 500) as usize;
    cached(&h, json!({
        "lines": log_raw_lines(&app, limit,
            q.get("level").map(|s| s.as_str()).unwrap_or(""),
            q.get("q").map(|s| s.as_str()).unwrap_or("")),
        "levels": ["DEBUG","INFO","WARNING","ERROR","SUCCESS"],
    }), 2, vec![])
}

// ---------- folders ----------
fn recent_folders(app: &App, owner: &str, limit: usize) -> Vec<String> {
    let owner_esc = owner.replace('\'', "''");
    let mut out: Vec<String> = rows_json(&app.cfg, &format!(
        "SELECT path FROM chat_recent_folder WHERE owner='{}' ORDER BY used_at DESC LIMIT 20",
        owner_esc)).iter().map(|r| s(&r["path"])).collect();
    if out.len() < limit {
        for r in rows_json(&app.cfg, &format!(
            "SELECT cwd, MAX(updated_at) AS u FROM chat_session \
             WHERE cwd!='' AND cwd!='/' AND (owner='{}' OR owner='') \
             GROUP BY cwd ORDER BY u DESC LIMIT 20", owner_esc)) {
            let cwd = s(&r["cwd"]);
            if !out.contains(&cwd) { out.push(cwd); }
        }
    }
    let mut existing = Vec::new();
    for p in out {
        if let Ok(v) = validate_folder(&p) {
            if !existing.contains(&v) { existing.push(v); }
            if existing.len() >= limit { break; }
        }
    }
    existing
}
fn default_folder(app: &App, owner: &str) -> String {
    if let Some(first) = recent_folders(app, owner, 1).into_iter().next() { return first; }
    validate_folder(&home_dir()).unwrap_or_else(|_| home_dir())
}
fn folder_info(path: &str) -> Value {
    json!({"path": path,
           "name": Path::new(path).file_name().map(|n| n.to_string_lossy().into_owned())
               .unwrap_or_else(|| path.to_string()),
           "display": display_path(path)})
}
fn search_folders(app: &App, owner: &str, query: &str, limit: usize) -> Vec<String> {
    let q = query.trim();
    if q.is_empty() { return recent_folders(app, owner, limit); }
    let limit = limit.clamp(1, 50);
    if q.contains('/') || q.starts_with('~') {
        let expanded = expanduser(q).to_string_lossy().into_owned();
        let (base, leaf) = match expanded.rsplit_once('/') {
            Some((b, l)) => (if b.is_empty() { "/".to_string() } else { b.to_string() }, l.to_lowercase()),
            None => ("/".to_string(), expanded.to_lowercase()),
        };
        let Ok(base) = validate_folder(&base) else { return vec![] };
        let mut hits: Vec<String> = Vec::new();
        if let Ok(entries) = std::fs::read_dir(&base) {
            for e in entries.flatten() {
                let name = e.file_name().to_string_lossy().into_owned();
                let is_dir = e.file_type().map(|t| t.is_dir()).unwrap_or(false);
                if is_dir && name.to_lowercase().contains(&leaf)
                    && (leaf.starts_with('.') || !name.starts_with('.')) {
                    hits.push(e.path().to_string_lossy().into_owned());
                }
            }
        }
        if let Ok(exact) = validate_folder(&expanded) {
            hits.retain(|h| h != &exact);
            hits.insert(0, exact);
        }
        let (first, rest) = if hits.len() > 1 && validate_folder(&expanded).is_ok() {
            (vec![hits[0].clone()], hits[1..].to_vec())
        } else { (vec![], hits) };
        let mut rest = rest;
        rest.sort_by(|a, b| {
            let na = Path::new(a).file_name().unwrap_or_default().to_string_lossy().to_lowercase();
            let nb = Path::new(b).file_name().unwrap_or_default().to_string_lossy().to_lowercase();
            na.cmp(&nb).then(a.cmp(b))
        });
        let mut out = first;
        out.extend(rest);
        out.truncate(limit);
        return out;
    }
    let needle = q.to_lowercase();
    let show_hidden = needle.starts_with('.');
    let skip = ["node_modules","__pycache__",".git",".venv","venv",".cache",".npm",
                ".local","site-packages",".tox",".mypy_cache",".pytest_cache","dist",
                "build",".next","target"];
    let mut roots: Vec<String> = Vec::new();
    for r in std::iter::once(home_dir()).chain(recent_folders(app, owner, 5)) {
        if let Ok(v) = validate_folder(&r) {
            if !roots.contains(&v) { roots.push(v); }
        }
    }
    let mut hits: Vec<(i64, i64, String)> = Vec::new();
    for r in &roots {
        let name = Path::new(r).file_name().unwrap_or_default().to_string_lossy().to_lowercase();
        if name.contains(&needle) { hits.push((0, 0, r.clone())); }
    }
    let mut seen: HashSet<String> = HashSet::new();
    let mut queue: std::collections::VecDeque<(String, i64)> =
        roots.iter().map(|r| (r.clone(), 0)).collect();
    let mut visited = 0usize;
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(1500);
    while let Some((path, depth)) = queue.pop_front() {
        if visited >= 6000 { break; }
        if visited % 256 == 0 && std::time::Instant::now() > deadline { break; }
        if seen.contains(&path) || depth >= 4 { continue; }
        seen.insert(path.clone());
        visited += 1;
        if let Ok(entries) = std::fs::read_dir(&path) {
            for e in entries.flatten() {
                let name = e.file_name().to_string_lossy().into_owned();
                if skip.contains(&name.as_str()) { continue; }
                if name.starts_with('.') && !show_hidden { continue; }
                let is_dir = e.file_type().map(|t| t.is_dir()).unwrap_or(false);
                if !is_dir { continue; }
                let child = e.path().to_string_lossy().into_owned();
                let lname = name.to_lowercase();
                if lname.contains(&needle) {
                    hits.push((if lname.starts_with(&needle) { 0 } else { 1 }, depth + 1, child.clone()));
                }
                queue.push_back((child, depth + 1));
            }
        }
    }
    hits.sort_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1))
        .then(a.2.to_lowercase().cmp(&b.2.to_lowercase())));
    let mut out: Vec<String> = Vec::new();
    for (_, _, p) in hits {
        if !out.contains(&p) { out.push(p); }
        if out.len() >= limit { break; }
    }
    out
}
async fn folders_search(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "folders_search", 120);
    let q = qmap(&uri);
    let query = q.get("q").cloned().unwrap_or_default();
    if query.len() > 512 { return err(400, "query too long"); }
    let owner = owner_of(&app);
    let results: Vec<Value> = search_folders(&app, &owner, &query, 20)
        .iter().map(|p| folder_info(p)).collect();
    jresp(json!({"results": results}))
}

// ---------- git (read) ----------
fn git_run(cwd: &str, args: &[&str], max_bytes: usize) -> (i32, Vec<u8>, Vec<u8>, bool) {
    let mut argv: Vec<&str> = vec!["git", "-C", cwd];
    argv.extend(args);
    run_cmd_env(&argv, None, 15, max_bytes, &[
        ("GIT_TERMINAL_PROMPT", "0"), ("LC_ALL", "C"), ("GIT_PAGER", "cat"),
        ("PAGER", "cat"), ("GIT_EDITOR", "true"), ("EDITOR", "true"),
        ("GIT_OPTIONAL_LOCKS", "0"),
    ])
}
fn git_text(raw: &[u8]) -> String { String::from_utf8_lossy(raw).into_owned() }
fn resolve_repo(raw_path: &str) -> Result<Value, (u16, String)> {
    let path = validate_folder(raw_path).map_err(|e| (400, e))?;
    let (rc, out, _, _) = git_run(&path,
        &["rev-parse", "--show-toplevel", "--is-inside-work-tree", "--git-dir"], 65536);
    let name = Path::new(&path).file_name()
        .map(|n| n.to_string_lossy().into_owned()).unwrap_or_else(|| path.clone());
    let mut info = json!({"path": path, "name": name,
        "display": display_path(&path), "is_repo": false});
    if rc != 0 { return Ok(info); }
    let text = git_text(&out);
    let lines: Vec<&str> = text.trim().lines().collect();
    if lines.len() < 2 || lines[1].trim() != "true" { return Ok(info); }
    let toplevel = match Path::new(lines[0].trim()).canonicalize() {
        Ok(p) => p.to_string_lossy().into_owned(),
        Err(_) => return Ok(info),
    };
    info["is_repo"] = json!(true);
    info["root_name"] = json!(Path::new(&toplevel).file_name()
        .map(|n| n.to_string_lossy().into_owned()).unwrap_or_else(|| toplevel.clone()));
    info["root_display"] = json!(display_path(&toplevel));
    info["root"] = json!(toplevel);
    Ok(info)
}
fn require_repo(raw_path: &str) -> Result<String, (u16, String)> {
    let info = resolve_repo(raw_path)?;
    if !info["is_repo"].as_bool().unwrap_or(false) {
        return Err((400, format!("not a git repository: {}", s(&info["display"]))));
    }
    Ok(s(&info["root"]))
}
fn parse_git_status(raw: &[u8]) -> (Value, Vec<Value>) {
    let mut branch = json!({"head": Value::Null, "oid": Value::Null,
        "upstream": Value::Null, "ahead": Value::Null, "behind": Value::Null,
        "detached": false, "unborn": false});
    let mut entries: Vec<Value> = Vec::new();
    let fields: Vec<&[u8]> = raw.split(|b| *b == 0).collect();
    let mut i = 0;
    while i < fields.len() {
        let rec = String::from_utf8_lossy(fields[i]).into_owned();
        i += 1;
        if rec.is_empty() { continue; }
        if let Some(rest) = rec.strip_prefix("# ") {
            let (key, value) = rest.split_once(' ').unwrap_or((rest, ""));
            let value = value.trim();
            match key {
                "branch.oid" => {
                    branch["oid"] = if value == "(initial)" { Value::Null } else { json!(value) };
                    branch["unborn"] = json!(value == "(initial)");
                }
                "branch.head" => {
                    if value.starts_with("(detached") {
                        branch["detached"] = json!(true);
                        branch["head"] = Value::Null;
                    } else { branch["head"] = json!(value); }
                }
                "branch.upstream" => {
                    branch["upstream"] = if value.is_empty() { Value::Null } else { json!(value) };
                }
                "branch.ab" => {
                    let parts: Vec<&str> = value.split_whitespace().collect();
                    if parts.len() == 2 {
                        branch["ahead"] = json!(parts[0].trim_start_matches('+').parse::<i64>().unwrap_or(0));
                        branch["behind"] = json!(parts[1].trim_start_matches('-').parse::<i64>().unwrap_or(0));
                    }
                }
                _ => {}
            }
            continue;
        }
        let kind = rec.chars().next().unwrap_or(' ');
        if kind == '1' || kind == '2' {
            let n = if kind == '1' { 8 } else { 9 };
            let parts: Vec<&str> = rec.splitn(n + 1, ' ').collect();
            if parts.len() < n + 1 { continue; }
            let xy = parts[1];
            let mut entry = json!({
                "path": parts[n],
                "index": xy.chars().nth(0).map(|c| c.to_string()).unwrap_or_default(),
                "worktree": xy.chars().nth(1).map(|c| c.to_string()).unwrap_or_default(),
                "orig_path": Value::Null, "conflict": false, "untracked": false,
            });
            if kind == '2' && i < fields.len() {
                entry["orig_path"] = json!(String::from_utf8_lossy(fields[i]).into_owned());
                i += 1;
            }
            entries.push(entry);
        } else if kind == 'u' {
            let parts: Vec<&str> = rec.splitn(11, ' ').collect();
            if parts.len() < 11 { continue; }
            entries.push(json!({
                "path": parts[10],
                "index": parts[1].chars().nth(0).map(|c| c.to_string()).unwrap_or_default(),
                "worktree": parts[1].chars().nth(1).map(|c| c.to_string()).unwrap_or_default(),
                "orig_path": Value::Null, "conflict": true, "untracked": false,
            }));
        } else if kind == '?' {
            entries.push(json!({
                "path": rec[2.min(rec.len())..].to_string(),
                "index": "?", "worktree": "?",
                "orig_path": Value::Null, "conflict": false, "untracked": true,
            }));
        }
    }
    (branch, entries)
}
fn git_counts(entries: &[Value]) -> Value {
    let staged = entries.iter().filter(|e| !e["untracked"].as_bool().unwrap_or(false)
        && !e["conflict"].as_bool().unwrap_or(false)
        && ![".", "?", " "].contains(&s(&e["index"]).as_str())).count();
    let unstaged = entries.iter().filter(|e| !e["untracked"].as_bool().unwrap_or(false)
        && !e["conflict"].as_bool().unwrap_or(false)
        && ![".", "?", " "].contains(&s(&e["worktree"]).as_str())).count();
    let untracked = entries.iter().filter(|e| e["untracked"].as_bool().unwrap_or(false)).count();
    let conflicts = entries.iter().filter(|e| e["conflict"].as_bool().unwrap_or(false)).count();
    json!({"staged": staged, "unstaged": unstaged, "untracked": untracked,
           "conflicts": conflicts, "total": entries.len(), "dirty": !entries.is_empty()})
}
fn git_operation(root: &str) -> Value {
    let (rc, out, _, _) = git_run(root, &["rev-parse", "--git-dir"], 65536);
    if rc != 0 { return Value::Null; }
    let git_dir = git_text(&out).trim().to_string();
    let git_dir = if Path::new(&git_dir).is_absolute() { PathBuf::from(git_dir) }
        else { Path::new(root).join(git_dir) };
    for (marker, label) in [("MERGE_HEAD","merge"),("rebase-merge","rebase"),
                            ("rebase-apply","rebase"),("CHERRY_PICK_HEAD","cherry-pick"),
                            ("REVERT_HEAD","revert")] {
        if git_dir.join(marker).exists() { return json!(label); }
    }
    Value::Null
}
fn git_status_value(raw_path: &str) -> Result<Value, (u16, String)> {
    let info = resolve_repo(raw_path)?;
    if !info["is_repo"].as_bool().unwrap_or(false) {
        let mut out = info;
        out["branch"] = Value::Null; out["files"] = json!([]);
        out["counts"] = Value::Null; out["remotes"] = json!([]);
        out["operation"] = Value::Null; out["truncated"] = json!(false);
        return Ok(out);
    }
    let root = s(&info["root"]);
    let (rc, out, errb, truncated) = git_run(&root,
        &["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=normal"], 2_000_000);
    if rc != 0 && out.is_empty() {
        let tail = git_text(&errb).trim().to_string();
        return Err((500, if tail.is_empty() { "git status failed".into() } else { tail }));
    }
    let (branch, entries) = parse_git_status(&out);
    let counts = git_counts(&entries);
    let files_truncated = truncated || entries.len() > 500;
    let files: Vec<Value> = entries.into_iter().take(500).collect();
    let (rc2, rout, _, _) = git_run(&root, &["remote"], 65536);
    let remotes: Vec<String> = if rc2 == 0 {
        git_text(&rout).lines().map(|l| l.trim().to_string())
            .filter(|l| !l.is_empty()).take(20).collect()
    } else { vec![] };
    let mut result = info;
    result["branch"] = branch;
    result["files"] = json!(files);
    result["files_truncated"] = json!(files_truncated);
    result["counts"] = counts;
    result["remotes"] = json!(remotes);
    result["operation"] = git_operation(&root);
    result["truncated"] = json!(truncated);
    Ok(result)
}
fn git_summary(raw_path: &str) -> Value {
    match git_status_value(raw_path) {
        Ok(st) => json!({
            "path": st["path"], "name": st["name"], "display": st["display"],
            "is_repo": st["is_repo"],
            "root": st.get("root").cloned().unwrap_or(Value::Null),
            "root_name": st.get("root_name").cloned().unwrap_or(Value::Null),
            "root_display": st.get("root_display").cloned().unwrap_or(Value::Null),
            "branch": st["branch"], "counts": st["counts"], "operation": st["operation"],
        }),
        Err(_) => {
            let info = resolve_repo(raw_path).unwrap_or_else(|_|
                json!({"path": raw_path, "is_repo": false}));
            let mut out = info;
            out["branch"] = Value::Null;
            out["counts"] = Value::Null;
            out
        }
    }
}
async fn git_repos(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "git", 60);
    let owner = owner_of(&app);
    let mut recents = recent_folders(&app, &owner, 10);
    let mut default_folder_path = default_folder(&app, &owner);
    if recents.is_empty() {
        // Seed the picker with ~/project when it exists and no folder
        // has been recorded yet, so the panel opens on the project
        // instead of bare home with an empty recents list.
        let seed = Path::new(&home_dir()).join("project");
        if let Ok(seed) = validate_folder(&seed.to_string_lossy()) {
            default_folder_path = seed.clone();
            recents.push(seed);
        }
    }
    let mut seen_roots: HashSet<String> = HashSet::new();
    let mut annotated: Vec<Value> = Vec::new();
    for path in &recents {
        let info = git_summary(path);
        let root = s(&info["root"]);
        if !root.is_empty() {
            if seen_roots.contains(&root) { continue; }
            seen_roots.insert(root);
        }
        annotated.push(info);
    }
    let default_info = git_summary(&default_folder_path);
    let (default, source) = if default_info["is_repo"].as_bool().unwrap_or(false) {
        (default_info, "chat-folder")
    } else if let Some(first) = annotated.iter()
        .find(|r| r["is_repo"].as_bool().unwrap_or(false)) {
        (first.clone(), "recent-repo")
    } else { (default_info, "chat-folder") };
    jresp(json!({
        "username": username(), "home": home_dir(),
        "default": default, "default_source": source, "recents": annotated,
    }))
}
async fn git_repos_search(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "git_search", 120);
    let q = qmap(&uri);
    let query = q.get("q").cloned().unwrap_or_default();
    if query.len() > 512 { return err(400, "query too long"); }
    let owner = owner_of(&app);
    let results: Vec<Value> = search_folders(&app, &owner, &query, 20)
        .iter().map(|p| git_summary(p)).collect();
    jresp(json!({"results": results}))
}
async fn git_status(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "git", 120);
    let q = qmap(&uri);
    let path = q.get("path").cloned().unwrap_or_default();
    if path.is_empty() || path.len() > 4096 { return err(400, "path is required"); }
    match git_status_value(&path) {
        Ok(v) => jresp(v),
        Err((code, detail)) => err(code, &detail),
    }
}
async fn git_log(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "git", 120);
    let q = qmap(&uri);
    let path = q.get("path").cloned().unwrap_or_default();
    if path.is_empty() || path.len() > 4096 { return err(400, "path is required"); }
    let root = match require_repo(&path) { Ok(r) => r, Err((c, d)) => return err(c, &d) };
    let limit = qi64(&q, "limit", 30).clamp(1, 100);
    let fmt = "--format=%H%x1f%h%x1f%s%x1f%an%x1f%aI%x1e";
    let narg = format!("-n{}", limit);
    let (rc, out, errb, truncated) = git_run(&root, &["log", &narg, fmt], 512_000);
    if rc != 0 {
        let e = git_text(&errb);
        if e.contains("does not have any commits") || e.contains("bad default revision")
            || e.contains("unknown revision") {
            return jresp(json!({"commits": [], "unborn": true, "truncated": false}));
        }
        let tail = e.trim().to_string();
        return err(500, if tail.is_empty() { "git log failed" } else { &tail });
    }
    let mut commits = Vec::new();
    for rec in git_text(&out).split('\x1e') {
        let rec = rec.trim_matches('\n');
        if rec.trim().is_empty() { continue; }
        let parts: Vec<&str> = rec.split('\x1f').collect();
        if parts.len() != 5 { continue; }
        commits.push(json!({"hash": parts[0], "short": parts[1], "subject": parts[2],
                            "author": parts[3], "date": parts[4]}));
    }
    jresp(json!({"commits": commits, "unborn": false, "truncated": truncated}))
}
fn validate_rel_file(root: &str, file: &str) -> Result<String, (u16, String)> {
    let f = file.trim();
    if f.is_empty() || f.len() > 4096 || f.contains('\0')
        || Path::new(f).is_absolute() || f.starts_with('~') {
        return Err((400, format!("invalid file path: {:?}", file)));
    }
    if f.split('/').any(|p| p.is_empty() || p == "." || p == "..") {
        return Err((400, format!("invalid file path: {:?}", file)));
    }
    let joined = Path::new(root).join(f);
    let norm = joined.to_string_lossy().into_owned();
    if norm != root && !norm.starts_with(&format!("{}/", root.trim_end_matches('/'))) {
        return Err((400, format!("file path escapes the repository: {:?}", file)));
    }
    Ok(f.to_string())
}
async fn git_diff(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "git", 120);
    let q = qmap(&uri);
    let path = q.get("path").cloned().unwrap_or_default();
    let file = q.get("file").cloned().unwrap_or_default();
    let staged = qbool(&q, "staged", false);
    if path.is_empty() || path.len() > 4096 || file.is_empty() || file.len() > 4096 {
        return err(400, "path and file are required");
    }
    let root = match require_repo(&path) { Ok(r) => r, Err((c, d)) => return err(c, &d) };
    let rel = match validate_rel_file(&root, file.trim_end_matches('/')) {
        Ok(r) => r, Err((c, d)) => return err(c, &d),
    };
    if Path::new(&root).join(&rel).is_dir() {
        return jresp(json!({"path": rel, "staged": staged, "tracked": false,
            "diff": "", "binary": false, "truncated": false,
            "note": "Untracked directory — stage it to include its files, or pick a file inside it."}));
    }
    let literal = format!(":(literal){}", rel);
    let (rc, _, _, _) = git_run(&root, &["ls-files", "--error-unmatch", "--", &literal], 65536);
    let tracked = rc == 0;
    let (rc, out, errb, truncated) = if !tracked && !staged {
        let r = git_run(&root, &["diff", "--no-index", "--", "/dev/null", &rel], 400_000);
        if r.0 != 0 && r.0 != 1 {
            let tail = git_text(&r.2).trim().to_string();
            return err(400, if tail.is_empty() { "could not diff that file" } else { &tail });
        }
        r
    } else {
        let mut targets = vec![literal.clone()];
        if let Ok(st) = git_status_value(&root) {
            if let Some(files) = st["files"].as_array() {
                for e in files {
                    if s(&e["path"]) == rel && !e["orig_path"].is_null() {
                        targets.push(format!(":(literal){}", s(&e["orig_path"])));
                        break;
                    }
                }
            }
        }
        let mut args: Vec<&str> = vec!["diff", "--no-color"];
        if staged { args.push("--cached"); }
        args.push("--");
        let target_refs: Vec<&str> = targets.iter().map(|t| t.as_str()).collect();
        args.extend(&target_refs);
        let r = git_run(&root, &args, 400_000);
        if r.0 != 0 {
            let tail = git_text(&r.2).trim().to_string();
            return err(500, if tail.is_empty() { "git diff failed" } else { &tail });
        }
        r
    };
    let _ = rc; let _ = errb;
    let text = git_text(&out);
    jresp(json!({
        "path": rel, "staged": staged, "tracked": tracked,
        "binary": text.contains("Binary files"),
        "diff": text, "truncated": truncated,
    }))
}

// ---------- harness ----------
struct Harness { name: &'static str, display: &'static str, verify_cmd: &'static str, exe: &'static str }
const HARNESSES: &[Harness] = &[
    Harness{name:"claude",display:"Claude Code",verify_cmd:"claude -p \"say Claude Code configured and working\"",exe:"claude"},
    Harness{name:"codex",display:"Codex CLI",verify_cmd:"codex exec \"working\"",exe:"codex"},
    Harness{name:"hermes",display:"Hermes Agent",verify_cmd:"hermes -z \"say Hermes configured and working\"",exe:"hermes"},
    Harness{name:"opencode",display:"OpenCode",verify_cmd:"opencode run \"say OpenCode configured and working\"",exe:"opencode"},
    Harness{name:"pi",display:"Pi",verify_cmd:"pi -p --model atlas/atlas \"say Pi configured and working\"",exe:"pi"},
];
fn harness_config_path(name: &str) -> PathBuf {
    let home = PathBuf::from(home_dir());
    match name {
        "claude" => penv("CLAUDE_CONFIG_DIR").filter(|v| !v.is_empty())
            .map(|v| expanduser(&v)).unwrap_or_else(|| home.join(".claude")).join("settings.json"),
        "codex" => penv("CODEX_HOME").filter(|v| !v.is_empty())
            .map(|v| expanduser(&v)).unwrap_or_else(|| home.join(".codex")).join("config.toml"),
        "hermes" => penv("HERMES_HOME").filter(|v| !v.is_empty())
            .map(|v| expanduser(&v)).unwrap_or_else(|| home.join(".hermes")).join("config.yaml"),
        "opencode" => penv("XDG_CONFIG_HOME").filter(|v| !v.is_empty())
            .map(|v| expanduser(&v).join("opencode"))
            .unwrap_or_else(|| home.join(".config/opencode"))
            .join("opencode.json"),
        "pi" => penv("PI_CODING_AGENT_DIR").filter(|v| !v.is_empty())
            .map(|v| expanduser(&v)).unwrap_or_else(|| home.join(".pi/agent")).join("models.json"),
        _ => home,
    }
}
fn binary_path(exe: &str) -> Option<PathBuf> {
    if let Some(p) = which(exe) { return Some(p); }
    let home = PathBuf::from(home_dir());
    for rel in [".local/bin",".opencode/bin",".bun/bin",".npm-global/bin",
                ".hermes/hermes-agent/venv/bin",".hermes/bin","bin",".cargo/bin"] {
        let cand = home.join(rel).join(exe);
        if is_exec(&cand) { return Some(cand); }
    }
    for d in ["/opt/homebrew/bin","/usr/local/bin","/usr/local/lib/hermes-agent/.hermes/bin"] {
        let cand = Path::new(d).join(exe);
        if is_exec(&cand) { return Some(cand); }
    }
    None
}
fn atlas_base_url(app: &App) -> String {
    let port = env_file_map(app).get("LISTEN_PORT").and_then(|v| v.parse::<u16>().ok())
        .or_else(|| penv("LISTEN_PORT").and_then(|v| v.parse().ok())).unwrap_or(8788);
    format!("http://127.0.0.1:{}", port)
}
fn same_base(found: &str, expected: &str) -> bool {
    let norm = |u: &str| -> (String, String, String) {
        let u = u.trim().trim_end_matches('/');
        if u.is_empty() { return (String::new(), String::new(), String::new()); }
        let u = if u.contains("://") { u.to_string() } else { format!("http://{}", u) };
        let (scheme, rest) = u.split_once("://").unwrap();
        let (hostport, path) = match rest.split_once('/') {
            Some((h, p)) => (h, format!("/{}", p.trim_end_matches('/'))),
            None => (rest, String::new()),
        };
        let (host, port) = match hostport.rsplit_once(':') {
            Some((h, p)) => (h.to_lowercase(), p.to_string()),
            None => (hostport.to_lowercase(), String::new()),
        };
        let host = if host == "localhost" { "127.0.0.1".into() } else { host };
        let path = if path == "/v1" { String::new() } else { path };
        (scheme.to_lowercase(), format!("{}:{}", host, port), path)
    };
    norm(found) == norm(expected)
}
fn harness_endpoint(app: &App, name: &str) -> (String, Vec<String>) {
    // (endpoint found in config, warnings) — routing judged by base_url only.
    let cfg = harness_config_path(name);
    let mut warnings = Vec::new();
    if !cfg.is_file() {
        if name == "opencode" {
            let jsonc = cfg.with_file_name("opencode.jsonc");
            if jsonc.is_file() {
                let text = std::fs::read_to_string(&jsonc).unwrap_or_default();
                return (find_json_base_url(&text), warnings);
            }
        }
        warnings.push(format!("no {} yet", cfg.file_name().unwrap_or_default().to_string_lossy()));
        return (String::new(), warnings);
    }
    let text = std::fs::read_to_string(&cfg).unwrap_or_default();
    let endpoint = match name {
        "claude" => {
            let v: Value = serde_json::from_str(&text).unwrap_or(json!({}));
            s(&v["env"]["ANTHROPIC_BASE_URL"])
        }
        "codex" => {
            // selected provider's base_url if resolvable, else first base_url
            let provider = text.lines().find_map(|l| {
                let l = l.trim();
                l.strip_prefix("model_provider").and_then(|r| r.split_once('='))
                    .map(|(_, v)| v.trim().trim_matches('"').to_string())
            }).unwrap_or_default();
            let mut current_section = String::new();
            let mut fallback = String::new();
            for line in text.lines() {
                let l = line.trim();
                if l.starts_with('[') { current_section = l.trim_matches(['[', ']']).to_string(); continue; }
                if let Some(rest) = l.strip_prefix("base_url") {
                    if let Some((_, v)) = rest.split_once('=') {
                        let v = v.trim().trim_matches('"').to_string();
                        if fallback.is_empty() { fallback = v.clone(); }
                        if current_section == format!("model_providers.{}", provider) {
                            return (v, warnings);
                        }
                    }
                }
            }
            fallback
        }
        "hermes" => {
            // model: block base_url only (HermesAdapter.config_state).
            match hermes_model_block(&text) {
                None => {
                    warnings.push("no top-level model: block".into());
                    String::new()
                }
                Some(block) => {
                    let mut found = String::new();
                    for line in &block {
                        if let Some(rest) = line.trim().strip_prefix("base_url:") {
                            found = rest.trim().trim_matches('"')
                                .trim_matches('\'').to_string();
                        }
                    }
                    if found.is_empty() {
                        warnings.push("no base_url in the model: block".into());
                    }
                    found
                }
            }
        }
        "opencode" | "pi" => find_json_base_url(&text),
        _ => String::new(),
    };
    let _ = app;
    (endpoint, warnings)
}
fn find_json_base_url(text: &str) -> String {
    // Prefer provider.atlas baseURL/base_url, else first baseURL/base_url.
    if let Ok(v) = serde_json::from_str::<Value>(text) {
        for key in ["baseURL", "base_url", "baseUrl"] {
            let cand = &v["provider"]["atlas"]["options"][key];
            if !s(cand).is_empty() { return s(cand); }
            let cand = &v["providers"]["atlas"][key];
            if !s(cand).is_empty() { return s(cand); }
            let cand = &v["provider"]["atlas"][key];
            if !s(cand).is_empty() { return s(cand); }
        }
    }
    for key in ["\"baseURL\"", "\"base_url\"", "\"baseUrl\""] {
        if let Some(i) = text.find(key) {
            let tail = &text[i + key.len()..];
            if let Some(colon) = tail.find(':') {
                let after = tail[colon + 1..].trim_start();
                if after.starts_with('"') {
                    if let Some(end) = after[1..].find('"') {
                        return after[1..1 + end].to_string();
                    }
                }
            }
        }
    }
    String::new()
}
fn harness_verify_hint(name: &str) -> &'static str {
    // Adapter inspect_and_plan verify_hint (atlas/bin/harness/*.py).
    match name {
        "claude" => "claude auth status --text",
        "codex" => "codex doctor",
        "hermes" => "hermes config get model --json",
        "opencode" => "opencode run \"say OpenCode configured and working\"",
        "pi" => "pi --list-models atlas",
        _ => "",
    }
}
fn version_first_line(bin: &str, timeout_s: u64) -> Result<String, bool> {
    // Ok(first line of stdout-or-stderr); Err(true)=timeout, Err(false)=spawn error.
    let (rc, out, errb, _) = run_cmd(&[bin, "--version"], None, timeout_s, 1_000_000);
    if rc == 124 { return Err(true); }
    if rc == 127 && out.is_empty() && errb == b"command not found" { return Err(false); }
    let text = if !out.is_empty() {
        String::from_utf8_lossy(&out).into_owned()
    } else {
        String::from_utf8_lossy(&errb).into_owned()
    };
    Ok(text.trim().lines().next().unwrap_or("").trim().to_string())
}
fn harness_detect(app: &App, hz: &Harness) -> (bool, String) {
    if let Some(bin) = binary_path(hz.exe) {
        let bin = bin.to_string_lossy().into_owned();
        if hz.name == "hermes" {
            // HermesAdapter.detect: 90s probe; diagnostics on the same
            // stream are never presented as a version.
            let ver = match version_first_line(&bin, 90) {
                Ok(v) => v,
                Err(true) => "(version probe timed out)".to_string(),
                Err(false) => "(version unknown)".to_string(),
            };
            let is_version = {
                let t = ver.trim_start();
                t.starts_with("Hermes")
                    && t[6..].chars().next()
                        .map(|c| !(c.is_ascii_alphanumeric() || c == '_'))
                        .unwrap_or(true)
            };
            if !ver.is_empty() && !is_version {
                let short: String = ver.trim().chars().take(120).collect();
                return (true, format!("found {} — {}", bin, short));
            }
            return (true, format!("found {} {}", bin, ver).trim().to_string());
        }
        let ver = version_first_line(&bin, 10)
            .unwrap_or_else(|_| "(version unknown)".to_string());
        return (true, format!("found {} {}", bin, ver).trim().to_string());
    }
    let cfg = harness_config_path(hz.name);
    let dir = cfg.parent().map(|p| p.to_path_buf()).unwrap_or_default();
    match hz.name {
        "claude" if cfg.is_file() || dir.is_dir() => {
            return (true, format!(
                "claude config present at {} (binary not on PATH)", dir.display()));
        }
        "codex" if cfg.is_file() || dir.is_dir() => {
            return (true, format!(
                "codex home present at {} (binary not on PATH)", dir.display()));
        }
        "hermes" if cfg.is_file() || dir.is_dir() => {
            return (true, format!(
                "hermes home present at {} (binary not on PATH)", dir.display()));
        }
        "opencode" => {
            let local = Path::new(&home_dir()).join(".opencode/bin/opencode");
            if local.exists() {
                return (true, format!("found {} (not on PATH)", local.display()));
            }
            if dir.is_dir() {
                return (true, format!(
                    "opencode config present at {} (binary not on PATH)",
                    dir.display()));
            }
        }
        "pi" if dir.is_dir() => {
            return (true, format!(
                "pi config present at {} (binary not on PATH)", dir.display()));
        }
        _ => {}
    }
    let _ = app;
    (false, match hz.name {
        "claude" => "claude binary not found on PATH and no ~/.claude. Install via the native installer (curl -fsSL https://claude.ai/install.sh | bash), `npm i -g @anthropic-ai/claude-code`, or `brew install --cask claude-code`.".into(),
        "codex" => "codex binary not found on PATH and no ~/.codex. Install via `npm i -g @openai/codex`, `brew install codex`, or the GitHub releases binary.".into(),
        "hermes" => "hermes binary not found on PATH and no ~/.hermes. Install via `curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash -s -- --non-interactive`.".into(),
        "opencode" => "opencode binary not found on PATH and no ~/.config/opencode. Install via `curl -fsSL https://opencode.ai/install | bash`, `npm i -g opencode-ai`, or `brew install anomalyco/tap/opencode`.".into(),
        "pi" => "pi binary not found on PATH and no ~/.pi. Install via `npm install -g --ignore-scripts @earendil-works/pi-coding-agent` or `curl -fsSL https://pi.dev/install.sh | sh`.".into(),
        other => format!("{} binary not found on PATH. Install {}, then re-run 'atlas setup {}'.",
            other, hz.display, other),
    })
}
fn hermes_model_block(text: &str) -> Option<Vec<String>> {
    // HermesAdapter.config_state: top-level `model:` block only.
    let lines: Vec<&str> = text.lines().collect();
    let start = lines.iter().position(|ln| {
        let t = ln.trim_end();
        t == "model:" || (t.starts_with("model:")
            && t[6..].trim_start().starts_with('#'))
    })?;
    let mut end = lines.len();
    for (j, ln) in lines.iter().enumerate().skip(start + 1) {
        if !ln.is_empty() && !ln.starts_with([' ', '\t', '#']) {
            end = j;
            break;
        }
    }
    Some(lines[start + 1..end].iter().map(|s| s.to_string()).collect())
}
fn hermes_routing_fields(cfg: &Path) -> (String, String) {
    let mut provider = String::new();
    let mut model = String::new();
    if let Ok(text) = std::fs::read_to_string(cfg) {
        if let Some(block) = hermes_model_block(&text) {
            for ln in &block {
                let l = ln.trim();
                if let Some(rest) = l.strip_prefix("provider:") {
                    provider = rest.trim().to_string();
                }
                for key in ["default:", "model:"] {
                    if let Some(rest) = l.strip_prefix(key) {
                        if model.is_empty() { model = rest.trim().to_string(); }
                    }
                }
            }
        }
    }
    (provider, model)
}
fn harness_status(app: &App, hz: &Harness, deep: bool) -> Value {
    let mut out = json!({
        "name": hz.name, "display": hz.display, "verify_cmd": hz.verify_cmd,
        "installed": false, "configured": false, "active": false,
        "detected": "", "config_path": "", "detail": "", "error": "",
        "binary": "", "runnable": false,
    });
    let (installed, msg) = harness_detect(app, hz);
    out["installed"] = json!(installed);
    out["detected"] = json!(msg);
    if let Some(bin) = binary_path(hz.exe) {
        out["binary"] = json!(bin.to_string_lossy());
        out["runnable"] = json!(true);
    }
    let cfg = harness_config_path(hz.name);
    out["config_path"] = json!(cfg.to_string_lossy());
    if !installed {
        out["detail"] = json!("not detected");
        return out;
    }
    let expected = if hz.name == "claude" { atlas_base_url(app) }
        else { format!("{}/v1", atlas_base_url(app)) };
    let (endpoint, warnings) = harness_endpoint(app, hz.name);
    let points = !endpoint.is_empty() && same_base(&endpoint, &expected);
    out["routing"] = json!({
        "points_at_proxy": points, "endpoint": endpoint, "expected": expected,
        "warnings": warnings, "exists": cfg.is_file(), "path": cfg.to_string_lossy(),
    });
    out["configured"] = json!(points);
    out["detail"] = json!(if points { "routed to Atlas".to_string() }
        else if !endpoint.is_empty() { format!("points at {}, not Atlas", endpoint) }
        else { "1 file(s) to change".to_string() });
    out["verify_hint"] = json!(harness_verify_hint(hz.name));
    if hz.name == "hermes" {
        let (provider, model) = hermes_routing_fields(&cfg);
        out["routing"]["provider"] = json!(provider);
        out["routing"]["model"] = json!(model);
    }
    if deep {
        // Adapter verify(): live probe first, static config check as
        // fallback (harness/*.py _probe_verify/_verify_static parity).
        let (ok, msg) = harness_verify_native(app, hz.name);
        out["active"] = json!(ok);
        out["verify_detail"] = json!(msg);
    }
    out
}

/// Native harness verify (adapters' verify() parity): probe command
/// first where the adapter has one, else the static config check.
/// Returns (ok, message) exactly as harness_service.verify shapes it.
pub(crate) fn harness_verify_native(app: &App, name: &str) -> (bool, String) {
    let Some(hz) = HARNESSES.iter().find(|x| x.name == name) else {
        return (false, format!("verification error: unknown harness '{name}'"));
    };
    let bin = binary_path(hz.exe).map(|p| p.to_string_lossy().into_owned());
    let base = atlas_base_url(app);
    let openai_base = format!("{base}/v1");
    let probe = |argv: &[&str], timeout_s: u64| -> Option<String> {
        let (rc, out, errb, _) = run_cmd(argv, None, timeout_s, 1_000_000);
        let _ = rc;
        let text = format!("{}{}", String::from_utf8_lossy(&out),
                           String::from_utf8_lossy(&errb));
        if text.trim().is_empty() { None } else { Some(text) }
    };
    // Live probes (only a positive probe short-circuits, as in Python).
    if let Some(bin) = &bin {
        match name {
            "claude" => {
                if let Some(out) = probe(&[bin, "auth", "status", "--text"], 20) {
                    if out.contains(&base) {
                        return (true, "claude auth status shows the Atlas base URL".into());
                    }
                }
            }
            "codex" => {
                // CodexAdapter.verify is probe-only (no static fallback).
                return match probe(&[bin, "doctor"], 20) {
                    Some(out) => {
                        let lower = out.to_lowercase();
                        if lower.contains("could not be loaded")
                            || lower.contains("invalid data") {
                            (false, "config failed to load — run `codex doctor`".into())
                        } else if out.contains("atlas") && lower.contains("responses") {
                            (true, "doctor shows the atlas provider + responses wire api".into())
                        } else {
                            (false, "run `codex doctor` to confirm routing".into())
                        }
                    }
                    None => (false, "run `codex doctor` to confirm routing".into()),
                };
            }
            "hermes" => {
                if let Some(out) = probe(&[bin, "config", "get", "model", "--json"], 60) {
                    if out.contains(&openai_base) && out.contains("custom") {
                        return (true, "hermes resolves provider=custom + Atlas base_url".into());
                    }
                }
            }
            "pi" => {
                let (rc, out, errb, _) = run_cmd(
                    &[bin, "--offline", "--list-models", "atlas"], None, 30, 1_000_000);
                let text = format!("{}{}", String::from_utf8_lossy(&out),
                                   String::from_utf8_lossy(&errb));
                if rc == 0 && text.contains("atlas") {
                    return (true, "pi lists the atlas/atlas model".into());
                }
            }
            _ => {}
        }
    } else if name == "codex" {
        return (false, "codex not on PATH; run `codex doctor` manually".into());
    }
    // Static checks.
    let cfg = harness_config_path(name);
    match name {
        "claude" => {
            let text = match std::fs::read_to_string(&cfg) {
                Ok(t) => t,
                Err(e) => return (false, format!("could not read settings.json: {e}")),
            };
            let v: Value = serde_json::from_str(&text).unwrap_or(json!({}));
            if s(&v["env"]["ANTHROPIC_BASE_URL"]) == base
                && s(&v["env"]["ANTHROPIC_AUTH_TOKEN"]) == "atlas-local-dummy" {
                (true, "settings.json has the Atlas base URL + token".into())
            } else {
                (false, "settings.json does not contain the Atlas values".into())
            }
        }
        "hermes" => {
            let text = match std::fs::read_to_string(&cfg) {
                Ok(t) => t,
                Err(e) => return (false, format!("could not read config.yaml: {e}")),
            };
            if text.contains(&openai_base) && text.contains("provider: custom")
                && text.contains("api_key: atlas") {
                (true, "config.yaml has Atlas base_url + literal key".into())
            } else {
                (false, "config.yaml does not contain the Atlas values".into())
            }
        }
        "opencode" => {
            let (endpoint, _) = harness_endpoint(app, name);
            if !endpoint.is_empty() && same_base(&endpoint, &openai_base) {
                (true, format!("opencode.json provider.atlas → {endpoint}"))
            } else {
                (false, "opencode.json does not point provider.atlas at Atlas".into())
            }
        }
        "pi" => {
            let (endpoint, warnings) = harness_endpoint(app, name);
            if !endpoint.is_empty() && same_base(&endpoint, &openai_base) {
                (true, "models.json providers.atlas points at the Atlas proxy".into())
            } else if !warnings.is_empty() {
                (false, warnings.join("; "))
            } else {
                (false, "models.json not routed to Atlas".into())
            }
        }
        _ => (false, "no static verification available".into()),
    }
}
async fn harness_list(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    let q = qmap(&uri);
    let deep = qbool(&q, "deep", false);
    guard!(&app, &h, ci, if deep { "harness_deep" } else { "harness" }, if deep { 10 } else { 300 });
    let items: Vec<Value> = HARNESSES.iter().map(|hz| harness_status(&app, hz, deep)).collect();
    let live = live_summary(&app);
    jresp(json!({
        "harnesses": items,
        "proxy": {
            "reachable": live["reachable"], "stale": live["stale"],
            "running": runtime_status(&app)["running"],
            "status": if s(&live["proxy"]["status"]).is_empty() { "unreachable".into() } else { s(&live["proxy"]["status"]) },
            "listen": s(&live["proxy"]["listen"]),
        },
        "deep": deep, "stale": false, "checked_at": now(),
        "summary": {
            "total": items.len(),
            "installed": items.iter().filter(|i| i["installed"].as_bool().unwrap_or(false)).count(),
            "configured": items.iter().filter(|i| i["configured"].as_bool().unwrap_or(false)).count(),
            "active": items.iter().filter(|i| i["active"].as_bool().unwrap_or(false)).count(),
        },
    }))
}
async fn harness_plan(State(app): State<App>, AxPath(harness): AxPath<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "harness_plan", 20);
    let Some(hz) = HARNESSES.iter().find(|x| x.name == harness) else {
        return err(404, "Unknown harness");
    };
    let (mut installed, mut msg) = harness_detect(&app, hz);
    if installed && binary_path(hz.exe).is_none() {
        installed = false;
        msg = format!("config present but no {} binary found — setup will install it", hz.display);
    }
    if !installed {
        return jresp(json!({"ok": false, "installed": false, "detected": msg,
                            "changes": [], "summary": ["not detected"]}));
    }
    let cfg = harness_config_path(hz.name);
    let expected = if hz.name == "claude" { atlas_base_url(&app) }
        else { format!("{}/v1", atlas_base_url(&app)) };
    let (endpoint, _) = harness_endpoint(&app, hz.name);
    let already = !endpoint.is_empty() && same_base(&endpoint, &expected);
    // TODO(parity): exact per-adapter inspect_and_plan change list/summary.
    let changes = if already { vec![] } else {
        vec![json!({"path": cfg.to_string_lossy(),
                    "action": if cfg.is_file() { "edit" } else { "create" }})]
    };
    jresp(json!({
        "ok": true, "installed": true, "detected": msg,
        "changes": changes,
        "summary": if already { vec!["already configured".to_string()] }
                   else { vec![format!("edit {}", cfg.display())] },
        "verify_hint": harness_verify_hint(hz.name), "already": already,
    }))
}
async fn harness_install_state(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "harness_install", 120);
    // The apply slot lives in phase5 (same process now).
    jresp(crate::phase5::harness_state_json())
}

// ---------- keys routes ----------
fn resolve_key_provider(app: &App, provider: &str) -> Result<&'static Prov, Response> {
    if provider.trim().is_empty() {
        let active = active_provider(app);
        return Ok(prov(&active).unwrap());
    }
    let name = normalize_provider(provider);
    match prov(&name) {
        Some(p) if p.name != "local" => Ok(p),
        _ => Err(err(400, &format!("Unknown provider: {:?}", provider))),
    }
}
async fn keys_list(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "keys", 120);
    let q = qmap(&uri);
    let provider_q = q.get("provider").cloned().unwrap_or_default();
    let p = match resolve_key_provider(&app, &provider_q) { Ok(p) => p, Err(r) => return r };
    let active = active_provider(&app);
    let live_map = if p.name == active { live_by_index(&app) } else { HashMap::new() };
    let live_summary_obj = if p.name == active {
        key_health(&app).and_then(|kh| if kh["summary"].is_object() { Some(kh["summary"].clone()) } else { None })
    } else { None };
    let keys = list_keys(&app, p, &live_map);
    let total = keys.len();
    let needle = q.get("q").cloned().unwrap_or_default().trim().to_lowercase();
    let mut matched: Vec<Value> = keys.clone();
    if !needle.is_empty() {
        let pool_q = if let Some(rest) = needle.strip_prefix("pool:") { rest.to_string() }
            else if let Some(rest) = needle.strip_prefix('#') { rest.to_string() }
            else { String::new() };
        matched.retain(|k| {
            if !pool_q.is_empty() && pool_q.chars().all(|c| c.is_ascii_digit()) {
                return k["pool_index"].as_i64() == pool_q.parse::<i64>().ok();
            }
            s(&k["masked"]).to_lowercase().contains(&needle)
                || s(&k["fingerprint"]).to_lowercase().contains(&needle)
                || needle == inum(&k["index"]).to_string()
        });
    }
    match q.get("state").map(|s| s.trim().to_lowercase()).as_deref() {
        Some("healthy") => matched.retain(|k| s(&k["state"]).starts_with("HEALTHY")),
        Some("cooling") => matched.retain(|k| s(&k["state"]) == "COOLING"),
        Some("suspended") => matched.retain(|k| s(&k["state"]) == "SUSPENDED"),
        Some("disabled") => matched.retain(|k| !k["enabled"].as_bool().unwrap_or(false)),
        _ => {}
    }
    let mut limit = qi64(&q, "limit", 400);
    if limit <= 0 { limit = 400; }
    limit = limit.min(2000);
    let offset = qi64(&q, "offset", 0).max(0) as usize;
    let window: Vec<Value> = matched.iter().skip(offset).take(limit as usize).cloned().collect();
    let providers: Vec<Value> = PROVIDERS.iter().filter(|x| x.name != "local").map(|x| {
        let counts = configured_counts(&app, x);
        json!({"key": x.name, "label": x.label, "description": x.desc,
               "tier": x.tier, "category": x.cat, "requires_key": x.requires,
               "key_prefix": x.prefix, "active": x.name == active,
               "total": counts["total"], "enabled": counts["enabled"],
               "disabled": counts["disabled"]})
    }).collect();
    jresp(json!({
        "provider": p.name,
        "active_provider": active,
        "providers": providers,
        "keys": window,
        "summary": live_summary_obj.clone().unwrap_or(json!({})),
        "proxy_reachable": p.name == active && key_health(&app).is_some(),
        "pool": {
            "total": total,
            "enabled": keys.iter().filter(|k| k["enabled"].as_bool().unwrap_or(false)).count(),
            "disabled": keys.iter().filter(|k| !k["enabled"].as_bool().unwrap_or(false)).count(),
        },
        "page": {"limit": limit, "offset": offset, "returned": window.len(),
                 "matched": matched.len()},
    }))
}
async fn keys_utilisation(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "keys", 60);
    jresp(json!({"keys": key_utilisation(&app, 15)}))
}

// ---------- security ----------
fn audit_chain_detail(app: &App) -> Value {
    let mut detail = json!({"ok": false, "broken_at": 0, "state": "broken",
        "verified_from": Value::Null, "legacy_until": Value::Null,
        "unkeyed_count": 0, "rows": 0});
    let key = penv("DASHBOARD_AUDIT_HMAC_KEY").unwrap_or_default();
    if key.is_empty() {
        detail["state"] = json!("unconfigured");
        return detail;
    }
    let anchor_path = app.cfg.data.join("audit_anchor.json");
    let anchor: Value = if !anchor_path.exists() { json!({}) }
        else {
            match read_json(&anchor_path) {
                Some(v) if v.is_object() && v.get("last_id").is_some() && v.get("last_hmac").is_some() => v,
                _ => json!({"_invalid": true}),
            }
        };
    let rows = rows_json(&app.cfg,
        "SELECT id,ts,event,actor,ip,detail,hmac FROM audit_log ORDER BY id");
    detail["rows"] = json!(rows.len());
    let unkeyed = rows.iter().filter(|r| s(&r["hmac"]).is_empty()).count();
    detail["unkeyed_count"] = json!(unkeyed);
    let mut genesis_prev = String::new();
    if !rows.is_empty() && !anchor["_invalid"].as_bool().unwrap_or(false) {
        if let (Some(ck_id), Some(ck_hmac)) = (anchor["prune_checkpoint_id"].as_i64(),
                                               anchor["prune_checkpoint_hmac"].as_str()) {
            if ck_id > 0 && ck_id < inum(&rows[0]["id"]) {
                genesis_prev = ck_hmac.to_string();
            }
        }
    }
    let first_bad = |segment: &[Value], prev_start: &str| -> Option<i64> {
        let mut prev = prev_start.to_string();
        for row in segment {
            let msg = format!("{}{}{}{}{}{}", prev, inum(&row["ts"]), s(&row["event"]),
                s(&row["actor"]), s(&row["ip"]), s(&row["detail"]));
            let expected = hmac_sha256_hex(key.as_bytes(), msg.as_bytes());
            if expected != s(&row["hmac"]) { return Some(inum(&row["id"])); }
            prev = s(&row["hmac"]);
        }
        None
    };
    let anchor_verdict = |rows: &[Value]| -> Option<&'static str> {
        if anchor["_invalid"].as_bool().unwrap_or(false) { return Some("anchor_invalid"); }
        if !anchor["last_id"].is_null() && !anchor["last_hmac"].is_null() {
            // Anchor at the head, or at a genuine earlier row (the Rust
            // audit writer does not advance the anchor on insert), is
            // not a break. An anchor past the head (truncation) or one
            // whose HMAC matches no such row still is.
            let aid = inum(&anchor["last_id"]);
            let ah = s(&anchor["last_hmac"]);
            match rows.iter().find(|r| inum(&r["id"]) == aid) {
                Some(r) if s(&r["hmac"]) == ah => {}
                _ => return Some("broken"),
            }
        }
        None
    };
    if unkeyed == 0 {
        if let Some(bad) = first_bad(&rows, &genesis_prev) {
            detail["broken_at"] = json!(bad);
            detail["state"] = json!("broken");
            return detail;
        }
        if let Some(verdict) = anchor_verdict(&rows) {
            detail["broken_at"] = json!(rows.last().map(|r| inum(&r["id"])).unwrap_or(0));
            detail["state"] = json!(verdict);
            return detail;
        }
        detail["ok"] = json!(true);
        detail["state"] = json!("ok");
        detail["verified_from"] = rows.first().map(|r| json!(inum(&r["id"]))).unwrap_or(Value::Null);
        return detail;
    }
    // sealed runs
    let mut runs: Vec<(usize, usize)> = Vec::new();
    let mut i = 0;
    while i < rows.len() {
        if s(&rows[i]["hmac"]).is_empty() { i += 1; continue; }
        let start = i;
        while i < rows.len() && !s(&rows[i]["hmac"]).is_empty() { i += 1; }
        runs.push((start, i));
    }
    let first_unkeyed = rows.iter().find(|r| s(&r["hmac"]).is_empty())
        .map(|r| inum(&r["id"])).unwrap_or(0);
    if runs.is_empty() {
        detail["broken_at"] = json!(first_unkeyed);
        detail["state"] = json!(anchor_verdict(&rows).unwrap_or("legacy_unkeyed"));
        detail["legacy_until"] = rows.last().map(|r| json!(inum(&r["id"]))).unwrap_or(Value::Null);
        return detail;
    }
    let (start_i, end_i) = runs[runs.len() - 1];
    let prev = if start_i == 0 { genesis_prev.as_str() } else { "" };
    if let Some(bad) = first_bad(&rows[start_i..end_i], prev) {
        detail["broken_at"] = json!(bad);
        detail["state"] = json!("broken");
        detail["legacy_until"] = json!(first_unkeyed - 1);
        return detail;
    }
    if let Some(verdict) = anchor_verdict(&rows) {
        detail["broken_at"] = json!(rows.last().map(|r| inum(&r["id"])).unwrap_or(0));
        detail["state"] = json!(verdict);
        detail["verified_from"] = json!(inum(&rows[start_i]["id"]));
        detail["legacy_until"] = if start_i > 0 { json!(inum(&rows[start_i - 1]["id"])) } else { Value::Null };
        return detail;
    }
    detail["broken_at"] = json!(first_unkeyed);
    detail["state"] = json!("legacy_unkeyed");
    detail["verified_from"] = json!(inum(&rows[start_i]["id"]));
    detail["legacy_until"] = if end_i < rows.len() {
        json!(inum(&rows[rows.len() - 1]["id"]))
    } else if start_i > 0 {
        json!(inum(&rows[start_i - 1]["id"]))
    } else { Value::Null };
    detail
}
async fn security_overview(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "security", 30);
    let chain = audit_chain_detail(&app);
    let sessions: Vec<Value> = rows_json(&app.cfg,
        "SELECT id,created_at,last_seen,expires_at,ip,user_agent,revoked \
         FROM sessions ORDER BY last_seen DESC LIMIT 50")
        .into_iter().map(|mut r| {
            let id = s(&r["id"]);
            r["id"] = json!(id.chars().take(8).collect::<String>());
            r
        }).collect();
    let sid = cookies(&h).get("atlas_session").cloned().unwrap_or_default();
    let current = if sid.is_empty() { String::new() }
        else { hash_token(&sid)[..8].to_string() };
    let ok = chain["ok"].as_bool().unwrap_or(false);
    jresp(json!({
        "sessions": sessions,
        "audit": recent_audit(&app, 60),
        "current": current,
        "audit_chain_ok": ok,
        "audit_chain_state": chain["state"],
        "audit_chain_broken_at": if !ok && s(&chain["state"]) == "broken" {
            chain["broken_at"].clone() } else { Value::Null },
        "audit_chain_verified_from": chain["verified_from"],
        "audit_chain_legacy_until": chain["legacy_until"],
        "audit_chain_unkeyed_count": chain["unkeyed_count"],
    }))
}
async fn security_audit_verify(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "security", 10);
    let chain = audit_chain_detail(&app);
    let ok = chain["ok"].as_bool().unwrap_or(false);
    jresp(json!({
        "ok": ok, "state": chain["state"],
        "broken_at": if !ok && s(&chain["state"]) == "broken" {
            chain["broken_at"].clone() } else { Value::Null },
        "verified_from": chain["verified_from"],
        "legacy_until": chain["legacy_until"],
        "unkeyed_count": chain["unkeyed_count"],
        "rows": chain["rows"],
    }))
}

// ---------- chat read ----------
async fn chat_commands(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "commands", 120);
    let mut agents = vec![json!({"name": "atlas", "display": "Atlas"})];
    for hz in HARNESSES {
        let installed = which(hz.exe).is_some()
            || Path::new(&home_dir()).join(".local/bin").join(hz.exe).exists();
        if installed {
            agents.push(json!({"name": hz.name, "display": hz.display}));
        }
    }
    // skills: dirs with SKILL.md up to 2 levels under ~/.hermes/skills
    let mut skills: Vec<String> = Vec::new();
    fn walk_skills(dir: &Path, depth: usize, out: &mut Vec<String>) {
        if dir.join("SKILL.md").is_file() {
            if let Some(name) = dir.file_name() {
                out.push(name.to_string_lossy().into_owned());
            }
        }
        if depth >= 2 { return; }
        if let Ok(entries) = std::fs::read_dir(dir) {
            for e in entries.flatten() {
                if e.file_type().map(|t| t.is_dir()).unwrap_or(false) {
                    walk_skills(&e.path(), depth + 1, out);
                }
            }
        }
    }
    walk_skills(&Path::new(&home_dir()).join(".hermes/skills"), 0, &mut skills);
    skills.sort();
    skills.dedup();
    let mut plugins: Vec<String> = Vec::new();
    if let Ok(entries) = std::fs::read_dir(Path::new(&home_dir()).join(".hermes/plugins")) {
        for e in entries.flatten() {
            if e.file_type().map(|t| t.is_dir()).unwrap_or(false) {
                plugins.push(e.file_name().to_string_lossy().into_owned());
            }
        }
    }
    plugins.sort();
    jresp(json!({"agents": agents, "skills": skills, "plugins": plugins}))
}
async fn chat_capabilities(State(app): State<App>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "capabilities", 120);
    jresp(json!({
        "voice": {
            "browser_speech": true,
            "server_transcription": false,
            "reason": "No server transcriber is installed (no whisper, no proxy audio endpoint), so dictation needs a browser with Web Speech recognition (Chrome/Edge) on a secure context (https or localhost).",
        },
        "image": {
            "claude": "native base64 image block (stream-json input)",
            "codex": "native localImage input (app-server); -i on exec fallback",
            "hermes": "native ACP image block (promptCapabilities.image)",
            "opencode": "native file attachment (-f)",
            "pi": "saved file named in the prompt (Pi opens it with its read tool)",
        },
        "video": {
            "ffmpeg": which("ffmpeg").is_some(),
            "claude": "extracted frames as images",
            "codex": "extracted frames as images",
            "hermes": "extracted frames as images",
            "opencode": "extracted frames as images",
            "pi": "extracted frames named in the prompt",
        },
        "limits": {
            "max_image_bytes": 8 * 1024 * 1024,
            "max_video_bytes": 25 * 1024 * 1024,
            "max_per_message": 4,
        },
    }))
}
fn session_permission_mode(app: &App, raw: &str) -> String {
    let mut mode = raw.trim().to_lowercase();
    mode = match mode.as_str() {
        "workspace" | "readonly" | "manual" => "ask".into(),
        "auto" => "approve_for_me".into(),
        other => other.to_string(),
    };
    if ["ask", "approve_for_me", "full"].contains(&mode.as_str()) { return mode; }
    // global default from chat_setting
    let rows = rows_json(&app.cfg,
        "SELECT value FROM chat_setting WHERE key='chat_permission_mode'");
    if let Some(r) = rows.first() {
        let mut g = s(&r["value"]).trim().to_lowercase();
        g = match g.as_str() {
            "workspace" | "readonly" | "manual" => "ask".into(),
            "auto" => "approve_for_me".into(),
            other => other.to_string(),
        };
        if ["ask", "approve_for_me", "full"].contains(&g.as_str()) { return g; }
    }
    "approve_for_me".into()
}
async fn chat_search(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "chat_search", 60);
    let q = qmap(&uri);
    let query = q.get("q").cloned().unwrap_or_default();
    let agent = q.get("agent").cloned().unwrap_or_default();
    if !agent.is_empty()
        && !["atlas","claude","codex","hermes","opencode","pi"].contains(&agent.as_str()) {
        return err(400, &format!("unknown agent {:?}", agent));
    }
    let owner = owner_of(&app);
    let trimmed: String = query.trim().chars().take(200).collect();
    let mut results: Vec<Value> = Vec::new();
    if trimmed.chars().count() >= 2 && !owner.is_empty() {
        let limit = qi64(&q, "limit", 30).clamp(1, 50);
        let pat = format!("%{}%", trimmed.replace('\\', "\\\\")
            .replace('%', "\\%").replace('_', "\\_"));
        let owner_esc = owner.replace('\'', "''");
        let pat_esc = pat.replace('\'', "''");
        let agent_clause = if agent.is_empty() { String::new() }
            else { format!(" AND s.agent='{}'", agent.replace('\'', "''")) };
        let sql = format!(
            "SELECT s.*, COALESCE((SELECT MAX(ts) FROM chat_message m \
             WHERE m.session_id=s.id), s.updated_at) AS activity_at \
             FROM chat_session s WHERE (s.owner='{o}' OR s.owner='') \
             AND (s.agent_ref!='' OR EXISTS (SELECT 1 FROM chat_message m \
             WHERE m.session_id=s.id)) \
             AND (LOWER(s.title) LIKE LOWER('{p}') ESCAPE '\\' OR EXISTS (\
             SELECT 1 FROM chat_message m WHERE m.session_id=s.id \
             AND LOWER(m.content) LIKE LOWER('{p}') ESCAPE '\\')){a} \
             ORDER BY activity_at DESC LIMIT {limit}",
            o = owner_esc, p = pat_esc, a = agent_clause, limit = limit);
        for mut row in rows_json(&app.cfg, &sql) {
            if let Some(obj) = row.as_object_mut() { obj.remove("owner"); }
            row["permission_mode"] = json!(session_permission_mode(&app, &s(&row["permission_mode"])));
            let title_hit = s(&row["title"]).to_lowercase().contains(&trimmed.to_lowercase());
            row["match"] = json!(if title_hit { "title" } else { "content" });
            row["snippet"] = json!("");
            let sid_esc = s(&row["id"]).replace('\'', "''");
            let hits = rows_json(&app.cfg, &format!(
                "SELECT role,content FROM chat_message WHERE session_id='{}' \
                 AND LOWER(content) LIKE LOWER('{}') ESCAPE '\\' ORDER BY ts ASC LIMIT 1",
                sid_esc, pat_esc));
            if let Some(hit) = hits.first() {
                let content = s(&hit["content"]);
                if let Some(at) = content.to_lowercase().find(&trimmed.to_lowercase()) {
                    let lo = at.saturating_sub(60);
                    let hi = (at + trimmed.len() + 80).min(content.len());
                    // snap to char boundaries
                    let mut lo = lo; while lo > 0 && !content.is_char_boundary(lo) { lo -= 1; }
                    let mut hi = hi; while hi < content.len() && !content.is_char_boundary(hi) { hi += 1; }
                    let snippet = content[lo..hi].split_whitespace().collect::<Vec<_>>().join(" ");
                    row["snippet"] = json!(format!("{}{}{}",
                        if lo > 0 { "…" } else { "" }, snippet,
                        if hi < content.len() { "…" } else { "" }));
                    row["match"] = json!(if title_hit { "title+content" } else { "content" });
                }
            }
            results.push(row);
        }
    }
    jresp(json!({"results": results, "query": trimmed}))
}
async fn chat_session_usage(State(app): State<App>, AxPath(sid): AxPath<String>, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "session_usage", 120);
    let owner = owner_of(&app);
    let sid_esc = sid.replace('\'', "''");
    let owner_esc = owner.replace('\'', "''");
    let found = sid.len() <= 256 && !rows_json(&app.cfg, &format!(
        "SELECT id FROM chat_session WHERE id='{}' AND (owner='{}' OR owner='')",
        sid_esc, owner_esc)).is_empty();
    if !found { return err(404, "unknown session"); }
    let mut out = json!({"input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_creation_tokens": 0,
        "cost_usd": Value::Null, "turns": 0, "has_usage": false});
    for r in rows_json(&app.cfg, &format!(
        "SELECT meta FROM chat_event WHERE session_id='{}' AND kind='done' \
         AND meta!='' ORDER BY seq ASC LIMIT 5000", sid_esc)) {
        let Ok(payload) = serde_json::from_str::<Value>(&s(&r["meta"])) else { continue };
        let usage = &payload["usage"];
        if !usage.is_object() { continue; }
        let mut counted = false;
        for k in ["input_tokens","output_tokens","cache_read_tokens","cache_creation_tokens"] {
            let v = fnum(&usage[k]);
            if v > 0.0 { out[k] = json!(inum(&out[k]) + v as i64); counted = true; }
        }
        let cost = fnum(&payload["cost_usd"]);
        if cost > 0.0 { out["cost_usd"] = json!(fnum(&out["cost_usd"]) + cost); counted = true; }
        if counted {
            out["turns"] = json!(inum(&out["turns"]) + 1);
            out["has_usage"] = json!(true);
        }
    }
    jresp(json!({"usage": out}))
}
async fn chat_native_models(State(app): State<App>, uri: Uri, h: HeaderMap, ci: ConnectInfo<SocketAddr>) -> Response {
    guard!(&app, &h, ci, "native_models", 60);
    let q = qmap(&uri);
    let agent = q.get("agent").cloned().unwrap_or_default().to_lowercase();
    if agent != "opencode" {
        return jresp(json!({"agent": agent, "lane": "", "models": [],
                            "source": "none", "connected": true, "connect_hint": ""}));
    }
    static CACHE: OnceLock<Mutex<Option<(f64, Value)>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(None));
    {
        let g = cache.lock().unwrap();
        if let Some((at, v)) = &*g {
            if mono() - at < 6.0 * 3600.0 { return jresp(v.clone()); }
        }
    }
    const SEED: &[(&str, &str, &str)] = &[
        ("big-pickle","Big Pickle","May be retained and used to improve the model."),
        ("claude-ember-1.1-free","Muse Ember 1.1 Free","Not trained on; kept 30 days; region-limited."),
        ("tidepool-alpha-free","Tidepool Alpha Free","May be retained and used to improve the model."),
        ("iceman-free","Iceman Free","May be retained and used to improve the model."),
        ("deepseek-v4.1-flash-1214-free","DeepSeek V4.1 Flash 1214 Free","Zero retention, no training."),
        ("flint-1.1-free","Flint 1.1 Free","May be used to improve the model; kept 30 days."),
        ("hy4.1-flash-free","Hy4.1 flash Free","Zero retention, no training."),
        ("mimo-v2.6-flash-free","MiMo-V2.6-Flash Free",""),
        ("nemotron-3.5-lightning-free","Nemotron 3.5 Lightning Free","NVIDIA free-tier endpoint — rate limits may apply; prompts may be logged."),
        ("nemotron-3.5-super-vl-free","Nemotron 3.5 Super VL Free","NVIDIA free-tier endpoint — rate limits may apply; prompts may be logged."),
    ];
    let entry = |mid: &str, name: &str, note: &str, context: String| json!({
        "id": mid, "lane": format!("native:opencode/{}", mid), "name": name,
        "note": note, "badges": ["native free", "no account", "limited time"],
        "context": context,
    });
    let mut models: Vec<Value> = Vec::new();
    let mut source = "seed";
    if let Ok(v) = curl_json("https://models.dev/api.json", &[], 8) {
        if let Some(obj) = v["opencode"]["models"].as_object() {
            for (mid, m) in obj {
                if !m.is_object() { continue; }
                let cost = &m["cost"];
                if fnum(&cost["input"]) != 0.0 || fnum(&cost["output"]) != 0.0 { continue; }
                if s(&m["status"]) == "deprecated" { continue; }
                if mid.to_lowercase().contains("jev") { continue; }
                let output: Vec<String> = m["modalities"]["output"].as_array()
                    .map(|a| a.iter().map(|x| s(x)).collect())
                    .unwrap_or_else(|| vec!["text".into()]);
                if !output.iter().any(|x| x == "text") { continue; }
                let ctx = inum(&m["limit"]["context"]);
                let note = SEED.iter().find(|(id, _, _)| id == mid)
                    .map(|(_, _, n)| *n).unwrap_or("");
                let mname = if s(&m["name"]).is_empty() { mid.to_string() } else { s(&m["name"]) };
                models.push(entry(mid, &mname, note,
                    if ctx > 0 { format!("{}K", ctx / 1000) } else { String::new() }));
            }
        }
        if !models.is_empty() { source = "live"; }
    }
    if models.is_empty() {
        models = SEED.iter().map(|(mid, name, note)| entry(mid, name, note, String::new())).collect();
        source = "seed";
    }
    let result = json!({
        "agent": agent, "lane": "OpenCode free — native, this agent only",
        "models": models, "source": source, "connected": true, "connect_hint": "",
    });
    *cache.lock().unwrap() = Some((mono(), result.clone()));
    jresp(result)
}

pub(crate) fn routes() -> Router<App> {
    Router::new()
        .route("/api/analytics", get(analytics))
        .route("/api/analytics/series", get(analytics_series_route))
        .route("/api/analytics/models", get(analytics_models))
        .route("/api/analytics/keys", get(analytics_keys))
        .route("/api/analytics/harness-usage", get(analytics_harness))
        .route("/api/config", get(config_get))
        .route("/api/config/env", get(config_env))
        .route("/api/models/providers", get(models_providers))
        .route("/api/models/catalogue", get(models_catalogue))
        .route("/api/models/local", get(models_local))
        .route("/api/models/local/hardware", get(local_hardware))
        .route("/api/models/local/catalogue", get(local_catalogue))
        .route("/api/models/local/installed", get(local_installed))
        .route("/api/overview", get(overview))
        .route("/api/system/status", get(system_status))
        .route("/api/system/diagnostics", get(system_diagnostics))
        .route("/api/system/updates", get(system_updates))
        .route("/api/system/backups", get(system_backups))
        .route("/api/system/doctor", get(system_doctor))
        .route("/api/system/update", get(system_update))
        .route("/api/live", get(live))
        .route("/api/live/errors", get(live_errors))
        .route("/api/logs", get(logs))
        .route("/api/git/repos", get(git_repos))
        .route("/api/git/repos/search", get(git_repos_search))
        .route("/api/git/status", get(git_status))
        .route("/api/git/log", get(git_log))
        .route("/api/git/diff", get(git_diff))
        .route("/api/harness", get(harness_list))
        .route("/api/harness/{harness}/plan", get(harness_plan))
        .route("/api/harness/install/state", get(harness_install_state))
        .route("/api/keys", get(keys_list))
        .route("/api/keys/utilisation", get(keys_utilisation))
        .route("/api/security", get(security_overview))
        .route("/api/security/audit/verify", get(security_audit_verify))
        .route("/api/chat/folders/search", get(folders_search))
        .route("/api/chat/commands", get(chat_commands))
        .route("/api/chat/capabilities", get(chat_capabilities))
        .route("/api/chat/search", get(chat_search))
        .route("/api/chat/native-models", get(chat_native_models))
        .route("/api/chat/sessions/{sid}/usage", get(chat_session_usage))
}

#[cfg(test)]
mod provider_regroup_tests {
    use super::*;

    #[test]
    fn inferaft_and_dahl_are_paid_credits_lanes() {
        for name in ["inferaft", "dahl"] {
            let p = prov(name).unwrap();
            assert_eq!((p.cat, p.tier, p.behavior), ("paid", "paid", "paid"), "{name}");
            assert!(p.requires);
        }
        let inf = prov("inferaft").unwrap();
        assert_eq!(inf.prefix, "rl_");
        assert_eq!(inf.key_rel, "inferaft_data/keys.txt");
        assert_eq!(inf.base_url, "https://inferaft.com/v1");
        assert_eq!(inf.def_model, "deepseek-v4.1-flash");
        assert!(inf.menu_desc.contains("Credits / plan required"));
        assert!(inf.menu_desc.contains("2026-12-30"));
        let dahl = prov("dahl").unwrap();
        assert_eq!(dahl.prefix, "dahl_");
        assert_eq!(dahl.key_rel, "dahl_data/keys.txt");
        assert_eq!(dahl.base_url, "https://inference.dahl.global/v1");
        assert_eq!(dahl.def_model, "deepseek-ai/DeepSeek-V4-Flash-0731");
        assert!(dahl.menu_desc.contains("Trial credits / prepaid"));
        assert!(dahl.menu_desc.contains("$0.02 per 1M"));
        assert!(dahl.menu_desc.contains("100M one-time signup grant"));
        assert!(dahl.menu_desc.contains("expire after 7 days"));
        // Paid block sits after the free/keyless lanes in picker order.
        let names: Vec<&str> = PROVIDERS.iter().map(|p| p.name).collect();
        let pos = |n: &str| names.iter().position(|x| *x == n).unwrap();
        assert!(pos("groq") < pos("kilo") && pos("kilo") < pos("inferaft"));
        assert!(pos("dahl") < pos("openai") && pos("cohere") < pos("local"));
    }

    #[test]
    fn groq_free_lane_registry_and_catalogue() {
        let p = prov("groq").unwrap();
        assert_eq!((p.cat, p.tier), ("free", "free"));
        assert_eq!(p.prefix, "gsk_");
        assert_eq!(p.key_rel, "groq_data/keys.txt");
        assert_eq!(p.key_env, "ATLAS_GROQ_KEYS_FILE");
        assert_eq!(p.model_env, "ATLAS_GROQ_MODEL");
        assert_eq!(p.base_url, "https://api.groq.com/openai/v1");
        assert_eq!(p.def_model, "openai/gpt-oss-120b");
        assert!(p.menu_desc.contains("console.groq.com/keys"));
        assert!(p.menu_desc.contains("8K TPM"));
        let models = groq_catalogue();
        let ids: Vec<&str> = models.iter().map(|m| m["id"].as_str().unwrap()).collect();
        assert_eq!(ids, ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"]);
        for m in &models {
            assert!(chat_usable(m));
            let ser = serialise_model(m);
            assert_eq!(ser["is_free"], json!(true));
            assert_eq!(ser["paid"], json!(false));
            assert_eq!(ser["tool_calling"], json!(true));
            assert_eq!(m["raw"]["free_limits"]["tpm"], json!(8000));
        }
    }

    #[test]
    fn inferaft_catalogue_is_never_free() {
        let models = inferaft_catalogue();
        assert_eq!(models.len(), 1);
        assert!(models[0]["raw"].get("free_daily_tokens").is_none());
        let ser = serialise_model(&models[0]);
        assert_eq!(ser["is_free"], json!(false));
        assert_eq!(ser["paid"], json!(true));
        assert_eq!(ser["pricing_known"], json!(false));
        // Even a stale zero-priced cache row serialises as paid.
        let stale = json!({"id": "deepseek-v4.1-flash", "provider": "inferaft",
            "pricing": {"prompt": "0", "completion": "0"}, "raw": {}});
        assert_eq!(serialise_model(&stale)["is_free"], json!(false));
        let stale_dahl = json!({"id": "x", "provider": "dahl",
            "pricing": {"prompt": "0", "completion": "0"}, "raw": {}});
        assert_eq!(serialise_model(&stale_dahl)["paid"], json!(true));
    }

    #[test]
    fn dahl_catalogue_rows_are_prepaid_not_free() {
        let row = parse_dahl(&json!({"id": "zai-org/GLM-5.3-Flash"}));
        assert_eq!(row["raw"]["paid"], json!(true));
        assert_eq!(row["pricing"]["prompt"], json!("0.00000002"));
        let ser = serialise_model(&row);
        assert_eq!(ser["is_free"], json!(false));
        assert_eq!(ser["paid"], json!(true));
        assert!(ser["prompt_price"].as_f64().unwrap() > 0.0);
    }
}
