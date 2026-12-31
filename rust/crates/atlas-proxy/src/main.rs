//! Atlas proxy daemon — Rust port of proxy/main.py + proxy/routes.py
//! (core lane). Python remains the reference until coordinator cutover;
//! this binary binds the same LISTEN_HOST/LISTEN_PORT (default
//! 127.0.0.1:8788) and serves the same routes/shapes.
//!
//! ## Lane B modules (declared, not yet present on this branch)
//! The following modules are owned by Lane B and are `cfg(any())`-gated
//! until they land, so this branch builds/tests standalone. Coordinator:
//! drop the cfg attributes when merging Lane B. Expected interfaces
//! (types defined in Lane A modules to avoid cycles):
//!
//! - `providers`: `pub fn build_providers(data_dir: &Path)
//!   -> BTreeMap<String, config::ProviderConfig>` (replaces
//!   `config::builtin_providers`), `pub fn normalize_provider(&str)
//!   -> String`, `pub fn auth_headers(&ProviderConfig, Option<&str>)
//!   -> Vec<(&'static str, String)>`, local-config load/save
//!   (`load_local_config`, `save_custom_local_config`,
//!   `save_managed_local_config`, `set_active_local_source`).
//! - `translation`: `pub fn prepare_chat_body(body: Value, ctx:
//!   &TranslationCtx) -> Value`, `pub fn prepare_messages_body(...)`,
//!   `pub fn openai_response_to_anthropic(&Value, model: &str) -> Value`,
//!   SSE frame conversion `openai_sse_to_anthropic_sse`, reasoning
//!   repair helpers. Called by chat/messages handlers before forward;
//!   until then bodies forward untranslated (native-messages and
//!   chat/completions shapes are already correct; Anthropic->OpenAI
//!   translation for openai-compatible providers is the gap).
//! - `streaming`: `pub async fn forward_streaming(state, req:
//!   ForwardRequest) -> Response` owning first-byte/idle timeouts,
//!   keepalives, empty-stream probe/retry. Until then main.rs does a
//!   basic pass-through stream with pre-first-byte status retries.
//! - `responses`: `pub fn router() -> Router<Arc<AppState>>` serving
//!   POST /v1/responses (proxy/responses_api.py). Until then that route
//!   returns a 501 proxy_error instead of Python's translation.

mod auth;
mod config;
mod errors;
mod keypool;
mod routing;
mod telemetry;

#[cfg(any())]
mod providers {} // Lane B: replace stub with file module when providers.rs lands
#[cfg(any())]
mod responses {} // Lane B: replace stub with file module when responses.rs lands
#[cfg(any())]
mod streaming {} // Lane B: replace stub with file module when streaming.rs lands
#[cfg(any())]
mod translation {} // Lane B: replace stub with file module when translation.rs lands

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
use serde_json::{json, Value};

use config::{auth_headers, is_loopback_bind, Config};
use errors::ProxyError;
use keypool::{load_keys, CountMode, KeyPool, KeyPoolParams};
use routing::AtlasRoute;
use telemetry::{request_id, Telemetry};

pub struct AppState {
    pub config: RwLock<Config>,
    pub pool: Arc<KeyPool>,
    routed_pools: Mutex<HashMap<String, Arc<KeyPool>>>,
    /// Read-held while (config snapshot + key selection) pair up;
    /// write-held by the reload loop during provider flip + pool swap,
    /// mirroring Python's synchronous no-await switch block.
    gate: RwLock<()>,
    pub client: reqwest::Client,
    pub telemetry: Telemetry,
}

impl AppState {
    fn pool_for_route(&self, provider: &str) -> Arc<KeyPool> {
        let mut cache = self.routed_pools.lock().unwrap();
        if let Some(p) = cache.get(provider) {
            return p.clone();
        }
        let cfg = self.config.read().unwrap();
        let pool = build_pool(&cfg, provider);
        cache.insert(provider.to_string(), pool.clone());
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
        .pool_max_idle_per_host(cfg.max_keepalive_connections.max(0) as usize)
        .pool_idle_timeout(Duration::from_secs_f64(cfg.keepalive_expiry.max(0.0)))
        .build()
        .unwrap_or_else(|_| reqwest::Client::new());
    Arc::new(AppState {
        config: RwLock::new(cfg),
        pool,
        routed_pools: Mutex::new(HashMap::new()),
        gate: RwLock::new(()),
        client,
        telemetry: Telemetry::from_env(),
    })
}

// ---------------------------------------------------------------------------
// Middleware: auth gate + CORS (proxy/main.py order: CORS outer, body cap
// and auth gate inside; body cap is enforced in handlers via to_bytes).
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
    let origin = req
        .headers()
        .get(header::ORIGIN)
        .and_then(|v| v.to_str().ok())
        .map(|s| s.to_string());
    let cors_allowed = origin
        .as_ref()
        .map(|o| cors_origins.contains(o))
        .unwrap_or(false);

