//! Atlas proxy daemon — Rust port of proxy/main.py + proxy/routes.py +
//! proxy/proxy.py + proxy/streaming.py + proxy/responses_api.py.
//!
//! Integration lane: Lane A core (config/auth/routing/keypool/
//! telemetry/errors + axum server) wired to Lane B modules
//! (providers/translation/streaming/responses pure state machines).
//! This file is the coordinator Python's ProxyCore was: it owns HTTP,
//! timers, the free-tier semaphore and key-pool accounting, feeding
//! bytes into Lane B's machines and writing their frames out.
//!
//! Python quirks preserved deliberately (golden-pinned, PARITY.md):
//! - `/v1/responses` ignores `_atlas_route` (stripped upstream by
//!   enforce-default-model) and always applies OpenRouter attribution;
//!   its streaming response carries no `x-request-id`.
//! - 400 repair: 3 total attempts on the native path, so the third
//!   repair field is unreachable and step 2 can resend a body
//!   identical to step 1.
//! - Duplicate-reasoning 400 self-heals once in strip mode and the
//!   rejection is cached per provider/model (thinking/reasoning
//!   strip), exactly like routes.py.
//! - Empty 200/stream retries mutate the body (silent reinforcement,
//!   reasoning controls dropped, then token caps) with backoff; the
//!   key is never penalised for an empty turn.
//! - Dahl capacity fallback only on the unrouted global provider.
//!
//! Intentional removals: the Rust SSE shadow tap (this binary is the
//! thing it shadowed). Prettylog is the feasible subset (see
//! telemetry.rs); payload dumps keep Python's 0700/0600/prune rules.

mod auth;
mod config;
mod errors;
mod keypool;
// Lane B modules carry the full Python surface (dashboard/CLI parity
// shapes included); the proxy binary uses a subset.
#[allow(dead_code)]
mod providers;
#[allow(dead_code)]
mod responses;
mod routing;
#[allow(dead_code)]
mod streaming;
mod telemetry;
#[allow(dead_code)]
mod translation;

use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant};

use axum::body::{Body, Bytes};
use axum::extract::{ConnectInfo, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, Request, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use futures_util::StreamExt;
use serde_json::{json, Value};
use tokio::sync::{mpsc, OwnedSemaphorePermit, Semaphore};

use config::{is_loopback_bind, Config, ProviderConfig};
use errors::ProxyError;
use keypool::{load_keys, CountMode, KeyPool, KeyPoolParams};
use routing::AtlasRoute;
use telemetry::{request_id, Telemetry, Trace};

type PoolFingerprint = Vec<(String, Option<(i64, u64)>)>;

pub struct AppState {
    pub config: RwLock<Config>,
    pub pool: Arc<KeyPool>,
    routed_pools: Mutex<HashMap<String, (PoolFingerprint, Arc<KeyPool>)>>,
    /// Read-held while (config snapshot + key selection) pair up;
    /// write-held by the reload loop during provider flip + pool swap,
    /// mirroring Python's synchronous no-await switch block.
    gate: RwLock<()>,
    pub client: reqwest::Client,
    pub telemetry: Telemetry,
    free_sem: Arc<Semaphore>,
    reasoning_cache: Mutex<translation::ReasoningModeCache>,
}

impl AppState {
    /// proxy.ProxyCore._pool_for_route: cached per-provider pool from
    /// that provider's own key file, fingerprint-invalidated so keys
    /// added/removed on disk are picked up without a restart.
    fn pool_for_route(&self, cfg: &Config, provider: &str) -> Arc<KeyPool> {
        let pcfg = match cfg.provider_config(Some(provider)) {
            Ok(p) => p.clone(),
            Err(_) => {
                return Arc::new(KeyPool::new(vec![], KeyPoolParams::from_config(cfg)));
            }
        };
        let fingerprint: PoolFingerprint = if !pcfg.requires_key {
            vec![("keyless".to_string(), None)]
        } else {
            let mut files = vec![pcfg.key_file.clone()];
            if provider == "openrouter" {
                files.push(cfg.fallback_key_file.clone());
            }
            files
                .into_iter()
                .map(|path| {
                    let stat = std::fs::metadata(&path).ok().and_then(|m| {
                        let mtime = m
                            .modified()
                            .ok()?
                            .duration_since(std::time::UNIX_EPOCH)
                            .ok()?
                            .as_nanos() as i64;
                        Some((mtime, m.len()))
                    });
                    (path, stat)
                })
                .collect()
        };
        let mut cache = self.routed_pools.lock().unwrap();
        if let Some((fp, pool)) = cache.get(provider) {
            if *fp == fingerprint {
                return pool.clone();
            }
        }
        let pool = build_pool(cfg, provider);
        if pcfg.requires_key {
            self.telemetry.info(&format!(
                "routed pool built for {provider} ({} keys from its own key file)",
                pool.stats()["total"]
            ));
        }
        cache.insert(provider.to_string(), (fingerprint, pool.clone()));
        pool
    }
}

/// Pool for a provider: keyless identity, else its own key file
/// (OpenRouter falls back to FALLBACK_KEY_FILE when primary is empty).
fn build_pool(cfg: &Config, provider: &str) -> Arc<KeyPool> {
    let params = KeyPoolParams::from_config(cfg);
    let pcfg = match cfg.provider_config(Some(provider)) {
        Ok(p) => p.clone(),
        Err(_) => return Arc::new(KeyPool::new(vec![], params)),
    };
    if !pcfg.requires_key {
        return Arc::new(KeyPool::keyless(params));
    }
    let mut keys = load_keys(&pcfg.key_file, Some(provider), &cfg.providers);
    if keys.is_empty() && provider == "openrouter" {
        keys = load_keys(&cfg.fallback_key_file, Some(provider), &cfg.providers);
    }
    Arc::new(KeyPool::new(keys, params))
}

fn build_state(cfg: Config) -> Arc<AppState> {
    let pool = build_pool(&cfg, &cfg.provider.clone());
    let client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs_f64(cfg.connect_timeout.max(0.1)))
        .read_timeout(Duration::from_secs_f64(cfg.read_timeout.max(0.1)))
        .pool_max_idle_per_host(cfg.max_keepalive_connections.max(0) as usize)
        .pool_idle_timeout(Duration::from_secs_f64(cfg.keepalive_expiry.max(0.0)))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new());
    let free_sem = Arc::new(Semaphore::new(cfg.free_model_max_concurrent.max(0) as usize));
    Arc::new(AppState {
        config: RwLock::new(cfg),
        pool,
        routed_pools: Mutex::new(HashMap::new()),
        gate: RwLock::new(()),
        client,
        telemetry: Telemetry::from_env(),
        free_sem,
        reasoning_cache: Mutex::new(translation::ReasoningModeCache::new()),
    })
}

/// One-request forwarding core (proxy.ProxyCore / for_route clone):
/// effective provider, exact routed model if any, and the pool that
/// belongs to that provider. The global provider/pool/runtime file
/// are never mutated by a routed request.
#[derive(Clone)]
struct Core {
    provider: String,
    routed_model: Option<String>,
    pool: Arc<KeyPool>,
}

impl Core {
    fn global(state: &Arc<AppState>) -> Core {
        let _gate = state.gate.read().unwrap();
        let cfg = state.config.read().unwrap();
        Core {
            provider: cfg.provider.clone(),
            routed_model: None,
            pool: state.pool.clone(),
        }
    }
    fn for_route(state: &Arc<AppState>, route: &AtlasRoute) -> Core {
        let cfg = state.config.read().unwrap().clone();
        Core {
            provider: route.provider.clone(),
            routed_model: Some(route.model.clone()),
            pool: state.pool_for_route(&cfg, &route.provider),
        }
    }
}

// ---------------------------------------------------------------------------
// Middleware: CORS + auth gate. Python stack (outermost first):
// AuthGate (only when ATLAS_API_TOKEN set) > body cap > CORS > app.
// The body cap is enforced in the inference handlers (413 shape has
// no x-request-id, matching the middleware).
// ---------------------------------------------------------------------------
async fn gate_middleware(
    State(state): State<Arc<AppState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request<Body>,
    next: Next,
) -> Response {
    let (token, cors_origins) = {
        let cfg = state.config.read().unwrap();
        (cfg.api_token.clone(), cfg.cors_origins.clone())
    };
    // Auth gate: installed only when a token is configured; loopback
    // clients always pass (auth_gate.py).
    if !token.is_empty() {
        if let Err(e) = auth::authorize(Some(peer.ip()), req.headers(), &token) {
            state.telemetry.warn(&format!(
                "auth gate refused {} {} from {} (token {})",
                req.method(),
                req.uri().path(),
                peer.ip(),
                if auth::supplied_token(req.headers()).is_empty() {
                    "missing"
                } else {
                    "wrong"
                },
            ));
            let mut resp = e.into_response();
            resp.headers_mut().insert(
                header::WWW_AUTHENTICATE,
                HeaderValue::from_static("Bearer realm=\"atlas-proxy\""),
            );
            return resp;
        }
    }
    let origin = req
        .headers()
        .get(header::ORIGIN)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.to_string());
    let cors_allowed = origin
        .as_ref()
        .map(|o| cors_origins.contains(o))
        .unwrap_or(false);
    // CORS preflight (Starlette CORSMiddleware): OPTIONS + Origin +
    // Access-Control-Request-Method.
    let is_preflight = req.method() == Method::OPTIONS
        && origin.is_some()
        && req
            .headers()
            .contains_key(header::ACCESS_CONTROL_REQUEST_METHOD);
    if is_preflight {
        if !cors_allowed {
            return (StatusCode::BAD_REQUEST, "Disallowed CORS origin").into_response();
        }
        // Starlette preflight: PlainTextResponse("OK").
        let mut resp = (StatusCode::OK, "OK").into_response();
        let h = resp.headers_mut();
        if let Ok(v) = HeaderValue::from_str(origin.as_deref().unwrap()) {
            h.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, v);
        }
        h.insert(
            header::ACCESS_CONTROL_ALLOW_CREDENTIALS,
            HeaderValue::from_static("true"),
        );
        h.insert(
            header::ACCESS_CONTROL_ALLOW_METHODS,
            HeaderValue::from_static("GET, POST, OPTIONS"),
        );
        h.insert(
            header::ACCESS_CONTROL_ALLOW_HEADERS,
            HeaderValue::from_static("Content-Type, Authorization"),
        );
        h.insert(header::VARY, HeaderValue::from_static("Origin"));
        return resp;
    }
    state
        .telemetry
        .requests
        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let mut resp = next.run(req).await;
    if cors_allowed {
        let h = resp.headers_mut();
        if let Ok(v) = HeaderValue::from_str(origin.as_deref().unwrap()) {
            h.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, v);
        }
        h.insert(
            header::ACCESS_CONTROL_ALLOW_CREDENTIALS,
            HeaderValue::from_static("true"),
        );
        h.insert(
            header::ACCESS_CONTROL_EXPOSE_HEADERS,
            HeaderValue::from_static("x-request-id, x-atlas-provider, x-atlas-model"),
        );
        h.insert(header::VARY, HeaderValue::from_static("Origin"));
    }
    resp
}

// ---------------------------------------------------------------------------
// Read-only routes (proxy/routes.py). Root/health/stats carry no
// x-request-id in Python; models does.
// ---------------------------------------------------------------------------
async fn root(State(state): State<Arc<AppState>>) -> Json<Value> {
    let cfg = state.config.read().unwrap();
    let stats = state.pool.stats();
    Json(json!({
        "service": "OpenRouter Translation Proxy",
        "version": config::VERSION,
        "provider": cfg.provider,
        "default_model": cfg.default_model(None),
        "force_default_model": cfg.force_default(None),
        "endpoints": [
            "POST /v1/chat/completions",
            "POST /v1/messages",
            "GET  /v1/models",
            "GET  /health",
            "GET  /health/keys",
        ],
        "keys_loaded": stats["total"],
        "keyless": stats.get("keyless").and_then(|v| v.as_bool()).unwrap_or(false),
    }))
}

async fn health(State(state): State<Arc<AppState>>) -> Json<Value> {
    let cfg = state.config.read().unwrap();
    Json(json!({
        "status": "ok",
        "keys": state.pool.stats(),
        "listen": format!("{}:{}", cfg.listen_host, cfg.listen_port),
    }))
}

async fn health_keys(State(state): State<Arc<AppState>>) -> Json<Value> {
    Json(json!({
        "status": "ok",
        "summary": state.pool.stats(),
        "keys": state.pool.detailed_stats(),
    }))
}

async fn stats(State(state): State<Arc<AppState>>) -> Json<Value> {
    let s = state.pool.stats();
    Json(json!({
        "total_keys": s["total"],
        "healthy_keys": s["healthy"],
        "cooling_keys": s["cooling"],
        "suspended_keys": s["suspended"],
        "keyless": s.get("keyless").and_then(|v| v.as_bool()).unwrap_or(false),
    }))
}

