//! Logging + request telemetry (proxy/logger.py + prettylog.py).
//!
//! Python: root logger to stdout, `HH:MM:SS [LEVEL] message`, or one JSON
//! object per line when LOG_JSON is set (`{ts, level, msg, logger, ...}`).
//! Level from LOG_LEVEL (default INFO). Request ids come from
//! `x-request-id` / `x-client-request-id`, else 16 hex chars
//! (proxy/utils.py `request_id`).
//!
//! Prettylog fidelity is the feasible subset (PARITY.md ratify item 5):
//! the per-request start/retry/completion lines keep Python's shape,
//! glyphs, token counts and tok/s, colour follows ATLAS_LOG_COLOR /
//! NO_COLOR / CLICOLOR / TERM / JOURNAL_STREAM, and every line is
//! mirrored plain into `proxy/logs/atlas-proxy.log` (ATLAS_LOG_FILE
//! overrides; rotating at ATLAS_LOG_FILE_MAX_BYTES x
//! ATLAS_LOG_FILE_BACKUPS) because `atlas logs` surfaces that file.
//! The structured `req=<rid> key_idx=<n> status=<n> ...` lines other
//! tooling greps are emitted by the forwarding core, unchanged.

use std::io::Write;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    Debug = 10,
    Info = 20,
    Warn = 30,
    Error = 40,
}

impl Level {
    pub fn name(self) -> &'static str {
        match self {
            Level::Debug => "DEBUG",
            Level::Info => "INFO",
            Level::Warn => "WARNING",
            Level::Error => "ERROR",
        }
    }
    pub fn parse(s: &str) -> Level {
        match s.trim().to_ascii_uppercase().as_str() {
            "DEBUG" => Level::Debug,
            "WARN" | "WARNING" => Level::Warn,
            "ERROR" | "CRITICAL" => Level::Error,
            _ => Level::Info,
        }
    }
}

pub struct Telemetry {
    pub min_level: Level,
    pub json: bool,
    pub requests: AtomicU64,
    pub errors: AtomicU64,
    pub upstream_retries: AtomicU64,
    pub color: bool,
    mirror: Mutex<Option<MirrorFile>>,
}

struct MirrorFile {
    path: std::path::PathBuf,
    file: std::fs::File,
    written: u64,
    max_bytes: u64,
    backups: usize,
}

impl MirrorFile {
    fn open() -> Option<Self> {
        // prettylog.LOG_FILE: ATLAS_LOG_FILE or proxy/logs/atlas-proxy.log
        // (package-relative in Python; cwd-relative here, the cutover
        // unit runs from the repo root).
        let path = std::path::PathBuf::from(
            std::env::var("ATLAS_LOG_FILE")
                .unwrap_or_else(|_| "proxy/logs/atlas-proxy.log".to_string()),
        );
        if let Some(parent) = path.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
        let file = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&path)
            .ok()?;
        let written = file.metadata().map(|m| m.len()).unwrap_or(0);
        Some(Self {
            path,
            file,
            written,
            max_bytes: std::env::var("ATLAS_LOG_FILE_MAX_BYTES")
                .ok()
                .and_then(|v| v.parse().ok())
                .unwrap_or(10 * 1024 * 1024),
            backups: std::env::var("ATLAS_LOG_FILE_BACKUPS")
                .ok()
                .and_then(|v| v.parse().ok())
                .unwrap_or(3),
        })
    }

    fn rotate(&mut self) {
        if self.backups == 0 {
            let _ = self.file.set_len(0);
            self.written = 0;
            return;
        }
        for i in (1..self.backups).rev() {
            let from = format!("{}.{}", self.path.display(), i);
            let to = format!("{}.{}", self.path.display(), i + 1);
            let _ = std::fs::rename(from, to);
        }
        let first = format!("{}.1", self.path.display());
        let _ = std::fs::rename(&self.path, first);
        if let Ok(f) = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)
        {
            self.file = f;
        }
        self.written = 0;
    }

    fn write_line(&mut self, line: &str) {
        if self.max_bytes > 0
            && self.written > 0
            && self.written + line.len() as u64 > self.max_bytes
        {
            self.rotate();
        }
        if writeln!(self.file, "{line}").is_ok() {
            self.written += line.len() as u64 + 1;
            let _ = self.file.flush();
        }
    }
}

