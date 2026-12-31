//! Key pool (proxy/keypool.py): partial-sticky selection, per-key
//! cooldown with exponential backoff, suspension after repeated
//! failures, keyless anonymous identity, hot reload/swap.
//!
//! Semantics ported exactly, including the mark_error carve-outs:
//! 400/404/422 never cool a key; non-retryable non-401 statuses are a
//! no-op unless the caller classified them; `count="auth"` cools short
//! with no suspension credit and never downgrades SUSPENDED;
//! `count="auth-exact"` cools only from HEALTHY and never extends.
//! All methods take &self (interior Mutex) so the pool is shared
//! across axum handlers and swapped atomically on provider switch.

use std::collections::{BTreeMap, HashSet};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use crate::config::{Config, ProviderConfig};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyState {
    Healthy,
    Cooling,
    Suspended,
}
impl KeyState {
    pub fn name(self) -> &'static str {
        match self {
            KeyState::Healthy => "HEALTHY",
            KeyState::Cooling => "COOLING",
            KeyState::Suspended => "SUSPENDED",
        }
    }
}

#[derive(Debug, Clone)]
pub struct KeyInfo {
    pub key: String,
    pub index: i64,
    pub state: KeyState,
    pub cooldown_until: Option<Instant>,
    pub consecutive_errors: i64,
    pub total_requests: i64,
    pub total_errors: i64,
    pub sticky_uses: i64,
    pub last_status: i64,
    pub last_latency_ms: f64,
    pub in_flight: i64,
}
impl KeyInfo {
    fn new(key: String, index: i64) -> Self {
        Self {
            key,
            index,
            state: KeyState::Healthy,
            cooldown_until: None,
            consecutive_errors: 0,
            total_requests: 0,
            total_errors: 0,
            sticky_uses: 0,
            last_status: 0,
            last_latency_ms: 0.0,
            in_flight: 0,
        }
    }
}

/// Python mark_error(count=...): False / True / "auth" / "auth-exact".
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CountMode {
    Default,
    Full,
    Auth,
    AuthExact,
}

#[derive(Debug, Clone)]
pub struct KeyPoolParams {
    pub cooldown_base: Duration,
    pub cooldown_max: Duration,
    pub max_consecutive_errors: i64,
    pub suspend: Duration,
    pub max_concurrent_per_key: i64,
    pub sticky_max_uses: i64,
    pub retry_statuses: HashSet<u16>,
}
impl KeyPoolParams {
    pub fn from_config(cfg: &Config) -> Self {
        Self {
            cooldown_base: Duration::from_secs_f64(cfg.cooldown_base_seconds.max(0.0)),
            cooldown_max: Duration::from_secs_f64(cfg.cooldown_max_seconds.max(0.0)),
            max_consecutive_errors: cfg.max_consecutive_errors,
            suspend: Duration::from_secs_f64(cfg.suspend_seconds.max(0.0)),
            max_concurrent_per_key: cfg.max_concurrent_per_key,
            sticky_max_uses: cfg.sticky_max_uses,
            retry_statuses: cfg.retry_statuses.clone(),
        }
    }
}

#[derive(Debug)]
struct Inner {
    keyless: bool,
    keyless_cooldown_until: Option<Instant>,
    keyless_consecutive_errors: i64,
    keyless_total_requests: i64,
    keyless_total_errors: i64,
    keyless_in_flight: i64,
    mode: String,
    sticky_pos: Option<usize>,
    keys: Vec<KeyInfo>,
    idx: usize,
    next_id: i64,
}

pub struct KeyPool {
    params: KeyPoolParams,
    inner: Mutex<Inner>,
}

pub const KEYLESS_INDEX: i64 = -1;

fn dedupe(keys: &[String]) -> Vec<String> {
    let mut seen = HashSet::new();
    keys.iter()
        .filter(|k| seen.insert((*k).clone()))
        .cloned()
        .collect()
}