async fn models(State(state): State<Arc<AppState>>, headers: HeaderMap) -> Response {
    let rid = request_id(&headers);
    let cfg = state.config.read().unwrap();
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let default_model = cfg.default_model(None);
    let entry = |id: &str, owned: &str, display: &str| {
        json!({
            "id": id, "object": "model", "created": now, "owned_by": owned,
            "display_name": display, "type": "model",
            "context_window": cfg.model_context_window,
        })
    };
    let data = json!({
        "object": "list",
        "data": [
            entry("claude-opus-5", "anthropic", "Opus 5"),
            entry("claude-opus-5[1m]", "anthropic", "Opus 5 (1M context)"),
            entry("claude-sonnet-5", "anthropic", "Sonnet 5"),
            entry("claude-sonnet-5[1m]", "anthropic", "Sonnet 5 (1M context)"),
            entry("claude-haiku-4-5", "anthropic", "Haiku 4.5"),
            entry(&default_model, &cfg.provider, &default_model),
        ],
    });
    let mut resp = Json(data).into_response();
    if let Ok(v) = HeaderValue::from_str(&rid) {
        resp.headers_mut().insert("x-request-id", v);
    }
    resp
}

async fn not_found() -> Response {
    (StatusCode::NOT_FOUND, Json(json!({"detail": "Not Found"}))).into_response()
}

async fn method_not_allowed() -> Response {
    (
        StatusCode::METHOD_NOT_ALLOWED,
        Json(json!({"detail": "Method Not Allowed"})),
    )
        .into_response()
}

// ---------------------------------------------------------------------------
// Forwarding core (proxy.ProxyCore.forward and friends)
// ---------------------------------------------------------------------------

/// How a live upstream stream is presented to the client.
enum ClientStream {
    /// OpenAI chat / native Anthropic passthrough.
    Passthrough,
    /// OpenAI SSE translated to Anthropic SSE (messages on an
    /// OpenAI-compatible provider). Model for message_start.
    Anthropic { model: String },
    /// Chat SSE translated to Responses SSE.
    Responses {
        model: Value,
        tool_meta: responses::ToolMetaMap,
        custom_tools: responses::CustomToolMap,
    },
}

struct ForwardResult {
    response: Response,
    status: u16,
    /// Non-stream body bytes (for duplicate-reasoning / translation
    /// checks in the route layer). None for live streams.
    body: Option<Bytes>,
    is_stream: bool,
}

enum Attempt {
    Done(ForwardResult),
    /// Rotate to the next key, same body.
    Retry {
        status: u16,
    },
    /// Resend a mutated body; `delay` applies empty-retry backoff.
    RetryBody {
        status: u16,
        body: Vec<u8>,
        attempt: i64,
        delay: bool,
    },
}

fn header_pairs(headers: &reqwest::header::HeaderMap) -> Vec<(String, String)> {
    headers
        .iter()
        .filter_map(|(k, v)| {
            v.to_str()
                .ok()
                .map(|v| (k.as_str().to_string(), v.to_string()))
        })
        .collect()
}

fn retry_after_of(headers: &[(String, String)]) -> Option<f64> {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    streaming::retry_after_seconds(headers, now)
}

fn json_error_response(
    status: u16,
    message: &str,
    error_type: &str,
    code: Option<u16>,
    rid: Option<&str>,
) -> Response {
    let mut err = json!({"message": message, "type": error_type});
    if let Some(code) = code {
        err["code"] = json!(code);
    }
    let mut resp = (
        StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY),
        Json(json!({"error": err})),
    )
        .into_response();
    if let Some(rid) = rid {
        if let Ok(v) = HeaderValue::from_str(rid) {
            resp.headers_mut().insert("x-request-id", v);
        }
    }
    resp
}

fn with_rid(e: ProxyError, rid: &str) -> Response {
    let mut resp = e.into_response();
    if let Ok(v) = HeaderValue::from_str(rid) {
        resp.headers_mut().insert("x-request-id", v);
    }
    resp
}

fn route_headers(mut resp: Response, route: Option<&AtlasRoute>) -> Response {
    if let Some(r) = route {
        if let Ok(v) = HeaderValue::from_str(&r.provider) {
            resp.headers_mut().insert("x-atlas-provider", v);
        }
        if let Ok(v) = HeaderValue::from_str(&r.model) {
            resp.headers_mut().insert("x-atlas-model", v);
        }
    }
    resp
}

/// proxy.ProxyCore._headers: base headers + provider auth (local
/// optional_bearer falls back to its configured single key; kilo
/// sends no Authorization at all) + caller extras overriding.
fn upstream_headers(
    cfg: &Config,
    pcfg: &ProviderConfig,
    key: Option<&str>,
    extra: &[(String, String)],
) -> Vec<(String, String)> {
    let mut h: Vec<(String, String)> = vec![
        ("Content-Type".into(), "application/json".into()),
        ("HTTP-Referer".into(), cfg.upstream_referer.clone()),
        ("X-Title".into(), cfg.upstream_title.clone()),
    ];
    let effective: Option<&str> = match key {
        Some(k) if !k.is_empty() => Some(k),
        _ if pcfg.auth_mode == "optional_bearer" && !pcfg.api_key.is_empty() => {
            Some(pcfg.api_key.as_str())
        }
        _ => None,
    };
    for (name, value) in providers::auth_headers(pcfg, effective) {
        h.retain(|(k, _)| !k.eq_ignore_ascii_case(&name));
        h.push((name, value));
    }
    for (name, value) in extra {
        h.retain(|(k, _)| !k.eq_ignore_ascii_case(name));
        h.push((name.clone(), value.clone()));
    }
    h
}

struct BoundedResponse {
    status: u16,
    headers: Vec<(String, String)>,
    data: Bytes,
    overflow: bool,
}

struct TransportError {
    timeout: bool,
    message: String,
}

/// proxy.ProxyCore._send_bounded: send + read with a hard size cap.
/// On overflow the upstream is dropped immediately.
async fn send_bounded(
    state: &Arc<AppState>,
    url: &str,
    headers: &[(String, String)],
    body: &[u8],
    cap: i64,
) -> Result<BoundedResponse, TransportError> {
    let mut req = state.client.post(url).body(body.to_vec());
    for (name, value) in headers {
        req = req.header(name.as_str(), value.as_str());
    }
    let mut resp = req.send().await.map_err(|e| TransportError {
        timeout: e.is_timeout(),
        message: e.to_string(),
    })?;
    let status = resp.status().as_u16();
    let resp_headers = header_pairs(resp.headers());
    let mut data: Vec<u8> = Vec::new();
    loop {
        match resp.chunk().await {
            Ok(Some(chunk)) => {
                if cap > 0 && (data.len() + chunk.len()) as i64 > cap {
                    return Ok(BoundedResponse {
                        status,
                        headers: resp_headers,
                        data: Bytes::new(),
                        overflow: true,
                    });
                }
                data.extend_from_slice(&chunk);
            }
            Ok(None) => break,
            Err(e) => {
                return Err(TransportError {
                    timeout: e.is_timeout(),
                    message: e.to_string(),
                })
            }
        }
    }
    Ok(BoundedResponse {
        status,
        headers: resp_headers,
        data: Bytes::from(data),
        overflow: false,
    })
}

fn too_large_response(cfg: &Config, rid: &str, actual: Option<usize>) -> Response {
    let msg = match actual {
        Some(n) => format!(
            "Response exceeded max size of {} bytes (was {n} bytes). Use stream=True for large responses.",
            cfg.max_response_bytes
        ),
        None => format!(
            "Response exceeded max size of {} bytes. Use stream=True for large responses.",
            cfg.max_response_bytes
        ),
    };
    json_error_response(413, &msg, "length", None, Some(rid))
}

/// Shape a completed non-streaming response: upstream headers minus
/// hop-by-hop, plus x-request-id; trace + req= log line; size cap
/// re-checked with the actual byte count (proxy._shape_nonstream_response
/// / _repair_success_response).
#[allow(clippy::too_many_arguments)]
fn shape_nonstream(
    state: &Arc<AppState>,
    cfg: &Config,
    resp: &BoundedResponse,
    key_idx: i64,
    rid: &str,
    latency_ms: f64,
    trace: &Arc<Mutex<Trace>>,
    repair: bool,
) -> ForwardResult {
    let status = resp.status;
    {
        let mut tr = trace.lock().unwrap();
        if let Ok(v) = serde_json::from_slice::<Value>(&resp.data) {
            tr.observe_usage(&v);
        }
        tr.finish(&state.telemetry, status);
    }
    state.telemetry.info(&format!(
        "req={rid} key_idx={key_idx} status={status} latency={latency_ms:.0}ms bytes={}{}",
        resp.data.len(),
        if repair { " (400-repair)" } else { "" }
    ));
    if cfg.max_response_bytes > 0 && resp.data.len() as i64 > cfg.max_response_bytes {
        // Caller marks the key 413 (pool is attempt-scoped there).
        let response = too_large_response(cfg, rid, Some(resp.data.len()));
        return ForwardResult {
            response,
            status: 413,
            body: None,
            is_stream: false,
        };
    }
    let mut out = Response::new(Body::from(resp.data.clone()));
    *out.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
    for (name, value) in &resp.headers {
        if matches!(
            name.to_ascii_lowercase().as_str(),
            "transfer-encoding" | "content-encoding" | "content-length" | "connection"
        ) {
            continue;
        }
        if let (Ok(n), Ok(v)) = (
            axum::http::HeaderName::from_bytes(name.as_bytes()),
            HeaderValue::from_str(value),
        ) {
            out.headers_mut().insert(n, v);
        }
    }
    if let Ok(v) = HeaderValue::from_str(rid) {
        out.headers_mut().insert("x-request-id", v);
    }
    ForwardResult {
        response: out,
        status,
        body: Some(resp.data.clone()),
        is_stream: false,
    }
}

/// proxy._nonstream_verdict: mark the key / empty-200 policy.
/// Returns Some(attempt) when the verdict decides the outcome.
#[allow(clippy::too_many_arguments)]
fn nonstream_verdict(
    state: &Arc<AppState>,
    cfg: &Config,
    core: &Core,
    resp: &BoundedResponse,
    key_idx: i64,
    rid: &str,
    attempt: i64,
    latency_ms: f64,
    body: &[u8],
    trace: &Arc<Mutex<Trace>>,
) -> Option<Attempt> {
    let status = resp.status;
    if status >= 400 {
        if status == 403 {
            let cls = streaming::classify_403(&resp.data);
            if matches!(
                cls,
                streaming::ForbiddenClass::Auth | streaming::ForbiddenClass::AuthExact
            ) {
                core.pool.mark_error(
                    key_idx,
                    status,
                    if cls == streaming::ForbiddenClass::Auth {
                        CountMode::Auth
                    } else {
                        CountMode::AuthExact
                    },
                    None,
                );
            } else {
                state.telemetry.warn(&format!(
                    "req={rid} key_idx={key_idx} status=403 class={} — key not penalised (permission/gate, not auth)",
                    cls.as_str()
                ));
            }
        } else if !matches!(status, 400 | 404 | 422) {
            if streaming::is_capacity_429(status, Some(&resp.data)) {
                state.telemetry.warn(&format!(
                    "req={rid} key_idx={key_idx} status=429 capacity — key not penalised"
                ));
            } else {
                core.pool.mark_error(
                    key_idx,
                    status,
                    CountMode::Default,
                    if status == 429 {
                        retry_after_of(&resp.headers)
                    } else {
                        None
                    },
                );
            }
        }
        return None;
    }
    if streaming::is_empty_response_body(&resp.data) {
        if attempt < cfg.empty_response_max_retries.max(0) {
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} status=200 empty-content attempt={} — retrying with mutated body after backoff",
                attempt + 1
            ));
            trace
                .lock()
                .unwrap()
                .retry(&state.telemetry, attempt + 1, "empty 200");
            let next = streaming::empty_retry_body(Some(body), attempt + 1)
                .unwrap_or_else(|| body.to_vec());
            return Some(Attempt::RetryBody {
                status: 502,
                body: next,
                attempt,
                delay: true,
            });
        }
        state.telemetry.warn(&format!(
            "req={rid} key_idx={key_idx} status=200 empty-content (retries exhausted) — returning 502"
        ));
        return Some(Attempt::Done(ForwardResult {
            response: with_rid(ProxyError::empty_upstream(), rid),
            status: 502,
            body: None,
            is_stream: false,
        }));
    }
    core.pool.mark_success(key_idx, latency_ms);
    None
}