    if req.method() == Method::OPTIONS && origin.is_some() {
        let mut resp = StatusCode::OK.into_response();
        if cors_allowed {
            add_cors_headers(resp.headers_mut(), origin.as_deref().unwrap());
        }
        return resp;
    }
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
    state
        .telemetry
        .requests
        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let mut resp = next.run(req).await;
    if cors_allowed {
        add_cors_headers(resp.headers_mut(), origin.as_deref().unwrap());
    }
    resp
}

fn add_cors_headers(headers: &mut HeaderMap, origin: &str) {
    if let Ok(v) = HeaderValue::from_str(origin) {
        headers.insert(header::ACCESS_CONTROL_ALLOW_ORIGIN, v);
    }
    headers.insert(
        header::ACCESS_CONTROL_ALLOW_CREDENTIALS,
        HeaderValue::from_static("true"),
    );
    headers.insert(
        header::ACCESS_CONTROL_ALLOW_METHODS,
        HeaderValue::from_static("GET, POST, OPTIONS"),
    );
    headers.insert(
        header::ACCESS_CONTROL_ALLOW_HEADERS,
        HeaderValue::from_static("Content-Type, Authorization"),
    );
    headers.insert(
        header::ACCESS_CONTROL_EXPOSE_HEADERS,
        HeaderValue::from_static("x-request-id, x-atlas-provider, x-atlas-model"),
    );
}

// ---------------------------------------------------------------------------
// Read-only routes (proxy/routes.py)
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
    resp.headers_mut()
        .insert("x-request-id", HeaderValue::from_str(&rid).unwrap());
    resp
}

// ---------------------------------------------------------------------------
// Forwarding core (basic non-stream + pass-through stream; Lane B
// streaming/translation replace the marked seams)
// ---------------------------------------------------------------------------
struct ForwardOutcome {
    response: Response,
}

fn attribution_headers(headers: &HeaderMap, route: Option<&AtlasRoute>) -> Vec<(String, String)> {
    if let Some(r) = route {
        if r.provider != "openrouter" {
            return vec![];
        }
    }
    let allowed = [
        ("http-referer", "HTTP-Referer"),
        ("x-title", "X-Title"),
        ("x-openrouter-categories", "X-OpenRouter-Categories"),
    ];
    let mut out: Vec<(String, String)> = allowed
        .iter()
        .filter_map(|(incoming, outgoing)| {
            headers
                .get(*incoming)
                .and_then(|v| v.to_str().ok())
                .map(|v| (outgoing.to_string(), v.to_string()))
        })
        .collect();
    if out.is_empty() {
        out.push((
            "HTTP-Referer".into(),
            "https://hermes-agent.nousresearch.com".into(),
        ));
    }
    out
}

fn retry_after_secs(headers: &reqwest::header::HeaderMap) -> Option<f64> {
    headers
        .get(reqwest::header::RETRY_AFTER)
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.trim().parse::<f64>().ok())
}