impl KeyPool {
    pub fn new(keys: Vec<String>, params: KeyPoolParams) -> Self {
        let unique = dedupe(&keys);
        let n = unique.len() as i64;
        Self {
            params,
            inner: Mutex::new(Inner {
                keyless: false,
                keyless_cooldown_until: None,
                keyless_consecutive_errors: 0,
                keyless_total_requests: 0,
                keyless_total_errors: 0,
                keyless_in_flight: 0,
                mode: "partial_sticky".into(),
                sticky_pos: None,
                keys: unique
                    .into_iter()
                    .enumerate()
                    .map(|(i, k)| KeyInfo::new(k, i as i64))
                    .collect(),
                idx: 0,
                next_id: n,
            }),
        }
    }

    pub fn keyless(params: KeyPoolParams) -> Self {
        let pool = Self::new(vec![], params);
        {
            let mut g = pool.inner.lock().unwrap();
            g.keyless = true;
            g.mode = "keyless".into();
        }
        pool
    }

    pub fn keyless_mode(&self) -> bool {
        self.inner.lock().unwrap().keyless
    }
    pub fn total(&self) -> usize {
        self.inner.lock().unwrap().keys.len()
    }
    pub fn key_strings(&self) -> Vec<String> {
        self.inner
            .lock()
            .unwrap()
            .keys
            .iter()
            .map(|k| k.key.clone())
            .collect()
    }

    /// Reload preserving per-key state by key string. Empty list is a
    /// no-op. Returns (added, removed, kept).
    pub fn reload_keys(&self, new_keys: &[String]) -> (usize, usize, usize) {
        let mut g = self.inner.lock().unwrap();
        if g.keyless {
            return (0, 0, 0);
        }
        if new_keys.is_empty() {
            return (0, 0, g.keys.len());
        }
        let unique = dedupe(new_keys);
        let old_sticky_key = g
            .sticky_pos
            .and_then(|p| g.keys.get(p))
            .map(|k| k.key.clone());
        let old_n = g.keys.len();
        let old_keys: HashSet<String> = g.keys.iter().map(|k| k.key.clone()).collect();
        let mut old_by_key: BTreeMap<String, KeyInfo> =
            g.keys.drain(..).map(|k| (k.key.clone(), k)).collect();
        let mut new_infos = Vec::with_capacity(unique.len());
        for key in &unique {
            match old_by_key.remove(key) {
                Some(info) => new_infos.push(info),
                None => {
                    new_infos.push(KeyInfo::new(key.clone(), g.next_id));
                    g.next_id += 1;
                }
            }
        }
        g.sticky_pos = old_sticky_key.and_then(|sk| new_infos.iter().position(|k| k.key == sk));
        let added = unique.iter().filter(|k| !old_keys.contains(*k)).count();
        let kept = new_infos.len() - added;
        let removed = old_n - kept;
        g.keys = new_infos;
        if g.idx >= g.keys.len() {
            g.idx = 0;
        }
        (added, removed, kept)
    }

    /// Whole-pool replacement for a provider hot-switch. Index ids keep
    /// advancing so an in-flight mark for an old key cannot land on a
    /// new key that reused its index.
    pub fn swap_provider(&self, keys: &[String], keyless: bool) {
        let mut g = self.inner.lock().unwrap();
        g.keyless = keyless;
        g.keyless_cooldown_until = None;
        g.keyless_consecutive_errors = 0;
        g.keyless_total_requests = 0;
        g.keyless_total_errors = 0;
        g.keyless_in_flight = 0;
        g.mode = if keyless {
            "keyless".into()
        } else {
            "partial_sticky".into()
        };
        g.sticky_pos = None;
        g.idx = 0;
        g.keys = Vec::new();
        if !keyless {
            for k in dedupe(keys) {
                let id = g.next_id;
                g.next_id += 1;
                g.keys.push(KeyInfo::new(k, id));
            }
        }
    }