/// proxy._nonstream_repair: cumulative 400 repair-and-retry.
/// Ok(Some(result)) repaired success/413; Ok(None) exhausted, with
/// the last repair response in `last` for shaping/403 rotation.
#[allow(clippy::too_many_arguments)]
async fn nonstream_repair(
    state: &Arc<AppState>,
    cfg: &Config,
    core: &Core,
    pcfg: &ProviderConfig,
    url: &str,
    body: &[u8],
    extra_headers: &[(String, String)],
    first: &BoundedResponse,
    rid: &str,
    t0: Instant,
    trace: &Arc<Mutex<Trace>>,
    last: &mut Option<(BoundedResponse, i64)>,
) -> Result<Option<ForwardResult>, TransportError> {
    let openai_compat = pcfg.is_openai_compatible();
    let steps = streaming::repair_attempts(
        Some(body),
        &first.data,
        openai_compat,
        cfg.nvidia_max_repair_attempts.max(1) as usize,
    );
    for (step, fields, repaired_body) in steps {
        state.telemetry.warn(&format!(
            "req={rid} attempt={}/{} upstream HTTP 400 — retrying without {}",
            step + 1,
            streaming::REPAIR_MAX_ATTEMPTS_400,
            fields.join(", ")
        ));
        trace.lock().unwrap().retry(
            &state.telemetry,
            (step + 1) as i64,
            &format!("400 repair: drop {}", fields.join(", ")),
        );
        let (key_r, key_idx_r, _) = match core.pool.next_key() {
            Ok(v) => v,
            Err(()) => break,
        };
        let headers_r = upstream_headers(cfg, pcfg, key_r.as_deref(), extra_headers);
        core.pool.acquire(key_idx_r);
        let sent = send_bounded(
            state,
            url,
            &headers_r,
            &repaired_body,
            cfg.max_response_bytes,
        )
        .await;
        let resp_r = match sent {
            Ok(r) => r,
            Err(e) => {
                core.pool.release(key_idx_r);
                return Err(e);
            }
        };
        if resp_r.overflow {
            core.pool
                .mark_error(key_idx_r, 413, CountMode::Default, None);
            core.pool.release(key_idx_r);
            state.telemetry.warn(&format!(
                "req={rid} response too large (> {} bytes, bounded read) — returning 413 (400-repair)",
                cfg.max_response_bytes
            ));
            return Ok(Some(ForwardResult {
                response: too_large_response(cfg, rid, None),
                status: 413,
                body: None,
                is_stream: false,
            }));
        }
        let status_r = resp_r.status;
        if status_r < 400 {
            core.pool
                .mark_success(key_idx_r, t0.elapsed().as_secs_f64() * 1000.0);
            let shaped = shape_nonstream(
                state,
                cfg,
                &resp_r,
                key_idx_r,
                rid,
                t0.elapsed().as_secs_f64() * 1000.0,
                trace,
                true,
            );
            if shaped.status == 413 {
                core.pool
                    .mark_error(key_idx_r, 413, CountMode::Default, None);
            }
            core.pool.release(key_idx_r);
            return Ok(Some(shaped));
        }
        if status_r == 403 {
            let cls = streaming::classify_403(&resp_r.data);
            if matches!(
                cls,
                streaming::ForbiddenClass::Auth | streaming::ForbiddenClass::AuthExact
            ) {
                core.pool.mark_error(
                    key_idx_r,
                    status_r,
                    if cls == streaming::ForbiddenClass::Auth {
                        CountMode::Auth
                    } else {
                        CountMode::AuthExact
                    },
                    None,
                );
                core.pool.release(key_idx_r);
                *last = Some((resp_r, key_idx_r));
                // Signal 403 rotation via a sentinel in `last` status;
                // caller checks classify again. Repaired body rides
                // back through the returned marker below.
                return Ok(Some(ForwardResult {
                    response: Response::new(Body::from(repaired_body)),
                    status: 0, // sentinel: rotate with repaired body
                    body: None,
                    is_stream: false,
                }));
            }
        }
        if !streaming::is_capacity_429(status_r, Some(&resp_r.data)) {
            core.pool.mark_error(
                key_idx_r,
                status_r,
                CountMode::Default,
                if status_r == 429 {
                    retry_after_of(&resp_r.headers)
                } else {
                    None
                },
            );
        }
        core.pool.release(key_idx_r);
        *last = Some((resp_r, key_idx_r));
    }
    Ok(None)
}

/// proxy._forward_nonstream_attempt.
#[allow(clippy::too_many_arguments)]
async fn forward_nonstream_attempt(
    state: &Arc<AppState>,
    cfg: &Config,
    core: &Core,
    pcfg: &ProviderConfig,
    url: &str,
    body: &[u8],
    extra_headers: &[(String, String)],
    headers: &[(String, String)],
    key_idx: i64,
    rid: &str,
    t0: Instant,
    attempt: i64,
    trace: &Arc<Mutex<Trace>>,
) -> Result<Attempt, TransportError> {
    core.pool.acquire(key_idx);
    let outcome: Result<Attempt, TransportError> = async {
        let resp = send_bounded(state, url, headers, body, cfg.max_response_bytes).await?;
        let latency_ms = t0.elapsed().as_secs_f64() * 1000.0;
        if resp.overflow {
            core.pool.mark_error(key_idx, 413, CountMode::Default, None);
            state.telemetry.warn(&format!(
                "req={rid} response too large (> {} bytes, bounded read) — returning 413",
                cfg.max_response_bytes
            ));
            return Ok(Attempt::Done(ForwardResult {
                response: too_large_response(cfg, rid, None),
                status: 413,
                body: None,
                is_stream: false,
            }));
        }
        let status = resp.status;
        // Classified-auth 403: cool this credential and rotate.
        if status == 403 {
            let cls = streaming::classify_403(&resp.data);
            if matches!(cls, streaming::ForbiddenClass::Auth | streaming::ForbiddenClass::AuthExact)
                && attempt < cfg.max_retries
            {
                core.pool.mark_error(
                    key_idx,
                    status,
                    if cls == streaming::ForbiddenClass::Auth {
                        CountMode::Auth
                    } else {
                        CountMode::AuthExact
                    },
                    None,
                );
                state.telemetry.warn(&format!(
                    "req={rid} key_idx={key_idx} status=403 class={} attempt={} — retrying with next key",
                    cls.as_str(),
                    attempt + 1
                ));
                trace.lock().unwrap().retry(
                    &state.telemetry,
                    attempt + 1,
                    &format!("status=403 class={}", cls.as_str()),
                );
                return Ok(Attempt::Retry { status });
            }
        }
        if streaming::is_capacity_429(status, Some(&resp.data)) {
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} status=429 capacity — returning 429, key not penalised"
            ));
            let shaped = shape_nonstream(state, cfg, &resp, key_idx, rid, latency_ms, trace, false);
            if shaped.status == 413 {
                core.pool.mark_error(key_idx, 413, CountMode::Default, None);
            }
            return Ok(Attempt::Done(shaped));
        }
        if cfg.retry_statuses.contains(&status) && attempt < cfg.max_retries {
            core.pool.mark_error(
                key_idx,
                status,
                CountMode::Default,
                if status == 429 {
                    retry_after_of(&resp.headers)
                } else {
                    None
                },
            );
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} status={status} attempt={} — retrying",
                attempt + 1
            ));
            trace
                .lock()
                .unwrap()
                .retry(&state.telemetry, attempt + 1, &format!("status={status}"));
            return Ok(Attempt::Retry { status });
        }
        // 400 repair-and-retry (attempt 0 only).
        let mut repair_exhausted = false;
        let mut final_resp = resp;
        let mut final_key_idx = key_idx;
        if status == 400 && attempt == 0 {
            let mut last: Option<(BoundedResponse, i64)> = None;
            let repaired = nonstream_repair(
                state,
                cfg,
                core,
                pcfg,
                url,
                body,
                extra_headers,
                &final_resp,
                rid,
                t0,
                trace,
                &mut last,
            )
            .await?;
            if let Some(result) = repaired {
                if result.status == 0 {
                    // Repair hit a dead credential: rotate with the
                    // repaired body (carried in the sentinel response).
                    let repaired_body = axum::body::to_bytes(result.response.into_body(), usize::MAX)
                        .await
                        .unwrap_or_default()
                        .to_vec();
                    let (last_resp, last_key) = last.unwrap();
                    let cls = streaming::classify_403(&last_resp.data);
                    state.telemetry.warn(&format!(
                        "req={rid} key_idx={last_key} status=403 class={} attempt={} — retrying repaired body with next key",
                        cls.as_str(),
                        attempt + 1
                    ));
                    trace.lock().unwrap().retry(
                        &state.telemetry,
                        attempt + 1,
                        &format!("status=403 class={} after 400 repair", cls.as_str()),
                    );
                    if attempt < cfg.max_retries {
                        return Ok(Attempt::RetryBody {
                            status: 403,
                            body: repaired_body,
                            attempt,
                            delay: false,
                        });
                    }
                    final_resp = last_resp;
                    final_key_idx = last_key;
                    repair_exhausted = true;
                } else {
                    return Ok(Attempt::Done(result));
                }
            } else {
                repair_exhausted = true;
                if let Some((last_resp, last_key)) = last {
                    final_resp = last_resp;
                    final_key_idx = last_key;
                }
            }
        }
        // Repair exhaustion: repair keys already marked for their own
        // outcomes; shape only, never re-mark the original key.
        if !repair_exhausted {
            if let Some(verdict) = nonstream_verdict(
                state, cfg, core, &final_resp, key_idx, rid, attempt, latency_ms, body, trace,
            ) {
                return Ok(verdict);
            }
        }
        let shaped = shape_nonstream(
            state,
            cfg,
            &final_resp,
            final_key_idx,
            rid,
            latency_ms,
            trace,
            false,
        );
        if shaped.status == 413 {
            core.pool
                .mark_error(final_key_idx, 413, CountMode::Default, None);
        }
        Ok(Attempt::Done(shaped))
    }
    .await;
    core.pool.release(key_idx);
    outcome
}

// ---------------------------------------------------------------------------
// Streaming forward (proxy/streaming.py + _open_upstream_stream +
// _probe_empty_openai_stream). Lane B PassthroughStream owns frame
// classification; this coordinator owns sockets, timers, the
// free-tier semaphore and pool accounting.
// ---------------------------------------------------------------------------

struct FailedStream {
    status: u16,
    data: Bytes,
    content_type: String,
    class403: Option<streaming::ForbiddenClass>,
    rejected_key_idx: i64,
    capacity: bool,
    prompt_fault: bool,
    empty_stream: bool,
}

impl FailedStream {
    fn into_result(self, rid: &str) -> ForwardResult {
        let mut out = Response::new(Body::from(self.data.clone()));
        *out.status_mut() = StatusCode::from_u16(self.status).unwrap_or(StatusCode::BAD_GATEWAY);
        if let Ok(v) = HeaderValue::from_str(&self.content_type) {
            out.headers_mut().insert(header::CONTENT_TYPE, v);
        }
        if let Ok(v) = HeaderValue::from_str(rid) {
            out.headers_mut().insert("x-request-id", v);
        }
        ForwardResult {
            response: out,
            status: self.status,
            body: Some(self.data),
            is_stream: false,
        }
    }
}

struct LiveStream {
    upstream: reqwest::Response,
    status: u16,
    headers: Vec<(String, String)>,
    /// Probed prefix chunks to replay before going live.
    prefix: Vec<Bytes>,
    /// Probe hit a read error: pump fails the stream immediately
    /// after replaying the prefix (Python falls through to the live
    /// generator, which classifies the read error).
    pending_error: Option<String>,
    is_messages: bool,
    key_idx: i64,
    free_permit: Option<OwnedSemaphorePermit>,
    t0: Instant,
}

enum OpenOutcome {
    Live(Box<LiveStream>),
    Failed(FailedStream),
}

/// proxy._classify_rejected_stream: mark the key for a rejected
/// pre-stream status. Returns the 403 class / capacity marker.
fn classify_rejected_stream(
    state: &Arc<AppState>,
    core: &Core,
    key_idx: i64,
    status: u16,
    data: &[u8],
    rid: &str,
) -> Option<streaming::ForbiddenClass> {
    if core.provider == "local" {
        return None; // single endpoint: nothing to cool or rotate
    }
    if streaming::is_capacity_429(status, Some(data)) {
        state.telemetry.warn(&format!(
            "req={rid} key_idx={key_idx} status=429 capacity — key not penalised"
        ));
        return None;
    }
    if status == 403 {
        let cls = streaming::classify_403(data);
        if matches!(
            cls,
            streaming::ForbiddenClass::Auth | streaming::ForbiddenClass::AuthExact
        ) {
            core.pool.mark_error(
                key_idx,
                status,
                if cls == streaming::ForbiddenClass::Auth {
                    CountMode::Auth
                } else {
                    CountMode::AuthExact
                },
                None,
            );
        } else {
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} status=403 class={} — key not penalised",
                cls.as_str()
            ));
        }
        return Some(cls);
    }
    if !matches!(status, 400 | 404 | 422) {
        let gate =
            core.provider == "openrouter" && streaming::is_agentic_harness_gate(status, data);
        if !gate {
            core.pool
                .mark_error(key_idx, status, CountMode::Default, None);
        }
    }
    None
}