#[allow(clippy::too_many_arguments)]
async fn forward(
    state: &Arc<AppState>,
    route: Option<&AtlasRoute>,
    url_kind: &str, // "chat" | "messages"
    mut body: Value,
    extra_headers: Vec<(String, String)>,
    rid: &str,
) -> ForwardOutcome {
    let stream = body
        .get("stream")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let provider_name = route.map(|r| r.provider.clone());
    let pool = match route {
        Some(r) => state.pool_for_route(&r.provider),
        None => state.pool.clone(),
    };
    let mut empty_retries = 0i64;
    let mut attempt = 0i64;
    loop {
        // Snapshot config + select key atomically vs provider switch.
        let (cfg, key, key_idx, is_healthy) = {
            let _gate = state.gate.read().unwrap();
            let cfg = state.config.read().unwrap().clone();
            match pool.next_key() {
                Ok((k, i, h)) => (cfg, k, i, h),
                Err(()) => {
                    let provider = provider_name
                        .clone()
                        .unwrap_or_else(|| cfg.provider.clone());
                    state.telemetry.warn(&format!(
                        "req={rid} no keys available in pool — fast-failing with 503"
                    ));
                    return ForwardOutcome {
                        response: with_rid(
                            ProxyError::no_keys(&provider, pool.keyless_mode()),
                            rid,
                            route,
                        ),
                    };
                }
            }
        };
        if !is_healthy && attempt == 0 {
            let s = pool.stats();
            state.telemetry.warn(&format!(
                "req={rid} all keys unhealthy (healthy={} cooling={} suspended={}) — fast-failing with 503",
                s["healthy"], s["cooling"], s["suspended"]));
            return ForwardOutcome {
                response: with_rid(
                    ProxyError::all_keys_unhealthy(pool.keyless_mode()),
                    rid,
                    route,
                ),
            };
        }
        let provider = provider_name
            .clone()
            .unwrap_or_else(|| cfg.provider.clone());
        let pcfg = match cfg.provider_config(Some(&provider)) {
            Ok(p) => p.clone(),
            Err(e) => {
                return ForwardOutcome {
                    response: with_rid(
                        ProxyError::new(500, e, "proxy_error").with_code(),
                        rid,
                        route,
                    ),
                };
            }
        };
        // Model enforcement: routed model exact; else force-default;
        // else client model, defaulting when absent.
        let model = if let Some(r) = route {
            r.model.clone()
        } else if cfg.force_default(Some(&provider)) {
            cfg.default_model(Some(&provider))
        } else {
            body.get("model")
                .and_then(|v| v.as_str())
                .filter(|m| !m.is_empty())
                .map(|m| m.to_string())
                .unwrap_or_else(|| cfg.default_model(Some(&provider)))
        };
        if let Some(obj) = body.as_object_mut() {
            obj.insert("model".into(), Value::String(model));
        }
        let url = if url_kind == "messages" {
            cfg.messages_url(Some(&provider))
        } else {
            cfg.chat_url(Some(&provider))
        };
        let payload = serde_json::to_vec(&body).unwrap_or_default();

        let mut req = state
            .client
            .post(&url)
            .header(header::CONTENT_TYPE, "application/json")
            .header("HTTP-Referer", &cfg.upstream_referer)
            .header("X-Title", &cfg.upstream_title)
            .body(payload);
        let effective_key: Option<String> = match &key {
            Some(k) => Some(k.clone()),
            None if pcfg.auth_mode == "optional_bearer" && !pcfg.api_key.is_empty() => {
                Some(pcfg.api_key.clone())
            }
            None => None,
        };
        for (name, value) in auth_headers(&pcfg, effective_key.as_deref()) {
            req = req.header(name, value);
        }
        for (name, value) in &extra_headers {
            req = req.header(name.as_str(), value.as_str());
        }

        pool.acquire(key_idx);
        let t0 = Instant::now();
        let sent = req.send().await;
        let resp = match sent {
            Ok(r) => r,
            Err(e) => {
                pool.release(key_idx);
                pool.mark_error(key_idx, 502, CountMode::Default, None);
                if attempt < cfg.max_retries {
                    attempt += 1;
                    state
                        .telemetry
                        .upstream_retries
                        .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                    state
                        .telemetry
                        .warn(&format!("req={rid} transport error attempt={attempt}: {e}"));
                    continue;
                }
                state
                    .telemetry
                    .errors
                    .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                return ForwardOutcome {
                    response: with_rid(ProxyError::upstream_transport(&e.to_string()), rid, route),
                };
            }
        };
        let status = resp.status().as_u16();
        let latency_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let retryable = cfg.retry_statuses.contains(&status) && attempt < cfg.max_retries;

        if stream && !retryable {
            // Basic pass-through (Lane B streaming owns timeouts/probe).
            if status < 400 {
                pool.mark_success(key_idx, latency_ms);
            } else {
                pool.mark_error(
                    key_idx,
                    status,
                    CountMode::Default,
                    if status == 429 {
                        retry_after_secs(resp.headers())
                    } else {
                        None
                    },
                );
            }
            pool.release(key_idx);
            let content_type = resp.headers().get(header::CONTENT_TYPE).cloned();
            let mut out = Response::new(Body::from_stream(resp.bytes_stream()));
            *out.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
            if let Some(ct) = content_type {
                out.headers_mut().insert(header::CONTENT_TYPE, ct);
            }
            return ForwardOutcome {
                response: finish(out, rid, route),
            };
        }

        let retry_after = if status == 429 {
            retry_after_secs(resp.headers())
        } else {
            None
        };
        let content_type = resp
            .headers()
            .get(header::CONTENT_TYPE)
            .cloned()
            .unwrap_or_else(|| HeaderValue::from_static("application/json"));
        let bytes: Bytes = match resp.bytes().await {
            Ok(b) => b,
            Err(e) => {
                pool.release(key_idx);
                pool.mark_error(key_idx, 502, CountMode::Default, None);
                if attempt < cfg.max_retries {
                    attempt += 1;
                    continue;
                }
                return ForwardOutcome {
                    response: with_rid(ProxyError::upstream_transport(&e.to_string()), rid, route),
                };
            }
        };
        pool.release(key_idx);

        if cfg.max_response_bytes > 0 && bytes.len() as i64 > cfg.max_response_bytes {
            pool.mark_error(key_idx, 413, CountMode::Default, None);
            return ForwardOutcome {
                response: with_rid(
                    ProxyError::response_too_large(cfg.max_response_bytes as usize),
                    rid,
                    route,
                ),
            };
        }
        if retryable {
            pool.mark_error(key_idx, status, CountMode::Default, retry_after);
            attempt += 1;
            state
                .telemetry
                .upstream_retries
                .fetch_add(1, std::sync::atomic::Ordering::Relaxed);
            state.telemetry.warn(&format!(
                "req={rid} key_idx={key_idx} status={status} attempt={attempt} — retrying"
            ));
            continue;
        }
        // Empty 200: bounded retry, then loud 502 (proxy.py verdict).
        if status == 200 && bytes.iter().all(|b| b.is_ascii_whitespace()) {
            if empty_retries < cfg.empty_response_max_retries
                && attempt < cfg.max_retries.max(cfg.empty_response_max_retries)
            {
                empty_retries += 1;
                attempt += 1;
                state
                    .telemetry
                    .warn(&format!("req={rid} empty 200 — retry {empty_retries}"));
                continue;
            }
            pool.mark_error(key_idx, 502, CountMode::Default, None);
            return ForwardOutcome {
                response: with_rid(ProxyError::empty_upstream(), rid, route),
            };
        }
        if status < 400 {
            pool.mark_success(key_idx, latency_ms);
        } else {
            pool.mark_error(key_idx, status, CountMode::Default, retry_after);
        }
        let mut out = Response::new(Body::from(bytes));
        *out.status_mut() = StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY);
        out.headers_mut().insert(header::CONTENT_TYPE, content_type);
        return ForwardOutcome {
            response: finish(out, rid, route),
        };
    }
}