    /// (key, index, is_healthy). Err(()) when the pool is empty (Python
    /// raises ValueError; caller fast-fails 503). Keyless returns
    /// (None, -1, healthy).
    pub fn next_key(&self) -> Result<(Option<String>, i64, bool), ()> {
        let mut g = self.inner.lock().unwrap();
        let now = Instant::now();
        if g.keyless {
            let healthy = g.keyless_cooldown_until.map(|t| t <= now).unwrap_or(true);
            return Ok((None, KEYLESS_INDEX, healthy));
        }
        let n = g.keys.len();
        if n == 0 {
            return Err(());
        }
        for info in g.keys.iter_mut() {
            if info.state != KeyState::Healthy
                && info.cooldown_until.map(|t| t <= now).unwrap_or(true)
            {
                info.state = KeyState::Healthy;
                info.consecutive_errors = 0;
            }
        }
        // Phase 1: stickiness.
        if let Some(pos) = g.sticky_pos {
            if let Some(info) = g.keys.get(pos) {
                if info.state == KeyState::Healthy
                    && info.in_flight < self.params.max_concurrent_per_key
                    && info.sticky_uses < self.params.sticky_max_uses
                {
                    return Ok((Some(info.key.clone()), info.index, true));
                }
            }
        }
        // Phase 2: round-robin, least-loaded healthy with capacity first.
        let start = g.idx;
        let mut best: Option<usize> = None;
        let mut best_inflight = i64::MAX;
        let mut capacity_found = false;
        for _ in 0..n {
            let i = g.idx % n;
            g.idx = i + 1;
            let info = &g.keys[i];
            if info.state == KeyState::Healthy {
                if info.in_flight < self.params.max_concurrent_per_key {
                    capacity_found = true;
                    if info.in_flight < best_inflight {
                        best_inflight = info.in_flight;
                        best = Some(i);
                        if best_inflight == 0 {
                            break;
                        }
                    }
                } else if !capacity_found && info.in_flight < best_inflight {
                    best_inflight = info.in_flight;
                    best = Some(i);
                }
            }
        }
        if let Some(i) = best {
            g.sticky_pos = Some(i);
            g.keys[i].sticky_uses = 0;
            return Ok((Some(g.keys[i].key.clone()), g.keys[i].index, true));
        }
        // Phase 3: all cooling/suspended.
        let i = start % n;
        g.idx = i + 1;
        if g.sticky_pos != Some(i) {
            g.keys[i].sticky_uses = 0;
        }
        g.sticky_pos = Some(i);
        Ok((Some(g.keys[i].key.clone()), g.keys[i].index, false))
    }