/// proxy._open_upstream_stream + _probe_empty_openai_stream.
#[allow(clippy::too_many_arguments)]
async fn open_stream(
    state: &Arc<AppState>,
    cfg: &Config,
    core: &Core,
    pcfg: &ProviderConfig,
    url: &str,
    headers: &[(String, String)],
    body: &[u8],
    key_idx: i64,
    rid: &str,
) -> OpenOutcome {
    // Free-tier semaphore: paid models never acquire.
    let model = streaming::body_model(Some(body));
    let free_permit = if pcfg.is_free_tier_model(&model) {
        match state.free_sem.clone().acquire_owned().await {
            Ok(p) => Some(p),
            Err(_) => None,
        }
    } else {
        None
    };
    core.pool.acquire(key_idx);
    let mut req = state.client.post(url).body(body.to_vec());
    for (name, value) in headers {
        req = req.header(name.as_str(), value.as_str());
    }
    let t0 = Instant::now();
    let mut upstream = match req.send().await {
        Ok(r) => r,
        Err(e) => {
            if core.provider != "local" {
                core.pool.mark_error(key_idx, 599, CountMode::Default, None);
            }
            core.pool.release(key_idx);
            drop(free_permit);
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} stream connect error: {e}"
            ));
            let message = if core.provider == "local" {
                let base = cfg
                    .provider_config(Some("local"))
                    .map(|p| p.base_url.clone())
                    .unwrap_or_default();
                format!(
                    "local endpoint unreachable at {base} — is your local model server running? ({e})"
                )
            } else {
                format!("upstream connect error: {e}")
            };
            return OpenOutcome::Failed(FailedStream {
                status: 502,
                data: Bytes::from(
                    json!({"error": {"message": message, "type": "proxy_error"}}).to_string(),
                ),
                content_type: "application/json".into(),
                class403: None,
                rejected_key_idx: key_idx,
                capacity: false,
                prompt_fault: false,
                empty_stream: false,
            });
        }
    };
    let status = upstream.status().as_u16();
    let upstream_headers = header_pairs(upstream.headers());
    if cfg.retry_statuses.contains(&status) || status >= 400 {
        state.telemetry.warn(&format!(
            "req={rid} key_idx={key_idx} upstream rejected status={status} stream=1"
        ));
        // Bounded read of the rejected body.
        let cap = cfg.max_response_bytes;
        let mut data: Vec<u8> = Vec::new();
        let mut overflow = false;
        loop {
            match upstream.chunk().await {
                Ok(Some(chunk)) => {
                    if cap > 0 && (data.len() + chunk.len()) as i64 > cap {
                        overflow = true;
                        break;
                    }
                    data.extend_from_slice(&chunk);
                }
                Ok(None) => break,
                Err(_) => break,
            }
        }
        drop(upstream);
        if overflow {
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} rejected-stream body exceeded {cap} bytes — returning truncated 413"
            ));
            core.pool.release(key_idx);
            drop(free_permit);
            return OpenOutcome::Failed(FailedStream {
                status: 413,
                data: Bytes::from(
                    json!({"error": {"message": format!("Response exceeded max size of {cap} bytes. Use stream=True for large responses."), "type": "length"}})
                        .to_string(),
                ),
                content_type: "application/json".into(),
                class403: None,
                rejected_key_idx: key_idx,
                capacity: false,
                prompt_fault: false,
                empty_stream: false,
            });
        }
        let capacity = streaming::is_capacity_429(status, Some(&data));
        let class403 = classify_rejected_stream(state, core, key_idx, status, &data, rid);
        state.telemetry.warn(&format!(
            "req={rid} upstream_error_body status={status} body={}",
            streaming::redact_error_body(&data)
                .chars()
                .take(1000)
                .collect::<String>()
        ));
        core.pool.release(key_idx);
        drop(free_permit);
        let content_type = upstream_headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case("content-type"))
            .map(|(_, v)| v.clone())
            .unwrap_or_else(|| "application/json".into());
        return OpenOutcome::Failed(FailedStream {
            status,
            data: Bytes::from(data),
            content_type,
            class403: if status == 403 {
                Some(class403.unwrap_or(streaming::ForbiddenClass::Permission))
            } else {
                class403
            },
            rejected_key_idx: key_idx,
            capacity,
            prompt_fault: false,
            empty_stream: false,
        });
    }
    state.telemetry.info(&format!(
        "req={rid} key_idx={key_idx} status={status} stream=1"
    ));
    let is_messages = url.contains("/messages");
    // Pre-content probe for OpenAI passthrough streams: buffer until
    // first content frame / EOF / [DONE] so an empty 200 can retry
    // before any client bytes. Anthropic native streams skip it.
    let mut prefix: Vec<Bytes> = Vec::new();
    let mut pending_error: Option<String> = None;
    if !is_messages {
        let fb = if core.provider == "local" {
            cfg.local_stream_first_byte_timeout
        } else {
            cfg.stream_first_byte_timeout
        };
        let deadline = Instant::now() + Duration::from_secs_f64(if fb > 0.0 { fb } else { 30.0 });
        let mut probe = streaming::EmptyStreamProbe::new();
        let mut decision = streaming::ProbeDecision::Continue;
        loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            match tokio::time::timeout(remaining, upstream.chunk()).await {
                Ok(Ok(Some(chunk))) => {
                    if chunk.is_empty() {
                        continue;
                    }
                    decision = probe.feed(&chunk);
                    prefix.push(chunk);
                    if decision != streaming::ProbeDecision::Continue {
                        break;
                    }
                }
                Ok(Ok(None)) => break,
                Ok(Err(e)) => {
                    // Fall through to the live generator with the
                    // buffered prefix; it classifies the read error.
                    pending_error = Some(e.to_string());
                    decision = streaming::ProbeDecision::Content;
                    break;
                }
                Err(_) => break, // deadline
            }
        }
        if decision == streaming::ProbeDecision::Continue {
            decision = probe.finish();
        }
        match decision {
            streaming::ProbeDecision::Content | streaming::ProbeDecision::Continue => {}
            streaming::ProbeDecision::PromptFault(fault) => {
                state.telemetry.warn(&format!(
                    "req={rid} key_idx={key_idx} upstream filtered prompt kind={} type={:?}: {}",
                    fault.kind,
                    fault.raw_type,
                    fault.message.chars().take(300).collect::<String>()
                ));
                drop(upstream);
                core.pool.release(key_idx);
                drop(free_permit);
                let message = if fault.kind == "content_filtered" {
                    "Upstream filtered this prompt under its content policy"
                } else {
                    "Upstream rejected this prompt (context length)"
                };
                return OpenOutcome::Failed(FailedStream {
                    status: 400,
                    data: Bytes::from(
                        json!({"error": {"message": message, "type": "invalid_request_error", "code": 400}})
                            .to_string(),
                    ),
                    content_type: "application/json".into(),
                    class403: None,
                    rejected_key_idx: key_idx,
                    capacity: false,
                    prompt_fault: true,
                    empty_stream: false,
                });
            }
            streaming::ProbeDecision::Empty => {
                let buffered: Vec<Vec<u8>> = prefix.iter().map(|c| c.to_vec()).collect();
                state.telemetry.warn(&format!(
                    "req={rid} key_idx={key_idx} status=200 empty-content stream (no text/reasoning/tool output before EOF) {}",
                    streaming::empty_stream_terminal_summary(&buffered)
                ));
                drop(upstream);
                core.pool.release(key_idx);
                drop(free_permit);
                return OpenOutcome::Failed(FailedStream {
                    status: 502,
                    data: Bytes::from(
                        json!({"error": {"message": "Upstream returned an empty response; retry the turn", "type": "proxy_error", "code": 502}})
                            .to_string(),
                    ),
                    content_type: "application/json".into(),
                    class403: None,
                    rejected_key_idx: key_idx,
                    capacity: false,
                    prompt_fault: false,
                    empty_stream: true,
                });
            }
        }
    }
    OpenOutcome::Live(Box::new(LiveStream {
        upstream,
        status,
        headers: upstream_headers,
        prefix,
        pending_error,
        is_messages,
        key_idx,
        free_permit,
        t0,
    }))
}

/// Pump a live upstream stream to the client: passthrough state
/// machine, optional Anthropic/Responses translation, keepalives,
/// stall guards, and yield-free cleanup (pool slot, semaphore, key
/// accounting) on every exit path including client disconnect.
#[allow(clippy::too_many_arguments)]
fn spawn_stream_pump(
    state: Arc<AppState>,
    cfg: Config,
    core: Core,
    live: LiveStream,
    kind: ClientStream,
    rid: String,
    trace: Arc<Mutex<Trace>>,
) -> Response {
    let (tx, rx) = mpsc::channel::<Result<Bytes, std::io::Error>>(64);
    let status = live.status;
    let upstream_headers = live.headers.clone();
    let stream = futures_util::stream::unfold(rx, |mut rx| async move {
        rx.recv().await.map(|item| (item, rx))
    });
    let mut out = Response::new(Body::from_stream(stream));
    *out.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::OK);
    // Header shapes per client kind (routes.py / responses_api.py /
    // streaming.py). Responses streams deliberately have no
    // x-request-id (Python gap, golden-pinned).
    match &kind {
        ClientStream::Passthrough => {
            for (name, value) in providers::stream_response_headers(&upstream_headers, &rid) {
                if let (Ok(n), Ok(v)) = (
                    axum::http::HeaderName::from_bytes(name.as_bytes()),
                    HeaderValue::from_str(&value),
                ) {
                    out.headers_mut().insert(n, v);
                }
            }
        }
        ClientStream::Anthropic { .. } => {
            out.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/event-stream; charset=utf-8"),
            );
            if let Ok(v) = HeaderValue::from_str(&rid) {
                out.headers_mut().insert("x-request-id", v);
            }
        }
        ClientStream::Responses { .. } => {
            out.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("text/event-stream; charset=utf-8"),
            );
        }
    }
    tokio::spawn(async move {
        pump_stream(state, cfg, core, live, kind, rid, trace, tx).await;
    });
    out
}

#[allow(clippy::too_many_arguments)]
async fn pump_stream(
    state: Arc<AppState>,
    cfg: Config,
    core: Core,
    mut live: LiveStream,
    kind: ClientStream,
    rid: String,
    trace: Arc<Mutex<Trace>>,
    tx: mpsc::Sender<Result<Bytes, std::io::Error>>,
) {
    let key_idx = live.key_idx;
    let mut pt = streaming::PassthroughStream::new(live.is_messages);
    let mut anthropic = match &kind {
        ClientStream::Anthropic { model } => {
            Some(streaming::OpenAiToAnthropicStream::new(&rid, model))
        }
        _ => None,
    };
    let mut responses_tr = match kind {
        ClientStream::Responses {
            model,
            tool_meta,
            custom_tools,
        } => Some(responses::ResponsesStreamTranslator::new(
            &format!("resp_{rid}"),
            &format!("msg_{rid}"),
            model,
            &rid,
            tool_meta,
            custom_tools,
        )),
        _ => None,
    };
    let keepalive = if cfg.proxy_keepalive_seconds > 0.0 {
        cfg.proxy_keepalive_seconds
    } else {
        15.0
    };
    let fb = cfg.stream_first_byte_timeout;
    let idle = cfg.stream_idle_timeout;
    let started = Instant::now();
    let mut last_content = started;
    let mut last_content_events: u64 = 0;
    // Translator-layer stall guard state (routes.py/responses_stream.py).
    let mut last_translator_events: u64 = 0;
    let mut last_translator_at = started;
    let mut cancelled = false;
    let mut translator_timed_out = false;

    // Scaffolding first (message_start / response.created).
    let mut start_frames: Vec<Vec<u8>> = Vec::new();
    if let Some(a) = &anthropic {
        start_frames.extend(a.start_frames());
    }
    if let Some(r) = &responses_tr {
        start_frames.extend(r.start_frames());
    }
    for frame in start_frames {
        if tx.send(Ok(Bytes::from(frame))).await.is_err() {
            cancelled = true;
            break;
        }
    }

    // Feed passthrough output frames through the translator (if any)
    // to the client. Keepalive frames bypass translation, exactly as
    // Python yields them directly to the Anthropic/Responses client.
    macro_rules! emit {
        ($frames:expr) => {{
            let mut ok = true;
            for frame in $frames {
                trace.lock().unwrap().observe_sse_frame(&frame);
                if frame == streaming::KEEPALIVE_FRAME {
                    if tx.send(Ok(Bytes::from(frame))).await.is_err() {
                        ok = false;
                        break;
                    }
                    continue;
                }
                let out_frames: Vec<Vec<u8>> = if let Some(a) = anthropic.as_mut() {
                    a.feed_bytes(&frame)
                } else if let Some(r) = responses_tr.as_mut() {
                    r.feed_bytes(&frame)
                } else {
                    vec![frame]
                };
                for out in out_frames {
                    if tx.send(Ok(Bytes::from(out))).await.is_err() {
                        ok = false;
                        break;
                    }
                }
                if !ok {
                    break;
                }
            }
            ok
        }};
    }

    let mut upstream_stream = live.upstream.bytes_stream();
    let mut prefix = std::mem::take(&mut live.prefix).into_iter();
    let mut prefix_done = false;
    if !cancelled {
        'pump: loop {
            // Next upstream chunk: probed prefix first, then live.
            let chunk: Option<Result<Bytes, String>> = if !prefix_done {
                match prefix.next() {
                    Some(c) => Some(Ok(c)),
                    None => {
                        prefix_done = true;
                        if let Some(err) = live.pending_error.take() {
                            Some(Err(err))
                        } else {
                            continue 'pump;
                        }
                    }
                }
            } else {
                tokio::select! {
                    biased;
                    _ = tx.closed() => {
                        cancelled = true;
                        break 'pump;
                    }
                    next = upstream_stream.next() => {
                        match next {
                            Some(Ok(c)) => Some(Ok(c)),
                            Some(Err(e)) => Some(Err(e.to_string())),
                            None => None,
                        }
                    }
                    _ = tokio::time::sleep(Duration::from_secs_f64(keepalive)) => {
                        // Translator-layer stall guard first (its
                        // message is the client-shaped one), then the
                        // passthrough guard/keepalive.
                        let now = Instant::now();
                        let translator_events = if let Some(a) = &anthropic {
                            a.parsed_chunks
                        } else if let Some(r) = &responses_tr {
                            r.content_events
                        } else {
                            0
                        };
                        if anthropic.is_some() || responses_tr.is_some() {
                            let first_seen = translator_events > 0;
                            if !first_seen && fb > 0.0 && now.duration_since(started).as_secs_f64() > fb {
                                translator_timed_out = true;
                            } else if first_seen && idle > 0.0 && now.duration_since(last_translator_at).as_secs_f64() > idle {
                                translator_timed_out = true;
                            }
                            if translator_timed_out {
                                state.telemetry.warn(&format!(
                                    "req={rid} stream {} timeout (translator guard)",
                                    if first_seen { "idle" } else { "first-content" }
                                ));
                                let frames = if let Some(a) = anthropic.as_mut() {
                                    a.on_timeout(first_seen)
                                } else if let Some(r) = responses_tr.as_mut() {
                                    r.on_timeout(first_seen)
                                } else {
                                    vec![]
                                };
                                for frame in frames {
                                    let _ = tx.send(Ok(Bytes::from(frame))).await;
                                }
                                break 'pump;
                            }
                        }
                        let frames = pt.on_keepalive_tick(
                            now.duration_since(started).as_secs_f64(),
                            now.duration_since(last_content).as_secs_f64(),
                            fb,
                            idle,
                        );
                        if pt.stream_error {
                            state.telemetry.warn(&format!(
                                "req={rid} key_idx={key_idx} stream {}",
                                pt.stream_error_reason
                            ));
                            let tail = pt.finish();
                            if !emit!(tail) {
                                cancelled = true;
                            }
                            break 'pump;
                        }
                        if !frames.is_empty() && !emit!(frames) {
                            cancelled = true;
                            break 'pump;
                        }
                        continue 'pump;
                    }
                }
            };
            match chunk {
                Some(Ok(bytes)) => {
                    if bytes.is_empty() {
                        continue 'pump;
                    }
                    let frames = pt.feed_bytes(&bytes);
                    if pt.content_events != last_content_events {
                        last_content_events = pt.content_events;
                        last_content = Instant::now();
                    }
                    if !emit!(frames) {
                        cancelled = true;
                        break 'pump;
                    }
                    // Track translator activity for its stall guard.
                    let translator_events = if let Some(a) = &anthropic {
                        a.parsed_chunks
                    } else if let Some(r) = &responses_tr {
                        r.content_events
                    } else {
                        0
                    };
                    if translator_events != last_translator_events {
                        last_translator_events = translator_events;
                        last_translator_at = Instant::now();
                    }
                    if pt.finished {
                        break 'pump;
                    }
                }
                Some(Err(e)) => {
                    state.telemetry.warn(&format!(
                        "req={rid} key_idx={key_idx} stream upstream closed early: {e} (saw_message_stop={} yielded={})",
                        pt.saw_message_stop, pt.yielded_any
                    ));
                    pt.on_upstream_error(&format!("upstream_closed/{e}"), 599);
                    let tail = pt.finish();
                    if !emit!(tail) {
                        cancelled = true;
                    }
                    break 'pump;
                }
                None => {
                    // Clean EOF: flush remainder, classify
                    // empty/premature, terminal tail.
                    let tail = pt.finish();
                    if !emit!(tail) {
                        cancelled = true;
                        break 'pump;
                    }
                    break 'pump;
                }
            }
        }
    }

    // Translator EOF tail (stop/delta/stop ordering, or explicit
    // error for empty/truncated output). Skipped on cancel/timeout:
    // Python returns without it on those paths.
    if !cancelled && !translator_timed_out {
        let mut tail: Vec<Vec<u8>> = Vec::new();
        if let Some(a) = anthropic.as_mut() {
            tail.extend(a.finish());
        }
        if let Some(r) = responses_tr.as_mut() {
            tail.extend(r.finish());
        }
        for frame in tail {
            if tx.send(Ok(Bytes::from(frame))).await.is_err() {
                cancelled = true;
                break;
            }
        }
    }

    // Cleanup (streaming._stream_cleanup): key accounting, trace,
    // pool slot + semaphore release, upstream close. Always runs.
    for action in pt.take_actions() {
        let streaming::StreamAction::MarkError { status, .. } = action;
        core.pool
            .mark_error(key_idx, status, CountMode::Default, None);
    }
    if cancelled {
        pt.on_client_cancelled();
        state
            .telemetry
            .info(&format!("req={rid} stream cancelled by client"));
    }
    let stream_error = pt.stream_error || translator_timed_out;
    if !stream_error && !cancelled {
        core.pool
            .mark_success(key_idx, live.t0.elapsed().as_secs_f64() * 1000.0);
        trace.lock().unwrap().finish(&state.telemetry, 200);
    } else {
        let reason = if translator_timed_out {
            "translator_timeout".to_string()
        } else {
            pt.stream_error_reason.clone()
        };
        trace.lock().unwrap().fail(
            &state.telemetry,
            599,
            "upstream",
            &format!("upstream closed early / mid-stream error ({reason})"),
        );
    }
    drop(upstream_stream);
    core.pool.release(key_idx);
    drop(live.free_permit);
}