fn finish(mut resp: Response, rid: &str, route: Option<&AtlasRoute>) -> Response {
    if let Ok(v) = HeaderValue::from_str(rid) {
        resp.headers_mut().insert("x-request-id", v);
    }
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
fn with_rid(e: ProxyError, rid: &str, route: Option<&AtlasRoute>) -> Response {
    finish(e.into_response(), rid, route)
}

// ---------------------------------------------------------------------------
// Inference routes
// ---------------------------------------------------------------------------
async fn read_json_body(
    state: &Arc<AppState>,
    peer: SocketAddr,
    headers: &HeaderMap,
    body: Body,
    rid: &str,
) -> Result<(Value, Option<AtlasRoute>), Response> {
    let (max_bytes, token, providers) = {
        let cfg = state.config.read().unwrap();
        (
            cfg.max_request_bytes,
            cfg.api_token.clone(),
            cfg.providers.clone(),
        )
    };
    let limit = if max_bytes > 0 {
        (max_bytes as usize).saturating_add(1)
    } else {
        usize::MAX
    };
    let bytes = match axum::body::to_bytes(body, limit).await {
        Ok(b) => b,
        Err(_) => return Err(with_rid(ProxyError::body_too_large(), rid, None)),
    };
    if max_bytes > 0 && bytes.len() as i64 > max_bytes {
        return Err(with_rid(ProxyError::body_too_large(), rid, None));
    }
    let mut value: Value = match serde_json::from_slice(&bytes) {
        Ok(v) => v,
        Err(_) => return Err(with_rid(ProxyError::invalid_json(), rid, None)),
    };
    if !value.is_object() {
        return Err(with_rid(ProxyError::body_must_be_object(), rid, None));
    }
    let route = routing::extract_route(Some(peer.ip()), headers, &token, &providers, &mut value)
        .map_err(|e| with_rid(e, rid, None))?;
    Ok((value, route))
}

async fn chat_completions(
    State(state): State<Arc<AppState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let rid = request_id(&headers);
    let (body, route) = match read_json_body(&state, peer, &headers, body, &rid).await {
        Ok(v) => v,
        Err(r) => return r,
    };
    // Lane B seam: translation::prepare_chat_body(body, ctx)
    let extra = attribution_headers(&headers, route.as_ref());
    forward(&state, route.as_ref(), "chat", body, extra, &rid)
        .await
        .response
}

async fn messages(
    State(state): State<Arc<AppState>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let rid = request_id(&headers);
    let (body, route) = match read_json_body(&state, peer, &headers, body, &rid).await {
        Ok(v) => v,
        Err(r) => return r,
    };
    let native = {
        let cfg = state.config.read().unwrap();
        let provider = route.as_ref().map(|r| r.provider.as_str());
        cfg.provider_config(provider)
            .map(|p| p.native_messages)
            .unwrap_or(false)
    };
    let mut extra = attribution_headers(&headers, route.as_ref());
    if native {
        let version = headers
            .get("anthropic-version")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("2023-06-01")
            .to_string();
        extra.push(("anthropic-version".into(), version));
        if let Some(beta) = headers.get("anthropic-beta").and_then(|v| v.to_str().ok()) {
            extra.push(("anthropic-beta".into(), beta.to_string()));
        }
    }
    // Lane B seam: translation::prepare_messages_body / prepare_chat_body
    // + openai->anthropic response/SSE conversion for openai-compatible
    // providers. Until then the body forwards as-is to messages_url
    // (chat_url for openai-compatible providers, per config.py).
    forward(&state, route.as_ref(), "messages", body, extra, &rid)
        .await
        .response
}

async fn responses_stub(headers: HeaderMap) -> Response {
    let rid = request_id(&headers);
    with_rid(
        ProxyError::not_implemented("POST /v1/responses"),
        &rid,
        None,
    )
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
        .route("/v1/responses", post(responses_stub))
        .layer(middleware::from_fn_with_state(
            state.clone(),
            gate_middleware,
        ))
        .with_state(state)
}

// ---------------------------------------------------------------------------
// Startup + 5s reload loop (proxy/main.py lifespan/_reload_keys_periodically)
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
    if std::fs::write(&tmp, lines.join("\n") + "\n").is_ok() {
        let _ = std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600));
        if std::fs::rename(&tmp, path).is_ok() {
            let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
        }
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
                    "Hot-switched to {}/{} (keys={}, keyless={keyless}) — no restart",
                    outcome.provider,
                    outcome.model,
                    state.pool.stats()["total"]
                ));
            }
        }
        if state.pool.keyless_mode() {
            continue;
        }
        let (key_file, provider, providers) = {
            let cfg = state.config.read().unwrap();
            match cfg.provider_config(None) {
                Ok(p) => (
                    p.key_file.clone(),
                    cfg.provider.clone(),
                    cfg.providers.clone(),
                ),
                Err(_) => continue,
            }
        };
        if !std::path::Path::new(&key_file).exists() {
            continue;
        }
        let new_keys = load_keys(&key_file, Some(&provider), &providers);
        let fingerprint = (key_file.clone(), new_keys.clone());
        if last_fingerprint.as_ref() == Some(&fingerprint) {
            continue;
        }
        last_fingerprint = Some(fingerprint);
        if !new_keys.is_empty() && new_keys != state.pool.key_strings() {
            let old = state.pool.total();
            let (added, removed, kept) = state.pool.reload_keys(&new_keys);
            state
                .telemetry
                .info(&format!(
                "Reloaded keys from {key_file} ({old} → {} keys, +{added}/-{removed}/={kept} kept)",
                state.pool.total()));
        }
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
    if let Ok(p) = cfg.provider_config(None) {
        if p.requires_key {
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
    if !state.config.read().unwrap().api_token.is_empty() {
        state
            .telemetry
            .info("auth gate enabled: non-loopback clients must present ATLAS_API_TOKEN");
    }
    let stats = state.pool.stats();
    state.telemetry.info(&format!(
        "Proxy listening on http://{host}:{port}  (keys={}, healthy={}, provider={provider}, default_model={model}, force={force})",
        stats["total"], stats["healthy"]));

    tokio::spawn(reload_loop(state.clone()));
    let addr: SocketAddr = format!("{host}:{port}")
        .parse()
        .unwrap_or_else(|_| SocketAddr::from(([127, 0, 0, 1], port)));
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .unwrap_or_else(|e| panic!("bind {addr}: {e}"));
    axum::serve(
        listener,
        router(state).into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(async {
        let _ = tokio::signal::ctrl_c().await;
    })
    .await
    .expect("proxy server");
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

    fn test_state() -> Arc<AppState> {
        let dir = std::env::temp_dir().join(format!("atlas-proxy-main-{}", std::process::id()));
        let mut cfg = Config::load(dir);
        cfg.provider = "kilo".into(); // keyless: no key files needed
        cfg.api_token = String::new();
        build_state(cfg)
    }

    #[tokio::test]
    async fn read_only_routes_match_python_shapes() {
        let base = spawn(router(test_state())).await;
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
        // responses stub is an honest 501, not a 404
        let r = c
            .post(format!("{base}/v1/responses"))
            .body("{}")
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 501);
    }

    #[tokio::test]
    async fn chat_forwards_with_forced_model_and_route_headers() {
        // Mock upstream echoing the model it received.
        let upstream = Router::new().route("/v1/chat/completions", post(|Json(b): Json<Value>| async move {
            Json(json!({"id": "x", "model": b["model"], "choices": [{"message": {"content": "hi"}}]}))
        }));
        let up = spawn(upstream).await;
        let dir = std::env::temp_dir().join(format!("atlas-proxy-fwd-{}", std::process::id()));
        let mut cfg = Config::load(dir);
        cfg.provider = "local".into();
        cfg.api_token = String::new();
        cfg.providers.get_mut("local").unwrap().base_url = format!("{up}/v1");
        cfg.providers.get_mut("local").unwrap().default_model = "local-model".into();
        let base = spawn(router(build_state(cfg))).await;
        let c = reqwest::Client::new();
        let r = c
            .post(format!("{base}/v1/chat/completions"))
            .json(&json!({"model": "client-model", "messages": []}))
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
                          "model": "x", "messages": []}),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(r.headers()["x-atlas-provider"], "local");
        assert_eq!(r.headers()["x-atlas-model"], "routed/m");
        assert_eq!(r.json::<Value>().await.unwrap()["model"], "routed/m");
    }

    #[tokio::test]
    async fn no_keys_fast_fails_503() {
        let dir = std::env::temp_dir().join(format!("atlas-proxy-nokeys-{}", std::process::id()));
        let mut cfg = Config::load(dir);
        cfg.provider = "openrouter".into();
        cfg.api_token = String::new();
        // point key files at nothing
        cfg.providers.get_mut("openrouter").unwrap().key_file = "/nonexistent/keys.txt".into();
        cfg.fallback_key_file = "/nonexistent/keys.txt".into();
        let base = spawn(router(build_state(cfg))).await;
        let r = reqwest::Client::new()
            .post(format!("{base}/v1/chat/completions"))
            .json(&json!({"messages": []}))
            .send()
            .await
            .unwrap();
        assert_eq!(r.status(), 503);
        let v: Value = r.json().await.unwrap();
        assert_eq!(v["error"]["type"], "proxy_error");
        assert_eq!(v["error"]["code"], 503);
    }
}