/// prettylog._use_color: explicit mode wins, then NO_COLOR/CLICOLOR,
/// FORCE_COLOR, TERM=dumb, JOURNAL_STREAM (systemd), else tty-only
/// (stdout here is a pipe under systemd/tests, so plain).
fn use_color() -> bool {
    let mode = std::env::var("ATLAS_LOG_COLOR")
        .unwrap_or_else(|_| "auto".into())
        .trim()
        .to_ascii_lowercase();
    match mode.as_str() {
        "always" | "1" | "true" | "yes" | "on" => return true,
        "never" | "0" | "false" | "no" | "off" => return false,
        _ => {}
    }
    if std::env::var_os("NO_COLOR").is_some() {
        return false;
    }
    if std::env::var("CLICOLOR")
        .map(|v| v.trim() == "0")
        .unwrap_or(false)
    {
        return false;
    }
    for var in ["FORCE_COLOR", "CLICOLOR_FORCE"] {
        if let Ok(v) = std::env::var(var) {
            if !v.trim().is_empty() && v.trim() != "0" {
                return true;
            }
        }
    }
    if std::env::var("TERM")
        .map(|v| v.trim().eq_ignore_ascii_case("dumb"))
        .unwrap_or(false)
    {
        return false;
    }
    std::env::var("JOURNAL_STREAM")
        .map(|v| !v.trim().is_empty())
        .unwrap_or(false)
}

/// Strip ANSI/controls from untrusted log text (prettylog
/// sanitize_log_text, simplified): CR/LF and C0/C1 controls become
/// spaces so a model/error string cannot forge a log line.
pub fn sanitize_log_text(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\u{1b}' {
            // Swallow the escape sequence (CSI/OSC/single-char).
            match chars.peek() {
                Some('[') => {
                    chars.next();
                    for n in chars.by_ref() {
                        if ('\u{40}'..='\u{7e}').contains(&n) {
                            break;
                        }
                    }
                }
                Some(']') => {
                    chars.next();
                    for n in chars.by_ref() {
                        if n == '\u{7}' {
                            break;
                        }
                    }
                }
                _ => {
                    chars.next();
                }
            }
            continue;
        }
        if (c as u32) < 0x20 || (0x7f..=0x9f).contains(&(c as u32)) {
            if c != '\t' {
                out.push(' ');
                continue;
            }
        }
        out.push(c);
    }
    out
}

impl Default for Telemetry {
    fn default() -> Self {
        Self::from_env()
    }
}

impl Telemetry {
    pub fn from_env() -> Self {
        let level = std::env::var("LOG_LEVEL").unwrap_or_else(|_| "INFO".into());
        let json = matches!(
            std::env::var("LOG_JSON")
                .unwrap_or_default()
                .trim()
                .to_ascii_lowercase()
                .as_str(),
            "1" | "true" | "yes" | "on"
        );
        Self {
            min_level: Level::parse(&level),
            json,
            requests: AtomicU64::new(0),
            errors: AtomicU64::new(0),
            upstream_retries: AtomicU64::new(0),
            color: use_color(),
            mirror: Mutex::new(MirrorFile::open()),
        }
    }

    pub fn log(&self, level: Level, logger: &str, msg: &str) {
        if level < self.min_level {
            return;
        }
        let ts = hms_now();
        if self.json {
            println!(
                "{}",
                serde_json::json!({"ts": ts, "level": level.name(), "msg": msg, "logger": logger})
            );
        } else {
            println!("{ts} [{}] {msg}", level.name());
        }
        // Mirror plain (ANSI-free) into the log file `atlas logs` reads.
        if let Ok(mut mirror) = self.mirror.lock() {
            if let Some(m) = mirror.as_mut() {
                let plain = sanitize_log_text(msg);
                let label = if level == Level::Warn {
                    "WARN"
                } else {
                    level.name()
                };
                m.write_line(&format!("{ts}  {label:<7} {plain}"));
            }
        }
    }

    pub fn trace(&self, rid: &str) -> Trace {
        Trace::new(rid, self.color)
    }
    pub fn info(&self, msg: &str) {
        self.log(Level::Info, "atlas-proxy", msg);
    }
    pub fn warn(&self, msg: &str) {
        self.log(Level::Warn, "atlas-proxy", msg);
    }
    pub fn error(&self, msg: &str) {
        self.log(Level::Error, "atlas-proxy", msg);
    }
    pub fn debug(&self, msg: &str) {
        self.log(Level::Debug, "atlas-proxy", msg);
    }