/// proxy._forward_streaming_attempt.
#[allow(clippy::too_many_arguments)]
async fn forward_streaming_attempt(
    state: &Arc<AppState>,
    cfg: &Config,
    core: &Core,
    pcfg: &ProviderConfig,
    url: &str,
    body: &[u8],
    extra_headers: &[(String, String)],
    headers: &[(String, String)],
    key_idx: i64,
    rid: &str,
    attempt: i64,
    kind: &ClientStream,
    trace: &Arc<Mutex<Trace>>,
) -> Attempt {
    let outcome = open_stream(state, cfg, core, pcfg, url, headers, body, key_idx, rid).await;
    let mut failed = match outcome {
        OpenOutcome::Live(live) => {
            return Attempt::Done(ForwardResult {
                response: spawn_stream_pump(
                    state.clone(),
                    cfg.clone(),
                    core.clone(),
                    *live,
                    clone_kind(kind),
                    rid.to_string(),
                    trace.clone(),
                ),
                status: 200,
                body: None,
                is_stream: true,
            });
        }
        OpenOutcome::Failed(f) => f,
    };
    if failed.prompt_fault {
        return Attempt::Done(failed.into_result(rid));
    }
    if failed.empty_stream {
        let budget = cfg.empty_response_max_retries.max(0);
        if attempt < budget {
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} stream empty-content attempt={} — retrying with mutated body after backoff",
                attempt + 1
            ));
            trace
                .lock()
                .unwrap()
                .retry(&state.telemetry, attempt + 1, "empty stream");
            let next = streaming::empty_retry_body(Some(body), attempt + 1)
                .unwrap_or_else(|| body.to_vec());
            return Attempt::RetryBody {
                status: 502,
                body: next,
                attempt,
                delay: true,
            };
        }
        state.telemetry.warn(&format!(
            "req={rid} key_idx={key_idx} stream empty-content (retries exhausted) — returning 502"
        ));
        return Attempt::Done(failed.into_result(rid));
    }
    // 400 repair-and-retry for streaming (pre-stream 400).
    let mut retry_body: Option<Vec<u8>> = None;
    if failed.status == 400 {
        let steps = streaming::repair_attempts(
            Some(body),
            &failed.data,
            pcfg.is_openai_compatible(),
            cfg.nvidia_max_repair_attempts.max(1) as usize,
        );
        for (step, fields, repaired_body) in steps {
            state.telemetry.warn(&format!(
                "req={rid} attempt={}/{} upstream HTTP 400 (stream) — retrying without {}",
                step + 1,
                streaming::REPAIR_MAX_ATTEMPTS_400,
                fields.join(", ")
            ));
            trace.lock().unwrap().retry(
                &state.telemetry,
                (step + 1) as i64,
                &format!("400 repair: drop {}", fields.join(", ")),
            );
            let (key_r, key_idx_r, _) = match core.pool.next_key() {
                Ok(v) => v,
                Err(()) => break,
            };
            let headers_r = upstream_headers(cfg, pcfg, key_r.as_deref(), extra_headers);
            let outcome_r = open_stream(
                state,
                cfg,
                core,
                pcfg,
                url,
                &headers_r,
                &repaired_body,
                key_idx_r,
                rid,
            )
            .await;
            match outcome_r {
                OpenOutcome::Live(live) => {
                    return Attempt::Done(ForwardResult {
                        response: spawn_stream_pump(
                            state.clone(),
                            cfg.clone(),
                            core.clone(),
                            *live,
                            clone_kind(kind),
                            rid.to_string(),
                            trace.clone(),
                        ),
                        status: 200,
                        body: None,
                        is_stream: true,
                    });
                }
                OpenOutcome::Failed(f) => {
                    let status_r = f.status;
                    failed = f;
                    retry_body = Some(repaired_body);
                    if status_r != 400 {
                        break;
                    }
                }
            }
        }
    }
    // Classified-auth 403 rotates within the request.
    if failed.status == 403
        && matches!(
            failed.class403,
            Some(streaming::ForbiddenClass::Auth | streaming::ForbiddenClass::AuthExact)
        )
        && attempt < cfg.max_retries
    {
        let cls = failed.class403.unwrap();
        state.telemetry.warn(&format!(
            "req={rid} key_idx={} status=403 class={} attempt={} — retrying with next key",
            failed.rejected_key_idx,
            cls.as_str(),
            attempt + 1
        ));
        trace.lock().unwrap().retry(
            &state.telemetry,
            attempt + 1,
            &format!("stream status=403 class={}", cls.as_str()),
        );
        if let Some(repaired) = retry_body {
            return Attempt::RetryBody {
                status: 403,
                body: repaired,
                attempt,
                delay: false,
            };
        }
        return Attempt::Retry { status: 403 };
    }
    if failed.capacity {
        state.telemetry.warn(&format!(
            "req={rid} key_idx={key_idx} status=429 capacity — returning 429, key not penalised"
        ));
        return Attempt::Done(failed.into_result(rid));
    }
    if cfg.retry_statuses.contains(&failed.status) && attempt < cfg.max_retries {
        state.telemetry.warn(&format!(
            "req={rid} key_idx={key_idx} stream-status={} attempt={} — retrying with next key",
            failed.status,
            attempt + 1
        ));
        trace.lock().unwrap().retry(
            &state.telemetry,
            attempt + 1,
            &format!("stream status={}", failed.status),
        );
        return Attempt::Retry {
            status: failed.status,
        };
    }
    // Terminal pre-stream failure.
    if failed.status == 400 {
        state.telemetry.warn(&format!(
            "req={rid} key_idx={} status=400 validation failure — key not penalised (request fault)",
            failed.rejected_key_idx
        ));
    } else if failed.status == 403 {
        let cls = failed.class403.map(|c| c.as_str()).unwrap_or("permission");
        state.telemetry.warn(&format!(
            "req={rid} key_idx={} status=403 class={cls} — returning 403{}",
            failed.rejected_key_idx,
            if matches!(
                failed.class403,
                Some(streaming::ForbiddenClass::Auth | streaming::ForbiddenClass::AuthExact)
            ) {
                " (auth retries exhausted)"
            } else {
                ""
            }
        ));
    } else {
        state.telemetry.warn(&format!(
            "req={rid} key_idx={} status={} — returning upstream failure",
            failed.rejected_key_idx, failed.status
        ));
    }
    Attempt::Done(failed.into_result(rid))
}

fn clone_kind(kind: &ClientStream) -> ClientStream {
    match kind {
        ClientStream::Passthrough => ClientStream::Passthrough,
        ClientStream::Anthropic { model } => ClientStream::Anthropic {
            model: model.clone(),
        },
        ClientStream::Responses {
            model,
            tool_meta,
            custom_tools,
        } => ClientStream::Responses {
            model: model.clone(),
            tool_meta: tool_meta.clone(),
            custom_tools: custom_tools.clone(),
        },
    }
}