    fn by_index<'a>(g: &'a mut Inner, index: i64) -> Option<&'a mut KeyInfo> {
        g.keys.iter_mut().find(|k| k.index == index)
    }

    pub fn acquire(&self, index: i64) {
        let mut g = self.inner.lock().unwrap();
        if g.keyless {
            g.keyless_in_flight += 1;
            return;
        }
        if let Some(info) = Self::by_index(&mut g, index) {
            info.in_flight += 1;
        }
    }
    pub fn release(&self, index: i64) {
        let mut g = self.inner.lock().unwrap();
        if g.keyless {
            g.keyless_in_flight = (g.keyless_in_flight - 1).max(0);
            return;
        }
        if let Some(info) = Self::by_index(&mut g, index) {
            info.in_flight = (info.in_flight - 1).max(0);
        }
    }

    pub fn mark_success(&self, index: i64, latency_ms: f64) {
        let mut g = self.inner.lock().unwrap();
        if g.keyless {
            g.keyless_cooldown_until = None;
            g.keyless_consecutive_errors = 0;
            g.keyless_total_requests += 1;
            return;
        }
        let sticky_index = g.sticky_pos.and_then(|p| g.keys.get(p)).map(|k| k.index);
        if let Some(info) = Self::by_index(&mut g, index) {
            info.state = KeyState::Healthy;
            info.consecutive_errors = 0;
            info.cooldown_until = None;
            info.total_requests += 1;
            if sticky_index == Some(index) {
                info.sticky_uses += 1;
            }
            info.last_status = 200;
            info.last_latency_ms = latency_ms;
        }
    }

    fn backoff(&self, consecutive: i64) -> Duration {
        let shift = (consecutive - 1).clamp(0, 20) as u32;
        (self.params.cooldown_base * 2u32.pow(shift)).min(self.params.cooldown_max)
    }

    pub fn mark_error(&self, index: i64, status: u16, count: CountMode, retry_after: Option<f64>) {
        let mut g = self.inner.lock().unwrap();
        let now = Instant::now();
        if g.keyless {
            g.keyless_total_requests += 1;
            if matches!(status, 400 | 404 | 422) {
                return;
            }
            if count == CountMode::Default
                && !self.params.retry_statuses.contains(&status)
                && status != 401
            {
                return;
            }
            g.keyless_total_errors += 1;
            g.keyless_consecutive_errors += 1;
            let mut backoff = self.backoff(g.keyless_consecutive_errors);
            if let Some(ra) = retry_after {
                if ra > 0.0 {
                    backoff =
                        backoff.max(Duration::from_secs_f64(ra).min(self.params.cooldown_max));
                }
            }
            let until = now + backoff;
            if g.keyless_cooldown_until.map(|t| until > t).unwrap_or(true) {
                g.keyless_cooldown_until = Some(until);
            }
            return;
        }
        let info = match Self::by_index(&mut g, index) {
            Some(i) => i,
            None => return,
        };
        info.total_requests += 1;
        info.last_status = status as i64;
        if matches!(status, 400 | 404 | 422) {
            return;
        }
        if count == CountMode::Default
            && !self.params.retry_statuses.contains(&status)
            && status != 401
        {
            return;
        }
        match count {
            CountMode::AuthExact => {
                info.total_errors += 1;
                if info.state != KeyState::Healthy {
                    return;
                }
                info.state = KeyState::Cooling;
                info.cooldown_until =
                    Some(now + self.params.cooldown_base.min(self.params.cooldown_max));
            }
            CountMode::Auth => {
                info.total_errors += 1;
                if info.state == KeyState::Suspended {
                    return;
                }
                info.state = KeyState::Cooling;
                let until = now + self.params.cooldown_base.min(self.params.cooldown_max);
                info.cooldown_until = Some(match info.cooldown_until {
                    Some(t) if t > until => t,
                    _ => until,
                });
            }
            _ => {
                info.consecutive_errors += 1;
                info.total_errors += 1;
                if info.consecutive_errors >= self.params.max_consecutive_errors {
                    info.state = KeyState::Suspended;
                    info.cooldown_until = Some(now + self.params.suspend);
                } else if self.params.retry_statuses.contains(&status)
                    || status == 401
                    || count == CountMode::Full
                    || status >= 500
                {
                    let backoff = self.backoff(info.consecutive_errors);
                    info.state = KeyState::Cooling;
                    info.cooldown_until = Some(now + backoff);
                }
            }
        }
    }

    pub fn stats(&self) -> serde_json::Value {
        let g = self.inner.lock().unwrap();
        let now = Instant::now();
        if g.keyless {
            let cooling = g.keyless_cooldown_until.map(|t| t > now).unwrap_or(false);
            return serde_json::json!({
                "total": 1,
                "healthy": if cooling { 0 } else { 1 },
                "cooling": if cooling { 1 } else { 0 },
                "suspended": 0,
                "in_flight": g.keyless_in_flight,
                "keyless": true,
                "mode": g.mode,
            });
        }
        let (mut healthy, mut cooling, mut suspended, mut in_flight) = (0, 0, 0, 0);
        for info in &g.keys {
            in_flight += info.in_flight;
            if info.state == KeyState::Healthy
                || info.cooldown_until.map(|t| t <= now).unwrap_or(true)
            {
                healthy += 1;
            } else if info.state == KeyState::Cooling {
                cooling += 1;
            } else {
                suspended += 1;
            }
        }
        serde_json::json!({
            "total": g.keys.len(),
            "healthy": healthy,
            "cooling": cooling,
            "suspended": suspended,
            "in_flight": in_flight,
        })
    }

    pub fn detailed_stats(&self) -> Vec<serde_json::Value> {
        let g = self.inner.lock().unwrap();
        let now = Instant::now();
        let remaining = |t: Option<Instant>| -> f64 {
            t.map(|t| (t.saturating_duration_since(now).as_secs_f64() * 10.0).round() / 10.0)
                .unwrap_or(0.0)
        };
        if g.keyless {
            let cooling = g.keyless_cooldown_until.map(|t| t > now).unwrap_or(false);
            return vec![serde_json::json!({
                "index": KEYLESS_INDEX,
                "state": if cooling { "COOLING" } else { "HEALTHY" },
                "in_flight": g.keyless_in_flight,
                "consecutive_errors": g.keyless_consecutive_errors,
                "total_requests": g.keyless_total_requests,
                "total_errors": g.keyless_total_errors,
                "last_status": 0,
                "last_latency_ms": 0.0,
                "cooldown_remaining_s": remaining(g.keyless_cooldown_until),
                "keyless": true,
            })];
        }
        g.keys
            .iter()
            .enumerate()
            .map(|(pos, info)| {
                let recovered = info.state != KeyState::Healthy
                    && info.cooldown_until.map(|t| t <= now).unwrap_or(true);
                serde_json::json!({
                    "index": pos,
                    "state": if recovered { "HEALTHY (recovered)".to_string() }
                             else { info.state.name().to_string() },
                    "in_flight": info.in_flight,
                    "consecutive_errors": info.consecutive_errors,
                    "total_requests": info.total_requests,
                    "total_errors": info.total_errors,
                    "last_status": info.last_status,
                    "last_latency_ms": (info.last_latency_ms * 10.0).round() / 10.0,
                    "cooldown_remaining_s": remaining(info.cooldown_until),
                })
            })
            .collect()
    }
}