    pub fn snapshot(&self) -> serde_json::Value {
        serde_json::json!({
            "requests": self.requests.load(Ordering::Relaxed),
            "errors": self.errors.load(Ordering::Relaxed),
            "upstream_retries": self.upstream_retries.load(Ordering::Relaxed),
        })
    }
}

/// HH:MM:SS. Python uses local time; this is UTC (no tz crate in the
/// locked set). Log timestamps are cosmetic; noted as a parity gap.
pub fn hms_now() -> String {
    let secs = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);
    let s = secs % 86_400;
    format!("{:02}:{:02}:{:02}", s / 3600, (s % 3600) / 60, s % 60)
}

static RID_COUNTER: AtomicU64 = AtomicU64::new(0);

/// proxy/utils.py request_id(): client header wins, else uuid4 hex[:16].
pub fn request_id(headers: &axum::http::HeaderMap) -> String {
    for name in ["x-request-id", "x-client-request-id"] {
        if let Some(v) = headers.get(name).and_then(|v| v.to_str().ok()) {
            if !v.is_empty() {
                return v.to_string();
            }
        }
    }
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    let n = RID_COUNTER.fetch_add(1, Ordering::Relaxed);
    // splitmix64 over time+counter+pid: unique-enough 16 hex chars.
    let mut z =
        nanos ^ (n.wrapping_mul(0x9E37_79B9_7F4A_7C15)) ^ ((std::process::id() as u64) << 32);
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    format!("{:016x}", z ^ (z >> 31))
}

// ---------------------------------------------------------------------------
// Prettylog request trace (prettylog.RequestTrace, feasible subset)
// ---------------------------------------------------------------------------
const C_RESET: &str = "\x1b[0m";
const C_GREEN: &str = "\x1b[32m";
const C_ORANGE: &str = "\x1b[33m";
const C_RED: &str = "\x1b[31m";
const C_CYAN: &str = "\x1b[36m";
const C_MAGENTA: &str = "\x1b[35m";
const C_WHITE: &str = "\x1b[37m";
const C_GREY: &str = "\x1b[90m";
const C_DIM: &str = "\x1b[2m";

fn paint(color: bool, code: &str, text: &str) -> String {
    if color {
        format!("{code}{text}{C_RESET}")
    } else {
        text.to_string()
    }
}

fn short_rid(rid: &str) -> &str {
    &rid[..rid.len().min(6)]
}

fn dur(seconds: f64) -> String {
    if seconds < 1.0 {
        format!("{:.0}ms", seconds * 1000.0)
    } else if seconds < 100.0 {
        format!("{seconds:.2}s")
    } else {
        format!("{seconds:.1}s")
    }
}

fn tok(n: Option<i64>) -> String {
    match n {
        None => "\u{2014}".to_string(),
        Some(v) => {
            let digits = v.abs().to_string();
            let mut out = String::new();
            for (i, c) in digits.chars().enumerate() {
                if i > 0 && (digits.len() - i) % 3 == 0 {
                    out.push(',');
                }
                out.push(c);
            }
            if v < 0 {
                format!("-{out}")
            } else {
                out
            }
        }
    }
}

fn status_mark(status: u16) -> (&'static str, &'static str) {
    // (glyph, colour) — prettylog.status_mark + _status_color.
    if status < 200 {
        ("\u{b7}", C_ORANGE)
    } else if status < 300 {
        ("\u{2713}", C_GREEN)
    } else if status < 400 {
        ("\u{21aa}", C_CYAN)
    } else if status < 500 {
        ("\u{26a0}", C_ORANGE)
    } else {
        ("\u{2717}", C_RED)
    }
}

fn protocol_tag(provider: &str) -> &'static str {
    match provider.trim().to_ascii_lowercase().as_str() {
        "anthropic" | "messages" => "ANTHROPIC",
        _ => "OPENAI",
    }
}

/// prettylog.extract_usage: (prompt, completion, total) from an OpenAI
/// or Anthropic usage dict; missing stays None, never 0.
pub fn extract_usage(data: &serde_json::Value) -> (Option<i64>, Option<i64>, Option<i64>) {
    let usage = data.get("usage").filter(|u| u.is_object()).or_else(|| {
        data.get("message")
            .and_then(|m| m.get("usage"))
            .filter(|u| u.is_object())
    });
    let Some(usage) = usage else {
        return (None, None, None);
    };
    let int = |names: &[&str]| -> Option<i64> {
        for name in names {
            match usage.get(name) {
                Some(serde_json::Value::Number(n)) => {
                    if let Some(i) = n.as_i64() {
                        return Some(i);
                    }
                    if let Some(f) = n.as_f64() {
                        if f.fract() == 0.0 {
                            return Some(f as i64);
                        }
                    }
                }
                _ => continue,
            }
        }
        None
    };
    let prompt = int(&["prompt_tokens", "input_tokens"]);
    let completion = int(&["completion_tokens", "output_tokens"]);
    let total = int(&["total_tokens"]).or_else(|| match (prompt, completion) {
        (Some(p), Some(c)) => Some(p + c),
        _ => None,
    });
    (prompt, completion, total)
}