// ---------------------------------------------------------------------------
// proxy.ProxyCore.forward: attempt loop + Dahl capacity fallback
// ---------------------------------------------------------------------------
#[allow(clippy::too_many_arguments)]
fn forward<'a>(
    state: &'a Arc<AppState>,
    core: &'a Core,
    url: &'a str,
    body: Vec<u8>,
    extra_headers: &'a [(String, String)],
    stream: bool,
    rid: &'a str,
    kind: &'a ClientStream,
    trace: &'a Arc<Mutex<Trace>>,
    dahl_tried: Vec<String>,
    dahl_cycle: i64,
) -> std::pin::Pin<Box<dyn std::future::Future<Output = ForwardResult> + Send + 'a>> {
    Box::pin(async move {
        // Single authoritative model override (routed exact /
        // force-default / Dahl whitelist / _atlas_route stripped).
        let body = {
            let cfg = state.config.read().unwrap();
            let dahl_models = cfg
                .provider_config(Some("dahl"))
                .map(|p| p.force_default_exempt_models.clone())
                .unwrap_or_default();
            streaming::enforce_default_model(
                Some(&body),
                &core.provider,
                core.routed_model.as_deref(),
                cfg.force_default(Some(&core.provider)),
                &cfg.default_model(Some(&core.provider)),
                &dahl_models,
            )
            .unwrap_or(body)
        };
        let mut body = body;
        let mut last_error: Option<String> = None;
        let mut last_status: u16 = 502;
        let attempt_cap = {
            let cfg = state.config.read().unwrap();
            cfg.max_retries.max(cfg.empty_response_max_retries.max(0))
        };
        for attempt in 0..=attempt_cap {
            // Snapshot config + select key atomically vs provider switch.
            let (cfg, key, key_idx, is_healthy) = {
                let _gate = state.gate.read().unwrap();
                let cfg = state.config.read().unwrap().clone();
                match core.pool.next_key() {
                    Ok((k, i, h)) => (cfg, k, i, h),
                    Err(()) => {
                        state.telemetry.warn(&format!(
                            "req={rid} no keys available in pool — fast-failing with 503"
                        ));
                        let e = ProxyError::no_keys(&core.provider, core.pool.keyless_mode());
                        return ForwardResult {
                            response: with_rid(e, rid),
                            status: 503,
                            body: None,
                            is_stream: false,
                        };
                    }
                }
            };
            if !is_healthy && attempt == 0 {
                let s = core.pool.stats();
                state.telemetry.warn(&format!(
                    "req={rid} all keys unhealthy (healthy={} cooling={} suspended={}) — fast-failing with 503",
                    s["healthy"], s["cooling"], s["suspended"]
                ));
                let e = ProxyError::all_keys_unhealthy(core.pool.keyless_mode());
                return ForwardResult {
                    response: with_rid(e, rid),
                    status: 503,
                    body: None,
                    is_stream: false,
                };
            }
            let pcfg = match cfg.provider_config(Some(&core.provider)) {
                Ok(p) => p.clone(),
                Err(e) => {
                    return ForwardResult {
                        response: with_rid(ProxyError::new(500, e, "proxy_error").with_code(), rid),
                        status: 500,
                        body: None,
                        is_stream: false,
                    };
                }
            };
            let headers = upstream_headers(&cfg, &pcfg, key.as_deref(), extra_headers);
            let t0 = Instant::now();
            let outcome = if stream {
                Ok(forward_streaming_attempt(
                    state,
                    &cfg,
                    core,
                    &pcfg,
                    url,
                    &body,
                    extra_headers,
                    &headers,
                    key_idx,
                    rid,
                    attempt,
                    kind,
                    trace,
                )
                .await)
            } else {
                forward_nonstream_attempt(
                    state,
                    &cfg,
                    core,
                    &pcfg,
                    url,
                    &body,
                    extra_headers,
                    &headers,
                    key_idx,
                    rid,
                    t0,
                    attempt,
                    trace,
                )
                .await
            };
            match outcome {
                Ok(Attempt::Retry { status }) => {
                    last_status = status;
                    state
                        .telemetry
                        .upstream_retries
                        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    continue;
                }
                Ok(Attempt::RetryBody {
                    status,
                    body: next_body,
                    attempt: retry_attempt,
                    delay,
                }) => {
                    last_status = status;
                    body = next_body;
                    state
                        .telemetry
                        .upstream_retries
                        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    if delay {
                        let secs = streaming::empty_retry_delay(
                            retry_attempt,
                            cfg.empty_retry_backoff_base_seconds,
                        );
                        if secs > 0.0 {
                            tokio::time::sleep(Duration::from_secs_f64(secs)).await;
                        }
                    }
                    continue;
                }
                Ok(Attempt::Done(result)) => {
                    // Dahl trial/prepaid capacity is per model: fall back
                    // to a sibling Dahl names as available, then wait
                    // and cycle. Routed models are exact, never swapped.
                    if core.provider == "dahl"
                        && core.routed_model.is_none()
                        && result.status == 429
                        && result
                            .body
                            .as_ref()
                            .map(|b| streaming::is_capacity_429(429, Some(b)))
                            .unwrap_or(false)
                    {
                        let data = result.body.clone().unwrap_or_default();
                        let current = streaming::body_model(Some(&body));
                        let mut tried = dahl_tried.clone();
                        if !tried.contains(&current) {
                            tried.push(current.clone());
                        }
                        let available = streaming::dahl_available_models(Some(&data));
                        if let Some(next) = available.iter().find(|m| !tried.contains(m)) {
                            state.telemetry.warn(&format!(
                                "req={rid} Dahl model {current} at capacity — falling back to {next}"
                            ));
                            let next_body = streaming::with_body_model(Some(&body), next)
                                .unwrap_or_else(|| body.clone());
                            return forward(
                                state,
                                core,
                                url,
                                next_body,
                                extra_headers,
                                stream,
                                rid,
                                kind,
                                trace,
                                tried,
                                dahl_cycle,
                            )
                            .await;
                        }
                        if dahl_cycle < 5 {
                            let wait =
                                retry_after_of(&header_pairs_from_response(&result.response))
                                    .unwrap_or(10.0)
                                    .clamp(1.0, 30.0);
                            let first = tried.first().cloned().unwrap_or(current);
                            state.telemetry.warn(&format!(
                                "req={rid} Dahl all models at capacity — waiting {wait:.0}s then retrying {first} (cycle {}/6)",
                                dahl_cycle + 2
                            ));
                            tokio::time::sleep(Duration::from_secs_f64(wait)).await;
                            let next_body = streaming::with_body_model(Some(&body), &first)
                                .unwrap_or_else(|| body.clone());
                            return forward(
                                state,
                                core,
                                url,
                                next_body,
                                extra_headers,
                                stream,
                                rid,
                                kind,
                                trace,
                                vec![],
                                dahl_cycle + 1,
                            )
                            .await;
                        }
                    }
                    return result;
                }
                Err(e) => {
                    // Transport error (non-streaming; streaming
                    // connect errors surface as 502 responses).
                    if core.provider == "local" {
                        let base = cfg
                            .provider_config(Some("local"))
                            .map(|p| p.base_url.clone())
                            .unwrap_or_default();
                        let msg = format!(
                            "local endpoint unreachable at {base} — is your local model server running? ({})",
                            e.message
                        );
                        state.telemetry.warn(&format!("req={rid} {msg}"));
                        return ForwardResult {
                            response: json_error_response(
                                502,
                                &msg,
                                "proxy_error",
                                Some(502),
                                Some(rid),
                            ),
                            status: 502,
                            body: None,
                            is_stream: false,
                        };
                    }
                    core.pool.mark_error(key_idx, 599, CountMode::Default, None);
                    last_status = if e.timeout { 504 } else { 502 };
                    last_error = Some(e.message.clone());
                    state.telemetry.warn(&format!(
                        "req={rid} key_idx={key_idx} transport error attempt={}: {}",
                        attempt + 1,
                        e.message
                    ));
                    if attempt >= cfg.max_retries {
                        break;
                    }
                    continue;
                }
            }
        }
        let msg = format!(
            "proxy upstream error after retries: {}",
            last_error.unwrap_or_default()
        );
        state.telemetry.error(&format!("req={rid} {msg}"));
        state
            .telemetry
            .errors
            .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        ForwardResult {
            response: json_error_response(
                last_status,
                &msg,
                "proxy_error",
                Some(last_status),
                Some(rid),
            ),
            status: last_status,
            body: None,
            is_stream: false,
        }
    })
}

fn header_pairs_from_response(resp: &Response) -> Vec<(String, String)> {
    resp.headers()
        .iter()
        .filter_map(|(k, v)| {
            v.to_str()
                .ok()
                .map(|v| (k.as_str().to_string(), v.to_string()))
        })
        .collect()
}

// ---------------------------------------------------------------------------
// Inference routes (proxy/routes.py + proxy/responses_api.py)
// ---------------------------------------------------------------------------

fn client_headers(headers: &HeaderMap) -> Vec<(String, String)> {
    headers
        .iter()
        .filter_map(|(k, v)| {
            v.to_str()
                .ok()
                .map(|v| (k.as_str().to_string(), v.to_string()))
        })
        .collect()
}

/// Everything Python's prepare_* read from config globals, resolved
/// for the effective (possibly routed) provider.
fn prepare_options(
    state: &Arc<AppState>,
    cfg: &Config,
    provider: &str,
    routed_model: Option<&str>,
    client_model: &str,
    reasoning_override: Option<&str>,
    headers: &HeaderMap,
) -> translation::PrepareOptions {
    let pcfg = cfg.provider_config(Some(provider)).ok();
    let default_model = cfg.default_model(Some(provider));
    // Reasoning mode cache key: routed or client model or default,
    // resolved before force-default (translation_pkg/responses.py).
    let cache_model =
        routed_model
            .filter(|m| !m.is_empty())
            .unwrap_or(if client_model.is_empty() {
                &default_model
            } else {
                client_model
            });
    let reasoning_mode = state.reasoning_cache.lock().unwrap().resolve(
        provider,
        cache_model,
        reasoning_override,
        &cfg.reasoning_mode,
    );
    translation::PrepareOptions {
        provider: provider.to_string(),
        routed_model: routed_model.map(|m| m.to_string()),
        default_model,
        force_default_model: cfg.force_default(Some(provider)),
        reasoning_mode,
        strict_param_compat: pcfg.map(|p| p.strict_param_compat).unwrap_or(false),
        harness: Some(translation::detect_harness(&client_headers(headers))),
        system_override: translation::SystemOverrideOptions {
            override_text: cfg.system_prompt_override.clone(),
            reinforcement_enabled: cfg.system_prompt_reinforcement_enabled,
            strip_harness: cfg.system_prompt_strip_harness,
            keep_developer: cfg.system_prompt_keep_developer,
            keep_midsystem: cfg.system_prompt_keep_midsystem,
        },
        max_input_tokens: cfg.max_input_tokens,
    }
}

/// routes._dump_payload: opt-in payload dumps, 0700 dir, 0600 files,
/// oldest pruned past the cap. Never raises into the data plane.
fn dump_payload(state: &Arc<AppState>, cfg: &Config, rid: &str, tag: &str, body: &Value) {
    if !cfg.save_payload_files {
        return;
    }
    use std::os::unix::fs::PermissionsExt;
    let safe_rid: String = rid
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(64)
        .collect();
    let safe_rid = if safe_rid.is_empty() {
        "unknown".to_string()
    } else {
        safe_rid
    };
    let safe_tag: String = tag
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || *c == '_' || *c == '-')
        .take(16)
        .collect();
    let dir = std::path::Path::new(&cfg.payload_dir);
    let _ = std::fs::create_dir_all(dir);
    let _ = std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700));
    if cfg.payload_max_bytes > 0 {
        if let Ok(entries) = std::fs::read_dir(dir) {
            let mut files: Vec<(std::time::SystemTime, std::path::PathBuf, u64)> = Vec::new();
            let mut total: u64 = 0;
            for entry in entries.flatten() {
                if entry.file_name().to_string_lossy().starts_with("payload_") {
                    if let Ok(meta) = entry.metadata() {
                        total += meta.len();
                        files.push((
                            meta.modified().unwrap_or(std::time::UNIX_EPOCH),
                            entry.path(),
                            meta.len(),
                        ));
                    }
                }
            }
            files.sort();
            for (_, path, size) in files {
                if total <= cfg.payload_max_bytes as u64 {
                    break;
                }
                if std::fs::remove_file(&path).is_ok() {
                    total -= size;
                }
            }
        }
    }
    let path = dir.join(format!("payload_{safe_rid}{safe_tag}.json"));
    let text = serde_json::to_string_pretty(body).unwrap_or_default();
    let written = (|| -> std::io::Result<u64> {
        use std::io::Write;
        let mut opts = std::fs::OpenOptions::new();
        opts.write(true).create(true).truncate(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            opts.mode(0o600);
        }
        let mut f = opts.open(&path)?;
        f.write_all(text.as_bytes())?;
        Ok(text.len() as u64)
    })();
    if let Ok(n) = written {
        state.telemetry.info(&format!(
            "req={rid} payload_saved {} ({n} bytes)",
            path.display()
        ));
    }
}

/// Read + parse a JSON object body with the request-size cap.
/// 413 carries no x-request-id (body-cap middleware shape).
async fn read_json_body(state: &Arc<AppState>, body: Body, rid: &str) -> Result<Value, Response> {
    let max_bytes = state.config.read().unwrap().max_request_bytes;
    let limit = if max_bytes > 0 {
        (max_bytes as usize).saturating_add(1)
    } else {
        usize::MAX
    };
    let bytes = match axum::body::to_bytes(body, limit).await {
        Ok(b) => b,
        Err(_) => {
            return Err(ProxyError::body_too_large().into_response());
        }
    };
    if max_bytes > 0 && bytes.len() as i64 > max_bytes {
        return Err(ProxyError::body_too_large().into_response());
    }
    let value: Value = match serde_json::from_slice(&bytes) {
        Ok(v) => v,
        Err(_) => return Err(with_rid(ProxyError::invalid_json(), rid)),
    };
    if !value.is_object() {
        return Err(with_rid(ProxyError::body_must_be_object(), rid));
    }
    Ok(value)
}

fn extract_route_or_error(
    state: &Arc<AppState>,
    peer: SocketAddr,
    headers: &HeaderMap,
    body: &mut Value,
    rid: &str,
) -> Result<Option<AtlasRoute>, Response> {
    let (token, providers) = {
        let cfg = state.config.read().unwrap();
        (cfg.api_token.clone(), cfg.providers.clone())
    };
    routing::extract_route(Some(peer.ip()), headers, &token, &providers, body)
        .map_err(|e| with_rid(e, rid))
}