/// keypool.load_keys: known-prefix lines, `KEY=sk-...` tolerated,
/// comments/blanks ignored; prefix-less providers accept a plausible
/// single-token secret from their own file.
pub fn load_keys(
    path: &str,
    provider: Option<&str>,
    providers: &BTreeMap<String, ProviderConfig>,
) -> Vec<String> {
    let text = match std::fs::read_to_string(path) {
        Ok(t) => t,
        Err(_) => return vec![],
    };
    let mut prefixes: Vec<String> = ["sk-", "sk-ant-", "sk-proj-", "sk-openai-", "nvapi-"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    for cfg in providers.values() {
        if !cfg.key_prefix.is_empty() && !prefixes.contains(&cfg.key_prefix) {
            prefixes.push(cfg.key_prefix.clone());
        }
    }
    let prefixless_provider = provider
        .and_then(|p| providers.get(&crate::config::normalize_provider(p)))
        .map(|c| c.key_prefix.is_empty())
        .unwrap_or(false);
    let mut keys = Vec::new();
    for raw in text.lines() {
        let mut line = raw.trim().to_string();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if line.contains('=') && !prefixes.iter().any(|p| line.starts_with(p.as_str())) {
            line = line.rsplit('=').next().unwrap_or("").trim().to_string();
        }
        if prefixes.iter().any(|p| line.starts_with(p.as_str())) {
            keys.push(line);
        } else if prefixless_provider && line.len() >= 8 && !line.chars().any(|c| c.is_whitespace())
        {
            keys.push(line);
        }
    }
    keys
}

#[cfg(test)]
mod tests {
    use super::*;
    fn params() -> KeyPoolParams {
        KeyPoolParams {
            cooldown_base: Duration::from_millis(50),
            cooldown_max: Duration::from_secs(300),
            max_consecutive_errors: 3,
            suspend: Duration::from_secs(600),
            max_concurrent_per_key: 24,
            sticky_max_uses: 2,
            retry_statuses: [429, 500, 502, 503, 402].into_iter().collect(),
        }
    }
    fn pool() -> KeyPool {
        KeyPool::new(vec!["sk-a".into(), "sk-b".into(), "sk-a".into()], params())
    }
    #[test]
    fn dedupe_sticky_and_rotation() {
        let p = pool();
        assert_eq!(p.total(), 2);
        let (k1, i1, h1) = p.next_key().unwrap();
        assert!(h1);
        p.mark_success(i1, 1.0);
        let (k2, _, _) = p.next_key().unwrap();
        assert_eq!(k1, k2, "sticky");
        p.mark_success(i1, 1.0); // sticky_uses=2 = budget
        let (k3, _, _) = p.next_key().unwrap();
        assert_ne!(k1, k3, "rotates after sticky budget");
    }
    #[test]
    fn error_carveouts_and_suspension() {
        let p = pool();
        let (_, i, _) = p.next_key().unwrap();
        p.mark_error(i, 400, CountMode::Default, None);
        p.mark_error(i, 403, CountMode::Default, None); // bare 403: no-op
        assert_eq!(p.stats()["healthy"], 2);
        p.mark_error(i, 429, CountMode::Default, None);
        assert_eq!(p.stats()["cooling"], 1);
        // auth-exact never extends an existing cooldown
        p.mark_error(i, 403, CountMode::AuthExact, None);
        p.mark_error(i, 500, CountMode::Default, None);
        p.mark_error(i, 500, CountMode::Default, None); // 3rd consecutive
        assert_eq!(p.stats()["suspended"], 1);
        // auth never downgrades suspended
        p.mark_error(i, 403, CountMode::Auth, None);
        assert_eq!(p.stats()["suspended"], 1);
    }
    #[test]
    fn all_unhealthy_and_empty() {
        let p = KeyPool::new(vec!["sk-a".into()], params());
        let (_, i, _) = p.next_key().unwrap();
        p.mark_error(i, 429, CountMode::Default, None);
        let (_, _, healthy) = p.next_key().unwrap();
        assert!(!healthy);
        assert!(KeyPool::new(vec![], params()).next_key().is_err());
    }
    #[test]
    fn keyless_identity() {
        let p = KeyPool::keyless(params());
        let (k, i, h) = p.next_key().unwrap();
        assert!(k.is_none() && i == KEYLESS_INDEX && h);
        p.mark_error(i, 400, CountMode::Default, None);
        assert!(p.next_key().unwrap().2, "400 never cools keyless");
        p.mark_error(i, 429, CountMode::Default, Some(120.0));
        assert!(!p.next_key().unwrap().2);
        assert_eq!(p.stats()["keyless"], true);
        p.mark_success(i, 0.0);
        assert!(p.next_key().unwrap().2);
    }
    #[test]
    fn reload_and_swap() {
        let p = pool();
        let (added, removed, kept) = p.reload_keys(&["sk-b".into(), "sk-c".into()]);
        assert_eq!((added, removed, kept), (1, 1, 1));
        assert_eq!(p.reload_keys(&[]), (0, 0, 2), "empty reload keeps pool");
        p.swap_provider(&[], true);
        assert!(p.keyless_mode());
        p.swap_provider(&["sk-z".into()], false);
        assert_eq!(p.total(), 1);
        // ids advanced past the original pool's
        assert!(p.next_key().unwrap().1 >= 2);
    }
    #[test]
    fn load_keys_parsing() {
        let dir = std::env::temp_dir().join(format!("atlas-keys-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let f = dir.join("keys.txt");
        std::fs::write(
            &f,
            "# comment\n\nsk-one\nKEY=sk-two\nnvapi-three\nnot a key line\n",
        )
        .unwrap();
        let providers = crate::config::builtin_providers(&dir);
        let keys = load_keys(f.to_str().unwrap(), Some("openrouter"), &providers);
        assert_eq!(keys, vec!["sk-one", "sk-two", "nvapi-three"]);
        assert!(load_keys("/nonexistent/keys.txt", None, &providers).is_empty());
        std::fs::remove_dir_all(&dir).ok();
    }
}