pub struct Trace {
    rid: String,
    color: bool,
    stream: bool,
    t_start: Instant,
    t_first_byte: Option<Instant>,
    chunks: u64,
    bytes_out: u64,
    prompt_tokens: Option<i64>,
    completion_tokens: Option<i64>,
    total_tokens: Option<i64>,
    cached_tokens: Option<i64>,
    finished: bool,
}

impl Trace {
    fn new(rid: &str, color: bool) -> Self {
        Self {
            rid: rid.to_string(),
            color,
            stream: false,
            t_start: Instant::now(),
            t_first_byte: None,
            chunks: 0,
            bytes_out: 0,
            prompt_tokens: None,
            completion_tokens: None,
            total_tokens: None,
            cached_tokens: None,
            finished: false,
        }
    }

    /// Start line: `\u{25b6} <rid6>  OPENAI  <model>  provider=<provider>`
    /// (routes.py passes the client protocol as `provider`).
    pub fn start(
        &mut self,
        telemetry: &Telemetry,
        provider: &str,
        model: Option<&str>,
        endpoint: &str,
        stream: bool,
    ) {
        self.stream = stream;
        let model = sanitize_log_text(model.unwrap_or("?"));
        let tag = protocol_tag(if provider.is_empty() {
            endpoint
        } else {
            provider
        });
        let tag_colour = if tag == "ANTHROPIC" {
            C_MAGENTA
        } else {
            C_GREEN
        };
        let mut msg = format!(
            "{} {}  {}  {}",
            paint(self.color, C_CYAN, "\u{25b6}"),
            paint(self.color, C_WHITE, short_rid(&self.rid)),
            paint(self.color, tag_colour, tag),
            paint(self.color, C_WHITE, &model),
        );
        if !provider.is_empty() {
            msg += &format!("  provider={}", sanitize_log_text(provider));
        }
        telemetry.log(Level::Info, "atlas-proxy", &msg);
    }

    pub fn retry(&self, telemetry: &Telemetry, attempt: i64, note: &str) {
        let suffix = if note.is_empty() {
            String::new()
        } else {
            format!(
                "  {}",
                sanitize_log_text(note).chars().take(80).collect::<String>()
            )
        };
        telemetry.log(
            Level::Info,
            "atlas-proxy",
            &format!(
                "{} {}  retry attempt={attempt}{suffix}",
                paint(self.color, C_DIM, "\u{21bb}"),
                paint(self.color, C_DIM, short_rid(&self.rid)),
            ),
        );
    }

    pub fn observe_chunk(&mut self, len: usize) {
        self.chunks += 1;
        self.bytes_out += len as u64;
        if self.t_first_byte.is_none() {
            self.t_first_byte = Some(Instant::now());
        }
    }

    pub fn observe_usage(&mut self, data: &serde_json::Value) {
        let (prompt, completion, total) = extract_usage(data);
        let mut cached = None;
        if let Some(u) = data.get("usage").filter(|u| u.is_object()) {
            if let Some(v) = u
                .get("prompt_tokens_details")
                .and_then(|d| d.get("cached_tokens"))
                .and_then(|v| v.as_i64())
            {
                cached = Some(v);
            }
            if let Some(v) = u.get("cache_read_input_tokens").and_then(|v| v.as_i64()) {
                cached = Some(v);
            }
        }
        if prompt.is_some() {
            self.prompt_tokens = prompt;
        }
        if completion.is_some() {
            self.completion_tokens = completion;
        }
        if total.is_some() {
            self.total_tokens = total;
        }
        if cached.is_some() {
            self.cached_tokens = cached;
        }
    }

    /// Observe one raw SSE frame for TTFT/usage (prettylog
    /// observe_sse_frame). Never alters the frame.
    pub fn observe_sse_frame(&mut self, frame: &[u8]) {
        self.observe_chunk(frame.len());
        for line in frame.split(|b| *b == b'\n') {
            let line = line.strip_prefix(b"data:").map(|l| l.trim_ascii());
            if let Some(payload) = line {
                if payload != b"[DONE]" {
                    if let Ok(v) = serde_json::from_slice::<serde_json::Value>(payload) {
                        self.observe_usage(&v);
                    }
                }
            }
        }
    }