async fn chat_completions(
    State(state): State<Arc<AppState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let rid = request_id(&headers);
    let mut body = match read_json_body(&state, body, &rid).await {
        Ok(v) => v,
        Err(r) => return r,
    };
    let route = match extract_route_or_error(&state, peer, &headers, &mut body, &rid) {
        Ok(r) => r,
        Err(r) => return r,
    };
    let core = match &route {
        Some(r) => Core::for_route(&state, r),
        None => Core::global(&state),
    };
    let cfg = state.config.read().unwrap().clone();
    let provider = core.provider.clone();
    let routed_model = core.routed_model.clone();
    let client_model = body
        .get("model")
        .and_then(|m| m.as_str())
        .unwrap_or("")
        .to_string();
    let original_body = body.clone();
    let opts = prepare_options(
        &state,
        &cfg,
        &provider,
        routed_model.as_deref(),
        &client_model,
        None,
        &headers,
    );
    let prepared = translation::prepare_chat_body(&body, &opts);
    let stream = prepared
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    dump_payload(&state, &cfg, &rid, "", &prepared);
    let trace = Arc::new(Mutex::new(state.telemetry.trace(&rid)));
    trace.lock().unwrap().start(
        &state.telemetry,
        "openai",
        prepared.get("model").and_then(|m| m.as_str()),
        "chat/completions",
        stream,
    );
    let extra = providers::attribution_headers(
        &client_headers(&headers),
        route.as_ref().map(|r| r.provider.as_str()),
    );
    let url = cfg.chat_url(Some(&provider));
    let payload = serde_json::to_vec(&prepared).unwrap_or_default();
    let kind = ClientStream::Passthrough;
    let mut result = forward(
        &state,
        &core,
        &url,
        payload,
        &extra,
        stream,
        &rid,
        &kind,
        &trace,
        vec![],
        0,
    )
    .await;
    // Self-healing retry: duplicate reasoning_content 400 rebuilds in
    // strip mode once and caches the rejection for this model.
    if !stream
        && result.status == 400
        && result
            .body
            .as_ref()
            .map(|b| streaming::is_duplicate_reasoning_error(b))
            .unwrap_or(false)
    {
        let model = prepared
            .get("model")
            .and_then(|m| m.as_str())
            .filter(|m| !m.is_empty())
            .map(|m| m.to_string())
            .or_else(|| routed_model.clone())
            .unwrap_or_else(|| cfg.default_model(Some(&provider)));
        state
            .reasoning_cache
            .lock()
            .unwrap()
            .note_reasoning_rejected(&provider, &model);
        let opts = prepare_options(
            &state,
            &cfg,
            &provider,
            routed_model.as_deref(),
            &client_model,
            Some("strip"),
            &headers,
        );
        let prepared = translation::prepare_chat_body(&original_body, &opts);
        let payload = serde_json::to_vec(&prepared).unwrap_or_default();
        result = forward(
            &state,
            &core,
            &url,
            payload,
            &extra,
            stream,
            &rid,
            &kind,
            &trace,
            vec![],
            0,
        )
        .await;
    }
    route_headers(result.response, route.as_ref())
}

async fn messages(
    State(state): State<Arc<AppState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let rid = request_id(&headers);
    let mut body = match read_json_body(&state, body, &rid).await {
        Ok(v) => v,
        Err(r) => return r,
    };
    let route = match extract_route_or_error(&state, peer, &headers, &mut body, &rid) {
        Ok(r) => r,
        Err(r) => return r,
    };
    let core = match &route {
        Some(r) => Core::for_route(&state, r),
        None => Core::global(&state),
    };
    let cfg = state.config.read().unwrap().clone();
    let provider = core.provider.clone();
    let routed_model = core.routed_model.clone();
    let openai_compat = cfg
        .provider_config(Some(&provider))
        .map(|p| p.is_openai_compatible())
        .unwrap_or(false);
    let client_model = body
        .get("model")
        .and_then(|m| m.as_str())
        .unwrap_or("")
        .to_string();
    let original_body = body.clone();
    let prepare = |body: &Value, reasoning_override: Option<&str>| -> Value {
        let opts = prepare_options(
            &state,
            &cfg,
            &provider,
            routed_model.as_deref(),
            &client_model,
            reasoning_override,
            &headers,
        );
        if openai_compat {
            translation::prepare_chat_body(body, &opts)
        } else {
            translation::prepare_messages_body(body, &opts)
        }
    };
    let mut prepared = prepare(&body, None);
    let stream = prepared
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    dump_payload(&state, &cfg, &rid, "_messages", &prepared);
    let trace = Arc::new(Mutex::new(state.telemetry.trace(&rid)));
    trace.lock().unwrap().start(
        &state.telemetry,
        "anthropic",
        prepared.get("model").and_then(|m| m.as_str()),
        "messages",
        stream,
    );
    let mut extra = providers::attribution_headers(
        &client_headers(&headers),
        route.as_ref().map(|r| r.provider.as_str()),
    );
    if !openai_compat {
        extra.extend(providers::anthropic_headers(&client_headers(&headers)));
    }
    let url = if openai_compat {
        cfg.chat_url(Some(&provider))
    } else {
        cfg.messages_url(Some(&provider))
    };
    let kind = if openai_compat {
        ClientStream::Anthropic {
            model: routed_model
                .clone()
                .or_else(|| {
                    prepared
                        .get("model")
                        .and_then(|m| m.as_str())
                        .map(|m| m.to_string())
                })
                .unwrap_or_else(|| cfg.default_model(Some(&provider))),
        }
    } else {
        ClientStream::Passthrough
    };
    let payload = serde_json::to_vec(&prepared).unwrap_or_default();
    let mut result = forward(
        &state,
        &core,
        &url,
        payload,
        &extra,
        stream,
        &rid,
        &kind,
        &trace,
        vec![],
        0,
    )
    .await;
    if !stream
        && result.status == 400
        && result
            .body
            .as_ref()
            .map(|b| streaming::is_duplicate_reasoning_error(b))
            .unwrap_or(false)
    {
        let model = prepared
            .get("model")
            .and_then(|m| m.as_str())
            .filter(|m| !m.is_empty())
            .map(|m| m.to_string())
            .or_else(|| routed_model.clone())
            .unwrap_or_else(|| cfg.default_model(Some(&provider)));
        state
            .reasoning_cache
            .lock()
            .unwrap()
            .note_reasoning_rejected(&provider, &model);
        prepared = prepare(&original_body, Some("strip"));
        let payload = serde_json::to_vec(&prepared).unwrap_or_default();
        result = forward(
            &state,
            &core,
            &url,
            payload,
            &extra,
            stream,
            &rid,
            &kind,
            &trace,
            vec![],
            0,
        )
        .await;
    }
    if openai_compat && !stream && result.status < 400 {
        // Convert the OpenAI response to Anthropic shape; an empty
        // conversion is a failed turn, never a silent content:[].
        if let Some(data) = result
            .body
            .as_ref()
            .and_then(|b| serde_json::from_slice::<Value>(b).ok())
        {
            let anthropic = translation::openai_response_to_anthropic(&data, &rid);
            let usable = anthropic
                .get("content")
                .and_then(|c| c.as_array())
                .map(|blocks| {
                    blocks.iter().any(|b| {
                        let t = b.get("type").and_then(|v| v.as_str()).unwrap_or("");
                        matches!(t, "text" | "thinking" | "tool_use" | "redacted_thinking")
                            && (b
                                .get("text")
                                .and_then(|v| v.as_str())
                                .map(|s| !s.is_empty())
                                .unwrap_or(false)
                                || b.get("thinking")
                                    .and_then(|v| v.as_str())
                                    .map(|s| !s.is_empty())
                                    .unwrap_or(false)
                                || t == "tool_use")
                    })
                })
                .unwrap_or(false);
            if !usable {
                state.telemetry.warn(&format!(
                    "req={rid} anthropic empty-content response — returning 502"
                ));
                return route_headers(with_rid(ProxyError::empty_upstream(), &rid), route.as_ref());
            }
            let mut out = Response::new(Body::from(
                serde_json::to_vec(&anthropic).unwrap_or_default(),
            ));
            *out.status_mut() = StatusCode::from_u16(result.status).unwrap_or(StatusCode::OK);
            // Upstream headers minus content-length (routes.py).
            for (name, value) in header_pairs_from_response(&result.response) {
                if name.eq_ignore_ascii_case("content-length") {
                    continue;
                }
                if let (Ok(n), Ok(v)) = (
                    axum::http::HeaderName::from_bytes(name.as_bytes()),
                    HeaderValue::from_str(&value),
                ) {
                    out.headers_mut().insert(n, v);
                }
            }
            out.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/json"),
            );
            return route_headers(out, route.as_ref());
        }
    }
    route_headers(result.response, route.as_ref())
}

async fn responses_api(
    State(state): State<Arc<AppState>>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let rid = request_id(&headers);
    let body = match read_json_body(&state, body, &rid).await {
        Ok(v) => v,
        Err(r) => return r,
    };
    // NOTE: no _atlas_route extraction here (Python gap, preserved):
    // the global provider serves, attribution is always OpenRouter's,
    // and enforce-default-model strips the field upstream.
    let core = Core::global(&state);
    let cfg = state.config.read().unwrap().clone();
    let provider = core.provider.clone();
    let client_model = body
        .get("model")
        .and_then(|m| m.as_str())
        .unwrap_or("")
        .to_string();
    let opts = prepare_options(&state, &cfg, &provider, None, &client_model, None, &headers);
    let converted = responses::prepare_responses_body(&body, &opts);
    let prepared = converted.body;
    let stream = prepared
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    dump_payload(&state, &cfg, &rid, "", &prepared);
    let trace = Arc::new(Mutex::new(state.telemetry.trace(&rid)));
    trace.lock().unwrap().start(
        &state.telemetry,
        "openai",
        prepared.get("model").and_then(|m| m.as_str()),
        "responses",
        stream,
    );
    let extra = providers::openrouter_attribution_headers(&client_headers(&headers));
    let url = cfg.chat_url(Some(&provider));
    let model_value = prepared.get("model").cloned().unwrap_or(Value::Null);
    let kind = ClientStream::Responses {
        model: model_value.clone(),
        tool_meta: converted.tool_meta.clone(),
        custom_tools: converted.original_custom_tools.clone(),
    };
    let payload = serde_json::to_vec(&prepared).unwrap_or_default();
    let result = forward(
        &state,
        &core,
        &url,
        payload,
        &extra,
        stream,
        &rid,
        &kind,
        &trace,
        vec![],
        0,
    )
    .await;
    if result.is_stream {
        return result.response;
    }
    // Non-streaming: translate to a Responses object; upstream errors
    // pass through untouched.
    if result.status == 200 {
        if let Some(data) = result
            .body
            .as_ref()
            .and_then(|b| serde_json::from_slice::<Value>(b).ok())
        {
            if let Some(translated) = responses::chat_response_to_responses(
                &data,
                &rid,
                Some(&model_value),
                &converted.tool_meta,
                &converted.original_custom_tools,
            ) {
                let mut out = Json(translated).into_response();
                if let Ok(v) = HeaderValue::from_str(&rid) {
                    out.headers_mut().insert("x-request-id", v);
                }
                return out;
            }
        }
    }
    result.response
}

pub fn router(state: Arc<AppState>) -> Router {
    Router::new()
        .route("/", get(root))
        .route("/health", get(health))
        .route("/health/keys", get(health_keys))
        .route("/stats", get(stats))
        .route("/v1/models", get(models))
        .route("/models", get(models))
        .route("/v1/chat/completions", post(chat_completions))
        .route("/chat/completions", post(chat_completions))
        .route("/v1/messages", post(messages))
        .route("/messages", post(messages))
        .route("/v1/responses", post(responses_api))
        .fallback(not_found)
        .method_not_allowed_fallback(method_not_allowed)
        .layer(middleware::from_fn_with_state(
            state.clone(),
            gate_middleware,
        ))
        .with_state(state)
}

// ---------------------------------------------------------------------------
// Startup + 5s reload loop + prewarm (proxy/main.py lifespan,
// _reload_keys_periodically, ProxyCore._prewarm_loop)
// ---------------------------------------------------------------------------
#[cfg(unix)]
fn shuffle_key_file(path: &str) {
    use std::os::unix::fs::PermissionsExt;
    let text = match std::fs::read_to_string(path) {
        Ok(t) => t,
        Err(_) => return,
    };
    let mut lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    let mut seed = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(1)
        | 1;
    for i in (1..lines.len()).rev() {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        lines.swap(i, (seed % (i as u64 + 1)) as usize);
    }
    let tmp = format!("{path}.tmp");
    // Owner-only temp file: os.replace carries its mode onto the key
    // file, which must never become world-readable.
    let written = (|| -> std::io::Result<()> {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tmp)?;
        f.write_all((lines.join("\n") + "\n").as_bytes())
    })();
    if written.is_ok() && std::fs::rename(&tmp, path).is_ok() {
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
}
#[cfg(not(unix))]
fn shuffle_key_file(_path: &str) {}