    fn completion_line(
        &self,
        status: u16,
        error: &str,
        phase: &str,
        complete: bool,
    ) -> (String, Level) {
        let (glyph, colour) = status_mark(status);
        let total = self.t_start.elapsed().as_secs_f64();
        let ttft = self
            .t_first_byte
            .map(|t| t.duration_since(self.t_start).as_secs_f64());
        // prettylog.compute_tps
        let tps = match self.completion_tokens {
            Some(out) if out > 0 && complete && total > 0.0 => {
                if self.stream {
                    ttft.and_then(|t| {
                        let gen = total - t;
                        if gen > 1e-6 {
                            Some(out as f64 / gen)
                        } else {
                            None
                        }
                    })
                } else {
                    Some(out as f64 / total)
                }
            }
            _ => None,
        };
        let tps_s = tps
            .map(|t| format!("{t:.0} tok/s"))
            .unwrap_or_else(|| "N/A".into());
        let dur_colour = if total < 10.0 {
            C_GREEN
        } else if total < 30.0 {
            C_ORANGE
        } else {
            C_RED
        };
        let mut line = format!(
            "{} {}  {}  {}  \u{2502} {} {} \u{2502} {} {} \u{2502} {} {} \u{2502} {}",
            paint(self.color, colour, glyph),
            paint(self.color, C_WHITE, short_rid(&self.rid)),
            paint(self.color, colour, &status.to_string()),
            paint(self.color, dur_colour, &dur(total)),
            paint(self.color, C_CYAN, "IN"),
            paint(self.color, C_CYAN, &tok(self.prompt_tokens)),
            paint(self.color, C_MAGENTA, "OUT"),
            paint(self.color, C_MAGENTA, &tok(self.completion_tokens)),
            paint(self.color, C_WHITE, "TOTAL"),
            paint(self.color, C_WHITE, &tok(self.total_tokens)),
            paint(
                self.color,
                if tps.is_some() { C_GREEN } else { C_GREY },
                &tps_s
            ),
        );
        if let Some(cached) = self.cached_tokens {
            if cached != 0 {
                line += &format!(
                    "  \u{2502} {}",
                    paint(self.color, C_GREY, &format!("cached {}", tok(Some(cached))))
                );
            }
        }
        if !phase.is_empty() {
            line += &format!(
                "  {}",
                paint(
                    self.color,
                    C_GREY,
                    &sanitize_log_text(phase)
                        .chars()
                        .take(40)
                        .collect::<String>()
                )
            );
        }
        if !error.is_empty() {
            line += &format!(
                "  {}",
                paint(
                    self.color,
                    C_RED,
                    &sanitize_log_text(error)
                        .chars()
                        .take(120)
                        .collect::<String>()
                )
            );
        }
        let level = if status >= 500 || !error.is_empty() {
            Level::Error
        } else if status >= 400 {
            Level::Warn
        } else {
            Level::Info
        };
        (line, level)
    }

    pub fn finish(&mut self, telemetry: &Telemetry, status: u16) {
        if self.finished {
            return;
        }
        self.finished = true;
        let (line, level) = self.completion_line(status, "", "", true);
        telemetry.log(level, "atlas-proxy", &line);
    }

    pub fn fail(&mut self, telemetry: &Telemetry, status: u16, phase: &str, error: &str) {
        if self.finished {
            return;
        }
        self.finished = true;
        let (line, _) = self.completion_line(status, error, phase, false);
        telemetry.log(Level::Error, "atlas-proxy", &line);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn level_parse_and_filter() {
        assert_eq!(Level::parse("warning"), Level::Warn);
        assert_eq!(Level::parse("bogus"), Level::Info);
        assert!(Level::Debug < Level::Info);
    }
    #[test]
    fn request_id_header_wins_and_generated_is_16_hex() {
        let mut h = axum::http::HeaderMap::new();
        h.insert("x-client-request-id", "abc123".parse().unwrap());
        assert_eq!(request_id(&h), "abc123");
        let gen = request_id(&axum::http::HeaderMap::new());
        assert_eq!(gen.len(), 16);
        assert!(gen.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(gen, request_id(&axum::http::HeaderMap::new()));
    }
}