async fn reload_loop(state: Arc<AppState>) {
    let mut last_override_mtime: Option<std::time::SystemTime> = None;
    let mut last_fingerprint: Option<(String, Vec<String>)> = None;
    loop {
        tokio::time::sleep(Duration::from_secs(5)).await;
        // System prompt override hot-reload.
        {
            let file = state
                .config
                .read()
                .unwrap()
                .system_prompt_override_file
                .clone();
            if let Ok(meta) = std::fs::metadata(&file) {
                if let Ok(mtime) = meta.modified() {
                    if last_override_mtime.map(|t| mtime > t).unwrap_or(true) {
                        last_override_mtime = Some(mtime);
                        let mut cfg = state.config.write().unwrap();
                        let before = cfg.system_prompt_override.len();
                        let new = cfg.reload_system_prompt_override();
                        if new.len() != before {
                            state.telemetry.info(&format!(
                                "System prompt override hot-reloaded ({before} → {} chars)",
                                new.len()
                            ));
                        }
                    }
                }
            }
        }
        // Provider/model hot-switch: config flip + pool swap under the
        // write gate so no request pairs one provider's key with
        // another's upstream.
        {
            let _gate = state.gate.write().unwrap();
            let mut cfg = state.config.write().unwrap();
            let outcome = cfg.reload_runtime_provider();
            if outcome.changed {
                let pcfg = cfg.provider_config(None).cloned();
                let (keys, keyless) = match pcfg {
                    Ok(p) if !p.requires_key => (vec![], true),
                    Ok(p) => {
                        let mut keys =
                            load_keys(&p.key_file, Some(&outcome.provider), &cfg.providers);
                        if keys.is_empty() && outcome.provider == "openrouter" {
                            keys = load_keys(
                                &cfg.fallback_key_file,
                                Some("openrouter"),
                                &cfg.providers,
                            );
                        }
                        (keys, false)
                    }
                    Err(_) => (vec![], false),
                };
                state.pool.swap_provider(&keys, keyless);
                last_fingerprint = None;
                state.telemetry.info(&format!(
                    "Hot-switched to {}/{} (keys={}, keyless={}) — no restart",
                    outcome.provider,
                    outcome.model,
                    state.pool.stats()["total"],
                    if keyless { "True" } else { "False" }
                ));
            }
        }
        if state.pool.keyless_mode() {
            continue;
        }
        let (key_file, provider, providers, fallback) = {
            let cfg = state.config.read().unwrap();
            match cfg.provider_config(None) {
                Ok(p) => (
                    p.key_file.clone(),
                    cfg.provider.clone(),
                    cfg.providers.clone(),
                    cfg.fallback_key_file.clone(),
                ),
                Err(_) => continue,
            }
        };
        if !std::path::Path::new(&key_file).exists() {
            continue;
        }
        let mut new_keys = load_keys(&key_file, Some(&provider), &providers);
        if new_keys.is_empty() && provider == "openrouter" {
            new_keys = load_keys(&fallback, Some("openrouter"), &providers);
        }
        let fingerprint = (key_file.clone(), new_keys.clone());
        if last_fingerprint.as_ref() == Some(&fingerprint) {
            continue;
        }
        last_fingerprint = Some(fingerprint);
        if !new_keys.is_empty() && new_keys != state.pool.key_strings() {
            let old = state.pool.total();
            let (added, removed, kept) = state.pool.reload_keys(&new_keys);
            state.telemetry.info(&format!(
                "Reloaded keys from {key_file} ({old} → {} keys, +{added}/-{removed}/={kept} kept)",
                state.pool.total()
            ));
        }
    }
}

/// ProxyCore._prewarm_loop: first after 2s, then PREWARM_INTERVAL;
/// GET the provider models URL with a pool key, failures non-fatal.
async fn prewarm_loop(state: Arc<AppState>) {
    tokio::time::sleep(Duration::from_secs(2)).await;
    loop {
        let (cfg, provider) = {
            let cfg = state.config.read().unwrap().clone();
            let provider = cfg.provider.clone();
            (cfg, provider)
        };
        if let Ok(pcfg) = cfg.provider_config(Some(&provider)) {
            let pcfg = pcfg.clone();
            let headers = if state.pool.keyless_mode() {
                upstream_headers(&cfg, &pcfg, None, &[])
            } else if state.pool.total() == 0 {
                state
                    .telemetry
                    .warn("Skipping TLS prewarm - no keys available yet");
                vec![]
            } else {
                match state.pool.next_key() {
                    Ok((key, _, _)) => providers::auth_headers(&pcfg, key.as_deref()),
                    Err(()) => vec![],
                }
            };
            if state.pool.keyless_mode() || state.pool.total() > 0 {
                let mut req = state
                    .client
                    .get(pcfg.models_url())
                    .timeout(Duration::from_secs(10));
                for (name, value) in &headers {
                    req = req.header(name.as_str(), value.as_str());
                }
                match req.send().await {
                    Ok(resp) => {
                        let _ = resp.bytes().await;
                    }
                    Err(e) => {
                        state
                            .telemetry
                            .warn(&format!("Pre-warm failed (non-fatal): {e}"));
                    }
                }
            }
        }
        let interval = cfg.prewarm_interval.max(1.0);
        tokio::time::sleep(Duration::from_secs_f64(interval)).await;
    }
}

#[tokio::main]
async fn main() {
    let cfg = Config::from_env();
    // Fail-closed bind guard (proxy/main.py): non-loopback + no token
    // would hand pooled keys to anyone who can reach the port.
    if !is_loopback_bind(&cfg.listen_host) && cfg.api_token.is_empty() {
        eprintln!(
            "refusing to bind proxy on non-loopback LISTEN_HOST={:?} without ATLAS_API_TOKEN: \
             the proxy serves pooled upstream keys and would be unauthenticated. \
             Set ATLAS_API_TOKEN or bind 127.0.0.1.",
            cfg.listen_host
        );
        std::process::exit(1);
    }
    let keyless = cfg
        .provider_config(None)
        .map(|p| !p.requires_key)
        .unwrap_or(false);
    if !keyless {
        if let Ok(p) = cfg.provider_config(None) {
            shuffle_key_file(&p.key_file);
        }
    }
    // bound_port record for health checks (best-effort).
    let _ = std::fs::create_dir_all(&cfg.data_dir);
    let _ = std::fs::write(cfg.data_dir.join("bound_port"), cfg.listen_port.to_string());

    let (host, port, provider, model, force) = (
        cfg.listen_host.clone(),
        cfg.listen_port,
        cfg.provider.clone(),
        cfg.default_model(None),
        cfg.force_default(None),
    );
    let state = build_state(cfg);
    if keyless {
        state.telemetry.info(&format!(
            "Keyless provider {provider} — no API keys required (mode=keyless)"
        ));
    } else {
        let total = state.pool.stats()["total"].as_u64().unwrap_or(0);
        if total == 0 {
            let (key_file, prefix) = {
                let cfg = state.config.read().unwrap();
                cfg.provider_config(None)
                    .map(|p| (p.key_file.clone(), p.key_prefix.clone()))
                    .unwrap_or_default()
            };
            state.telemetry.warn(&format!(
                "No keys found yet. Expected file: {key_file} (one {prefix} key per line). Proxy will start and auto-load keys as they become available."
            ));
        } else {
            state.telemetry.info(&format!(
                "Loaded {total} {provider} keys (mode=partial_sticky)"
            ));
        }
    }
    if !state.config.read().unwrap().api_token.is_empty() {
        state
            .telemetry
            .info("auth gate enabled: non-loopback clients must present ATLAS_API_TOKEN");
    }
    let stats = state.pool.stats();
    state.telemetry.info(&format!(
        "Proxy listening on http://{host}:{port}  (keys={}, healthy={}, provider={provider}, default_model={model}, force={})",
        stats["total"],
        stats["healthy"],
        if force { "True" } else { "False" }
    ));

    tokio::spawn(reload_loop(state.clone()));
    tokio::spawn(prewarm_loop(state.clone()));
    let addr: SocketAddr = format!("{host}:{port}")
        .parse()
        .unwrap_or_else(|_| SocketAddr::from(([127, 0, 0, 1], port)));
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .unwrap_or_else(|e| panic!("bind {addr}: {e}"));
    axum::serve(
        listener,
        router(state.clone()).into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(async {
        let _ = tokio::signal::ctrl_c().await;
    })
    .await
    .expect("proxy server");
    state.telemetry.info("Shutdown complete");
}

#[cfg(test)]
mod tests {
    use super::*;

    async fn spawn(app: Router) -> String {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(
                listener,
                app.into_make_service_with_connect_info::<SocketAddr>(),
            )
            .await
            .unwrap();
        });
        format!("http://{addr}")
    }

    fn test_state(provider: &str) -> Arc<AppState> {
        let dir = std::env::temp_dir().join(format!(
            "atlas-proxy-main-{}-{provider}",
            std::process::id()
        ));
        let mut cfg = Config::load(dir);
        cfg.provider = provider.into();
        cfg.api_token = String::new();
        cfg.system_prompt_override = String::new();
        build_state(cfg)
    }

    #[tokio::test]
    async fn read_only_routes_match_python_shapes() {
        let base = spawn(router(test_state("kilo"))).await;
        let c = reqwest::Client::new();
        let root: Value = c
            .get(format!("{base}/"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(root["service"], "OpenRouter Translation Proxy");
        assert_eq!(root["version"], "0.6.0");
        assert_eq!(root["provider"], "kilo");
        assert_eq!(root["keyless"], true);
        let health: Value = c
            .get(format!("{base}/health"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(health["status"], "ok");
        assert_eq!(health["keys"]["keyless"], true);
        let models: Value = c
            .get(format!("{base}/v1/models"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(models["data"][0]["id"], "claude-opus-5");
        assert_eq!(models["data"].as_array().unwrap().len(), 6);
        let stats: Value = c
            .get(format!("{base}/stats"))
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap();
        assert_eq!(stats["total_keys"], 1);
        // FastAPI 404/405 detail shapes
        let r = c.get(format!("{base}/nope")).send().await.unwrap();
        assert_eq!(r.status(), 404);
        assert_eq!(r.json::<Value>().await.unwrap()["detail"], "Not Found");
        let r = c
            .get(format!("{base}/v1/chat/completions"))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 405);
        assert_eq!(
            r.json::<Value>().await.unwrap()["detail"],
            "Method Not Allowed"
        );
        // invalid json + non-object body shapes
        let r = c
            .post(format!("{base}/v1/chat/completions"))
            .body("nope")
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 400);
        assert_eq!(
            r.json::<Value>().await.unwrap()["error"]["message"],
            "invalid json"
        );
        let r = c
            .post(format!("{base}/v1/chat/completions"))
            .body("[1]")
            .send()
            .await
            .unwrap();
        assert_eq!(
            r.json::<Value>().await.unwrap()["error"]["message"],
            "body must be object"
        );
    }

    #[tokio::test]
    async fn chat_forwards_translated_with_forced_model_and_route_headers() {
        // Mock upstream echoing the model + messages it received.
        let upstream = Router::new().route(
            "/v1/chat/completions",
            post(|Json(b): Json<Value>| async move {
                Json(json!({
                    "id": "x", "model": b["model"],
                    "choices": [{"message": {"role": "assistant", "content": "hi"},
                                 "finish_reason": "stop"}],
                    "echo_messages": b["messages"],
                }))
            }),
        );
        let up = spawn(upstream).await;
        let dir = std::env::temp_dir().join(format!("atlas-proxy-fwd-{}", std::process::id()));
        let mut cfg = Config::load(dir);
        cfg.provider = "local".into();
        cfg.api_token = String::new();
        cfg.system_prompt_override = String::new();
        cfg.providers.get_mut("local").unwrap().base_url = format!("{up}/v1");
        cfg.providers.get_mut("local").unwrap().default_model = "local-model".into();
        // resolved default model follows provider default here
        let base = spawn(router(build_state(cfg))).await;
        let c = reqwest::Client::new();
        let r = c
            .post(format!("{base}/v1/chat/completions"))
            .json(&json!({"model": "client-model",
                          "messages": [{"role": "user", "content": "hi"}]}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 200);
        assert!(r.headers().contains_key("x-request-id"));
        let v: Value = r.json().await.unwrap();
        assert_eq!(
            v["model"], "local-model",
            "force-default replaces client model"
        );
        // routed request: exact provider/model + telemetry headers
        let r = c
            .post(format!("{base}/v1/chat/completions"))
            .json(
                &json!({"_atlas_route": {"provider": "local", "model": "routed/m"},
                          "model": "x",
                          "messages": [{"role": "user", "content": "hi"}]}),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(r.headers()["x-atlas-provider"], "local");
        assert_eq!(r.headers()["x-atlas-model"], "routed/m");
        assert_eq!(r.json::<Value>().await.unwrap()["model"], "routed/m");
        // messages on openai-compat local: Anthropic in, Anthropic out
        let r = c
            .post(format!("{base}/v1/messages"))
            .json(&json!({"model": "x", "max_tokens": 64,
                          "messages": [{"role": "user", "content": "hi"}]}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 200);
        let v: Value = r.json().await.unwrap();
        assert_eq!(v["type"], "message");
        assert_eq!(v["content"][0]["text"], "hi");
        // responses: converted to chat upstream, Responses object out,
        // _atlas_route ignored (global provider serves)
        let r = c
            .post(format!("{base}/v1/responses"))
            .json(&json!({"model": "x", "input": "hi",
                          "_atlas_route": {"provider": "nvidia", "model": "nope"}}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 200);
        let v: Value = r.json().await.unwrap();
        assert_eq!(v["object"], "response");
        assert_eq!(v["output"][0]["content"][0]["text"], "hi");
    }

    #[tokio::test]
    async fn no_keys_fast_fails_503() {
        let dir = std::env::temp_dir().join(format!("atlas-proxy-nokeys-{}", std::process::id()));
        let mut cfg = Config::load(dir);
        cfg.provider = "openrouter".into();
        cfg.api_token = String::new();
        cfg.providers.get_mut("openrouter").unwrap().key_file = "/nonexistent/keys.txt".into();
        cfg.fallback_key_file = "/nonexistent/keys.txt".into();
        let base = spawn(router(build_state(cfg))).await;
        let r = reqwest::Client::new()
            .post(format!("{base}/v1/chat/completions"))
            .json(&json!({"messages": [{"role": "user", "content": "hi"}]}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 503);
        let v: Value = r.json().await.unwrap();
        assert_eq!(v["error"]["type"], "proxy_error");
        assert_eq!(v["error"]["code"], 503);
    }
}
