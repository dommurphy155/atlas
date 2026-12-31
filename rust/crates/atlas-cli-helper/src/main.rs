//! Atlas CLI helper: stdlib-only JSONL session-meta scanner.
//!
//! Phases 3-4 of the selective Rust plan (rust/README.md). The Python
//! reference implementation is
//! `dashboard/api/services/chat/discovery_pkg/{common,claude,codex,pi}.py`;
//! this binary reproduces its meta-scan output exactly (title/cwd/id/ts)
//! for a batch of transcript files, so the Python client
//! (`discovery_pkg/rust_cli.py`, flag `ATLAS_RUST_CLI_HELPER=1`, default
//! off) can swap the per-file Python JSONL scan for one helper spawn.
//!
//! Protocol (stdin/stdout, one JSON object per line):
//!   atlas-cli-helper health
//!       -> "OK atlas-cli-helper 0.1"
//!   atlas-cli-helper meta <claude|codex|pi>
//!       in : {"path": "...", "slug": "..."}   (slug: claude only)
//!       out: {"path": "...", "meta": {...}}   meta is
//!            {"title":..,"cwd":..,"ts":..}     (claude)
//!            {"id":..,"cwd":..,"title":..,"ts":..} (codex/pi)
//!            null                              (unreadable / dropped,
//!                                               exactly as Python)
//!            {"__fallback__":true}             (cannot guarantee
//!                                               identical output; the
//!                                               client redoes the whole
//!                                               batch in Python)
//!   atlas-cli-helper codex-index
//!       in : {"path": ".../session_index.jsonl"}
//!       out: {"<session_id>": "<title>", ...} or {"__fallback__":true}
//!   atlas-cli-helper tokens
//!       in : {"path": ".../atlas-proxy.log[.N]"}  (one per line, oldest
//!            first, exactly the list tokens_cli.log_files resolved)
//!       out: {"records": [{"rid","secs","protocol","model","status",
//!            "input_tokens","output_tokens","total_tokens",
//!            "cached_tokens"}, ...], "requests_seen": N,
//!            "token_records": N, "files_scanned": N}
//!            records in first-seen order; "secs" is the raw HH:MM:SS
//!            seconds of the line that sets the record time (the client
//!            applies its own _wallclock + stable sort)
//!            or {"__fallback__":true} (cannot guarantee identical
//!            output; the client redoes the scan in Python)
//!   atlas-cli-helper logtail
//!       in : {"path": ".../atlas-proxy.log", "max_lines": N,
//!             "max_bytes": N}  (LogTail.backfill's caps)
//!       out: {"entries": [{"raw": {...}|null, "parsed": {...}|null}],
//!             "count": N, "handover": N, "size": N}
//!            raw/parsed mirror log_service._ingest/parse_line with
//!            raw HH:MM:SS "secs" (client applies _wallclock), or
//!            {"__fallback__":true}
//!   atlas-cli-helper vaultsearch
//!       in : binary length-prefixed query + (path, heading, chunk)
//!            rows (see vault_search below)
//!       out: {"hits": [[row_index, score], ...]} ranked as
//!            atlas/vault.py::search, or {"__fallback__":true}
//!
//! Parity strategy: anything this binary cannot reproduce bit-for-bit
//! (invalid UTF-8 where Python would insert U+FFFD, lone surrogates in
//! JSON strings, exotic timestamps Python's fromisoformat might accept,
//! non-scalar pi ids, nesting deeper than the cap, ...) yields the
//! fallback marker instead of a guess. Fallback output is therefore
//! identical by construction; the Rust path is purely a speed swap.
//! Read-only: files are only ever opened for reading.

use std::borrow::Cow;
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write};
use std::ops::Range;
use std::path::Path;

// Mirrors discovery_pkg/common.py constants.
const META_LINE_BUDGET: usize = 400;
const TAIL_LINES: usize = 40;
const HEAD_BYTES: u64 = 2 * 1024 * 1024;
const TAIL_BYTES: u64 = 512 * 1024;
const TITLE_MAX: usize = 60;
const MAX_LINE_CHARS: usize = 262_144;
const MAX_HISTORY_LINES: usize = 100_000;
const MAX_HISTORY_CHARS: usize = 64 * 1024 * 1024;
const MAX_DEPTH: usize = 256;

/// Marker: "redo this in Python" — never a wrong answer.
#[derive(Debug)]
struct Fallback;
type FResult<T> = Result<T, Fallback>;

// ---------------------------------------------------------------------------
// Minimal JSON value + parser (stdlib only; no serde by design).
// Semantics matched to Python json.loads where the meta scan can observe
// them: duplicate keys last-wins (see `get`), NaN/Infinity literals,
// strict string control characters, strict number grammar.
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
enum Num<'a> {
    Int(i64),
    /// Integer outside i64; raw text kept (canonical: no leading zeros).
    Big(&'a str),
    Float(f64),
}

/// Borrowed JSON value: strings without escapes point into the input
/// line, so scanning a transcript full of huge tool-result strings does
/// not copy them (that copy is what made a naive Rust scan slower than
/// Python's C json parser on real session dirs).
#[derive(Debug, Clone, PartialEq)]
enum Value<'a> {
    Null,
    Bool(bool),
    Num(Num<'a>),
    Str(Cow<'a, str>),
    Arr(Vec<Value<'a>>),
    Obj(Vec<(Cow<'a, str>, Value<'a>)>),
}

impl<'a> Value<'a> {
    fn get(&self, key: &str) -> Option<&Value<'a>> {
        match self {
            // Python dict: later duplicate keys overwrite earlier ones.
            Value::Obj(pairs) => pairs
                .iter()
                .rev()
                .find(|(k, _)| k.as_ref() == key)
                .map(|(_, v)| v),
            _ => None,
        }
    }
    fn as_str(&self) -> Option<&str> {
        match self {
            Value::Str(s) => Some(s.as_ref()),
            _ => None,
        }
    }
    /// Python truthiness.
    fn truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(b) => *b,
            Value::Num(Num::Int(i)) => *i != 0,
            Value::Num(Num::Big(_)) => true,
            Value::Num(Num::Float(f)) => *f != 0.0, // NaN is truthy in Python
            Value::Str(s) => !s.is_empty(),
            Value::Arr(a) => !a.is_empty(),
            Value::Obj(o) => !o.is_empty(),
        }
    }
}

enum ParseErr {
    /// Python json.loads would also reject this line: record is skipped.
    Invalid,
    /// Python might accept it but we cannot reproduce it exactly.
    Fallback,
}

struct Parser<'a> {
    text: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }
    fn ws(&mut self) {
        // Python json whitespace: space, tab, LF, CR only.
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.pos += 1;
        }
    }
    fn literal(&mut self, word: &[u8]) -> Result<(), ParseErr> {
        if self.bytes[self.pos..].starts_with(word) {
            self.pos += word.len();
            Ok(())
        } else {
            Err(ParseErr::Invalid)
        }
    }

    fn value(&mut self, depth: usize) -> Result<Value<'a>, ParseErr> {
        if depth > MAX_DEPTH {
            return Err(ParseErr::Fallback);
        }
        self.ws();
        match self.peek() {
            Some(b'{') => {
                self.pos += 1;
                let mut pairs = Vec::new();
                self.ws();
                if self.peek() == Some(b'}') {
                    self.pos += 1;
                    return Ok(Value::Obj(pairs));
                }
                loop {
                    self.ws();
                    if self.peek() != Some(b'"') {
                        return Err(ParseErr::Invalid);
                    }
                    let key = self.string()?;
                    self.ws();
                    if self.peek() != Some(b':') {
                        return Err(ParseErr::Invalid);
                    }
                    self.pos += 1;
                    let val = self.value(depth + 1)?;
                    pairs.push((key, val));
                    self.ws();
                    match self.peek() {
                        Some(b',') => self.pos += 1,
                        Some(b'}') => {
                            self.pos += 1;
                            break;
                        }
                        _ => return Err(ParseErr::Invalid),
                    }
                }
                Ok(Value::Obj(pairs))
            }
            Some(b'[') => {
                self.pos += 1;
                let mut items = Vec::new();
                self.ws();
                if self.peek() == Some(b']') {
                    self.pos += 1;
                    return Ok(Value::Arr(items));
                }
                loop {
                    items.push(self.value(depth + 1)?);
                    self.ws();
                    match self.peek() {
                        Some(b',') => self.pos += 1,
                        Some(b']') => {
                            self.pos += 1;
                            break;
                        }
                        _ => return Err(ParseErr::Invalid),
                    }
                }
                Ok(Value::Arr(items))
            }
            Some(b'"') => Ok(Value::Str(self.string()?)),
            Some(b't') => {
                self.literal(b"true")?;
                Ok(Value::Bool(true))
            }
            Some(b'f') => {
                self.literal(b"false")?;
                Ok(Value::Bool(false))
            }
            Some(b'n') => {
                self.literal(b"null")?;
                Ok(Value::Null)
            }
            // Python json.loads accepts these non-standard literals.
            Some(b'N') => {
                self.literal(b"NaN")?;
                Ok(Value::Num(Num::Float(f64::NAN)))
            }
            Some(b'I') => {
                self.literal(b"Infinity")?;
                Ok(Value::Num(Num::Float(f64::INFINITY)))
            }
            Some(b'-') | Some(b'0'..=b'9') => self.number(),
            _ => Err(ParseErr::Invalid),
        }
    }

    fn string(&mut self) -> Result<Cow<'a, str>, ParseErr> {
        // Caller checked the opening quote. Scan bytes: UTF-8
        // continuation bytes are >= 0x80, so they can never look like
        // '"' or '\\' or a control character.
        self.pos += 1;
        let start = self.pos;
        let mut escaped = false;
        loop {
            match self.peek() {
                None => return Err(ParseErr::Invalid),
                Some(b'"') => {
                    let raw = &self.text[start..self.pos];
                    self.pos += 1;
                    return if escaped {
                        decode_escaped(raw).map(Cow::Owned)
                    } else {
                        Ok(Cow::Borrowed(raw))
                    };
                }
                Some(b'\\') => {
                    escaped = true;
                    self.pos += 2; // skip escapee; validated in decode
                }
                // Python strict mode rejects raw control chars.
                Some(b) if b < 0x20 => return Err(ParseErr::Invalid),
                Some(_) => self.pos += 1,
            }
        }
    }

    fn number(&mut self) -> Result<Value<'a>, ParseErr> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
            if self.peek() == Some(b'I') {
                self.literal(b"Infinity")?;
                return Ok(Value::Num(Num::Float(f64::NEG_INFINITY)));
            }
        }
        // int part: 0 | [1-9][0-9]*
        match self.peek() {
            Some(b'0') => self.pos += 1,
            Some(b'1'..=b'9') => {
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(ParseErr::Invalid),
        }
        let mut is_float = false;
        if self.peek() == Some(b'.') {
            is_float = true;
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(ParseErr::Invalid);
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            is_float = true;
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(ParseErr::Invalid);
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        let raw = &self.text[start..self.pos];
        if is_float {
            // Python float("1e999") is inf; Rust parse agrees.
            let f: f64 = raw.parse().map_err(|_| ParseErr::Invalid)?;
            Ok(Value::Num(Num::Float(f)))
        } else {
            match raw.parse::<i64>() {
                Ok(i) => Ok(Value::Num(Num::Int(i))),
                Err(_) => Ok(Value::Num(Num::Big(raw))),
            }
        }
    }
}

/// Decode a JSON string body that contains escapes. Lone surrogates
/// fall back: Python keeps them as lone-surrogate code points, which a
/// Rust String cannot hold.
fn decode_escaped(raw: &str) -> Result<String, ParseErr> {
    let mut out = String::with_capacity(raw.len());
    let mut chars = raw.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            out.push(c);
            continue;
        }
        match chars.next().ok_or(ParseErr::Invalid)? {
            '"' => out.push('"'),
            '\\' => out.push('\\'),
            '/' => out.push('/'),
            'b' => out.push('\u{0008}'),
            'f' => out.push('\u{000C}'),
            'n' => out.push('\n'),
            'r' => out.push('\r'),
            't' => out.push('\t'),
            'u' => {
                let hex4 = |chars: &mut std::str::Chars<'_>| -> Result<u32, ParseErr> {
                    let mut v: u32 = 0;
                    for _ in 0..4 {
                        let d = chars
                            .next()
                            .and_then(|c| c.to_digit(16))
                            .ok_or(ParseErr::Invalid)?;
                        v = v * 16 + d;
                    }
                    Ok(v)
                };
                let hi = hex4(&mut chars)?;
                if (0xD800..0xDC00).contains(&hi) {
                    // Need a following \uDC00-\uDFFF.
                    let mut lookahead = chars.clone();
                    if lookahead.next() == Some('\\') && lookahead.next() == Some('u') {
                        let lo = hex4(&mut lookahead)?;
                        if (0xDC00..0xE000).contains(&lo) {
                            chars = lookahead;
                            let cp = 0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00);
                            out.push(char::from_u32(cp).ok_or(ParseErr::Fallback)?);
                            continue;
                        }
                    }
                    return Err(ParseErr::Fallback);
                } else if (0xDC00..0xE000).contains(&hi) {
                    return Err(ParseErr::Fallback);
                } else {
                    out.push(char::from_u32(hi).ok_or(ParseErr::Fallback)?);
                }
            }
            _ => return Err(ParseErr::Invalid),
        }
    }
    Ok(out)
}

/// Python `_loads`: strip, json.loads, dict-or-None.
fn loads<'a>(line: &'a str) -> FResult<Option<Value<'a>>> {
    let text = strip_python_ws(line);
    if text.is_empty() {
        return Ok(None);
    }
    let mut parser = Parser {
        text,
        bytes: text.as_bytes(),
        pos: 0,
    };
    match parser.value(0) {
        Ok(v) => {
            parser.ws();
            if parser.pos != parser.bytes.len() {
                return Ok(None); // trailing garbage: Python raises
            }
            Ok(match v {
                Value::Obj(_) => Some(v),
                _ => None,
            })
        }
        Err(ParseErr::Invalid) => Ok(None),
        Err(ParseErr::Fallback) => Err(Fallback),
    }
}

// ---------------------------------------------------------------------------
// Python string semantics
// ---------------------------------------------------------------------------

/// Python str.isspace() set (str.strip/split use it).
fn is_python_ws(c: char) -> bool {
    matches!(
        c,
        '\t' | '\n'
            | '\u{000B}'
            | '\u{000C}'
            | '\r'
            | ' '
            | '\u{001C}'
            | '\u{001D}'
            | '\u{001E}'
            | '\u{001F}'
            | '\u{0085}'
            | '\u{00A0}'
            | '\u{1680}'
            | '\u{2000}'
            ..='\u{200A}' | '\u{2028}' | '\u{2029}' | '\u{202F}' | '\u{205F}' | '\u{3000}'
    )
}

fn strip_python_ws(s: &str) -> &str {
    s.trim_matches(is_python_ws)
}

/// Python `_truncate`: collapse whitespace, cap at TITLE_MAX chars.
fn truncate(text: &str) -> String {
    let flat = text
        .split(is_python_ws)
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    if flat.chars().count() <= TITLE_MAX {
        flat
    } else {
        let head: String = flat.chars().take(TITLE_MAX - 1).collect();
        format!("{}…", head.trim_end_matches(is_python_ws))
    }
}

/// Python `_text_of`.
fn text_of(content: Option<&Value<'_>>) -> String {
    match content {
        Some(Value::Str(s)) => s.to_string(),
        Some(Value::Obj(_)) => content
            .and_then(|c| c.get("text"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        Some(Value::Arr(blocks)) => {
            let mut parts: Vec<&str> = Vec::new();
            for block in blocks {
                match block {
                    Value::Str(s) => parts.push(s),
                    Value::Obj(_) => {
                        let kind = block.get("type").and_then(Value::as_str);
                        if matches!(kind, Some("text" | "input_text" | "output_text")) {
                            if let Some(piece) = block.get("text").and_then(Value::as_str) {
                                parts.push(piece);
                            }
                        }
                    }
                    _ => {}
                }
            }
            parts
                .into_iter()
                .filter(|p| !p.is_empty())
                .collect::<Vec<_>>()
                .join("\n")
        }
        _ => String::new(),
    }
}

/// Python `_is_real_prompt`.
fn is_real_prompt(text: &str) -> bool {
    if text.is_empty() {
        return false;
    }
    let stripped = text.trim_start_matches(is_python_ws);
    if !stripped.starts_with('<') {
        return true;
    }
    ![
        "<environment_context",
        "<user_instructions",
        "<permissions",
        "<command-",
        "<local-command",
        "[escaped: system-reminder",
        "<workspace",
    ]
    .iter()
    .any(|p| stripped.starts_with(p))
}

/// Python `_slug_to_path`.
fn slug_to_path(slug: &str) -> String {
    if slug.is_empty() {
        return String::new();
    }
    format!("/{}", slug.trim_start_matches('-').replace('-', "/"))
}

/// Python Path.stem for a file name.
fn python_stem(path: &str) -> String {
    let name = Path::new(path)
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    match name.rfind('.') {
        Some(0) | None => name,
        Some(i) => name[..i].to_string(),
    }
}

// ---------------------------------------------------------------------------
// Python `_parse_ts`
// ---------------------------------------------------------------------------

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    // Howard Hinnant's algorithm; days since 1970-01-01.
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn days_in_month(y: i64, m: i64) -> i64 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if (y % 4 == 0 && y % 100 != 0) || y % 400 == 0 {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

/// Parse the ISO-8601 subset transcripts actually write (plus the common
/// fromisoformat variants). Returns microseconds since epoch, or None for
/// "unsupported" — the caller then falls back to Python rather than
/// guessing, because fromisoformat accepts more shapes than this.
fn parse_iso_us(text: &str) -> Option<i128> {
    let b: Vec<char> = text.chars().collect();
    let digits = |from: usize, n: usize| -> Option<i64> {
        if from + n > b.len() {
            return None;
        }
        let mut v: i64 = 0;
        for c in &b[from..from + n] {
            v = v * 10 + c.to_digit(10)? as i64;
        }
        Some(v)
    };
    // Date: YYYY-MM-DD or YYYYMMDD.
    let (year, month, day, mut pos);
    if b.len() >= 10 && b[4] == '-' && b[7] == '-' {
        year = digits(0, 4)?;
        month = digits(5, 2)?;
        day = digits(8, 2)?;
        pos = 10;
    } else if b.len() >= 8 && b[..8].iter().all(|c| c.is_ascii_digit()) {
        year = digits(0, 4)?;
        month = digits(4, 2)?;
        day = digits(6, 2)?;
        pos = 8;
    } else {
        return None;
    }
    if !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || day < 1
        || day > days_in_month(year, month)
    {
        return None;
    }
    let mut secs: i64 = days_from_civil(year, month, day) * 86_400;
    let mut micros: i64 = 0;
    if pos == b.len() {
        return Some(secs as i128 * 1_000_000);
    }
    // Separator: T, t or space (fromisoformat also allows other single
    // chars in some versions; those fall back).
    if !matches!(b[pos], 'T' | 't' | ' ') {
        return None;
    }
    pos += 1;
    // Time: HH:MM[:SS[.frac]] or HHMM[SS[.frac]] or HH.
    let hour = digits(pos, 2)?;
    pos += 2;
    let mut minute = 0i64;
    let mut second = 0i64;
    if pos < b.len() && b[pos] == ':' {
        pos += 1;
        minute = digits(pos, 2)?;
        pos += 2;
        if pos < b.len() && b[pos] == ':' {
            pos += 1;
            second = digits(pos, 2)?;
            pos += 2;
        }
    } else if pos + 1 < b.len()
        && b[pos].is_ascii_digit()
        && b[pos + 1].is_ascii_digit()
        && !matches!(b.get(pos + 2), Some(':' | '+' | '-'))
    {
        minute = digits(pos, 2)?;
        pos += 2;
        if pos + 1 < b.len() && b[pos].is_ascii_digit() && b[pos + 1].is_ascii_digit() {
            second = digits(pos, 2)?;
            pos += 2;
        }
    }
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    secs += hour * 3600 + minute * 60 + second;
    if pos < b.len() && b[pos] == '.' {
        pos += 1;
        let start = pos;
        while pos < b.len() && b[pos].is_ascii_digit() {
            pos += 1;
        }
        let n = pos - start;
        if n == 0 || n > 6 {
            return None; // >6 digits: let Python decide
        }
        let mut frac = digits(start, n)?;
        for _ in n..6 {
            frac *= 10;
        }
        micros = frac;
    }
    // Offset: Z/z or ±HH:MM[:SS] / ±HHMM / ±HH. Naive means UTC (Python
    // reference replaces tzinfo with UTC).
    let mut offset_secs: i64 = 0;
    if pos < b.len() {
        match b[pos] {
            'Z' | 'z' => pos += 1,
            '+' | '-' => {
                let sign = if b[pos] == '-' { -1 } else { 1 };
                pos += 1;
                let oh = digits(pos, 2)?;
                pos += 2;
                let mut om = 0i64;
                let mut os = 0i64;
                if pos < b.len() && b[pos] == ':' {
                    pos += 1;
                    om = digits(pos, 2)?;
                    pos += 2;
                    if pos < b.len() && b[pos] == ':' {
                        pos += 1;
                        os = digits(pos, 2)?;
                        pos += 2;
                    }
                } else if pos + 1 < b.len()
                    && b[pos].is_ascii_digit()
                    && b[pos + 1].is_ascii_digit()
                {
                    om = digits(pos, 2)?;
                    pos += 2;
                }
                if oh > 23 || om > 59 || os > 59 {
                    return None;
                }
                offset_secs = sign * (oh * 3600 + om * 60 + os);
            }
            _ => return None,
        }
    }
    if pos != b.len() {
        return None;
    }
    Some((secs - offset_secs) as i128 * 1_000_000 + micros as i128)
}

/// Python float(text) for the plain ASCII decimal shapes; None means
/// "not a float literal" (caller tries ISO / 0, or falls back).
fn parse_python_float(text: &str) -> Option<f64> {
    let lower = text.to_ascii_lowercase();
    match lower.as_str() {
        "inf" | "infinity" | "+inf" | "+infinity" => return Some(f64::INFINITY),
        "-inf" | "-infinity" => return Some(f64::NEG_INFINITY),
        "nan" | "+nan" | "-nan" => return Some(f64::NAN),
        _ => {}
    }
    // [+-]? (digits(.digits?)? | .digits) ([eE][+-]?digits)?
    let b: Vec<char> = text.chars().collect();
    let mut i = 0;
    if matches!(b.first(), Some('+' | '-')) {
        i += 1;
    }
    let mut int_digits = 0;
    while i < b.len() && b[i].is_ascii_digit() {
        i += 1;
        int_digits += 1;
    }
    let mut frac_digits = 0;
    if i < b.len() && b[i] == '.' {
        i += 1;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
            frac_digits += 1;
        }
    }
    if int_digits == 0 && frac_digits == 0 {
        return None;
    }
    if i < b.len() && matches!(b[i], 'e' | 'E') {
        i += 1;
        if i < b.len() && matches!(b[i], '+' | '-') {
            i += 1;
        }
        let mut exp_digits = 0;
        while i < b.len() && b[i].is_ascii_digit() {
            i += 1;
            exp_digits += 1;
        }
        if exp_digits == 0 {
            return None;
        }
    }
    if i != b.len() {
        return None;
    }
    text.parse::<f64>().ok()
}

/// Python `_parse_ts`, with Fallback where Python would raise (int(inf))
/// or accept a shape we do not reproduce.
fn parse_ts(value: Option<&Value<'_>>) -> FResult<i64> {
    match value {
        Some(Value::Bool(true)) => Ok(1), // bool is an int subclass
        Some(Value::Bool(false)) => Ok(0),
        Some(Value::Num(Num::Int(i))) => Ok(if *i > 0 { *i } else { 0 }),
        Some(Value::Num(Num::Big(raw))) => {
            if raw.starts_with('-') {
                Ok(0)
            } else {
                Err(Fallback) // huge positive epoch: let Python keep it
            }
        }
        Some(Value::Num(Num::Float(f))) => {
            if f.is_nan() || *f <= 0.0 {
                Ok(0)
            } else if f.is_infinite() || *f > 9.0e18 {
                Err(Fallback) // int(inf) raises in Python; file dropped
            } else {
                Ok(*f as i64) // truncates toward zero, like int()
            }
        }
        Some(Value::Str(s)) => {
            let text = strip_python_ws(s);
            if text.is_empty() {
                return Ok(0);
            }
            // Python float() also accepts underscores and non-ASCII
            // digits; do not guess those.
            if text.contains('_') || !text.is_ascii() {
                return Err(Fallback);
            }
            if let Some(f) = parse_python_float(text) {
                if f.is_nan() {
                    // int(nan) raises ValueError -> caught -> ISO -> 0.
                    return Ok(0);
                }
                if f.is_infinite() {
                    return Err(Fallback); // int(inf): OverflowError
                }
                return Ok(f as i64);
            }
            match parse_iso_us(text) {
                // int(dt.timestamp()) truncates toward zero.
                Some(us) => Ok((us / 1_000_000) as i64),
                None => {
                    // Digit-leading strings might be an ISO shape
                    // fromisoformat accepts (week dates, ...): fall back.
                    // Anything else is 0 in Python too.
                    if text.chars().next().is_some_and(|c| c.is_ascii_digit()) {
                        Err(Fallback)
                    } else {
                        Ok(0)
                    }
                }
            }
        }
        _ => Ok(0),
    }
}

// ---------------------------------------------------------------------------
// Head/tail line reading (Python `_head_tail_lines` seek path)
// ---------------------------------------------------------------------------

/// Byte ranges of Python str.splitlines() lines in `bytes` (which must
/// be valid UTF-8). Boundaries: \n \r \r\n \v \f \x1c-\x1e \x85
/// \u2028 \u2029 — the multi-byte ones are matched as UTF-8 sequences;
/// no boundary byte can occur inside another multi-byte character.
/// Collects at most `first_n` leading ranges and `last_n` trailing
/// ranges; scanning stops early when only leading ranges are wanted.
fn line_ranges(
    bytes: &[u8],
    first_n: usize,
    last_n: usize,
    skip_first: bool,
) -> (Vec<Range<usize>>, Vec<Range<usize>>) {
    let mut first: Vec<Range<usize>> = Vec::new();
    let mut last: std::collections::VecDeque<Range<usize>> = std::collections::VecDeque::new();
    let mut start = 0usize;
    let mut i = 0usize;
    let mut seen = 0usize;
    let mut push = |range: Range<usize>,
                    first: &mut Vec<Range<usize>>,
                    last: &mut std::collections::VecDeque<Range<usize>>| {
        seen += 1;
        if skip_first && seen == 1 {
            return;
        }
        if first.len() < first_n {
            first.push(range.clone());
        }
        if last_n > 0 {
            if last.len() == last_n {
                last.pop_front();
            }
            last.push_back(range);
        }
    };
    while i < bytes.len() {
        let boundary_len = match bytes[i] {
            b'\n' | 0x0B | 0x0C | 0x1C | 0x1D | 0x1E => 1,
            b'\r' => {
                if bytes.get(i + 1) == Some(&b'\n') {
                    2
                } else {
                    1
                }
            }
            0xC2 if bytes.get(i + 1) == Some(&0x85) => 2,
            0xE2 if bytes.get(i + 1) == Some(&0x80)
                && matches!(bytes.get(i + 2), Some(0xA8 | 0xA9)) =>
            {
                3
            }
            _ => 0,
        };
        if boundary_len > 0 {
            push(start..i, &mut first, &mut last);
            i += boundary_len;
            start = i;
            // Head-only scan: nothing beyond the budget is ever read.
            if last_n == 0 && first.len() >= first_n {
                return (first, Vec::new());
            }
        } else {
            i += 1;
        }
    }
    if start < bytes.len() {
        push(start..bytes.len(), &mut first, &mut last);
    }
    (first, last.into_iter().collect())
}

/// Python str.splitlines() (kept for tests / small inputs).
#[cfg(test)]
fn split_python_lines(s: &str) -> Vec<String> {
    let (lines, _) = line_ranges(s.as_bytes(), usize::MAX, 0, false);
    lines.into_iter().map(|r| s[r].to_string()).collect()
}

fn has_line_boundary_bytes(bytes: &[u8]) -> bool {
    bytes
        .iter()
        .any(|&b| matches!(b, b'\r' | 0x0B | 0x0C | 0x1C | 0x1D | 0x1E))
        || bytes.windows(2).any(|w| w == [0xC2, 0x85])
        || bytes
            .windows(3)
            .any(|w| w == [0xE2, 0x80, 0xA8] || w == [0xE2, 0x80, 0xA9])
}

/// Decode the head chunk. Python decodes with errors="replace"; the only
/// replacement we reproduce is a multi-byte char truncated by the
/// HEAD_BYTES cut (it lands in a partial last line either way). Any other
/// invalid UTF-8 falls back, because replacement grouping can differ.
fn decode_head(bytes: &[u8], truncated: bool) -> FResult<String> {
    match std::str::from_utf8(bytes) {
        Ok(s) => Ok(s.to_string()),
        Err(e) if truncated && e.error_len().is_none() => {
            let valid = &bytes[..e.valid_up_to()];
            let mut s = String::from_utf8_lossy(valid).into_owned();
            s.push('\u{FFFD}');
            Ok(s)
        }
        Err(_) => Err(Fallback),
    }
}

/// Tail text + line ranges after Python's "drop the partial first line"
/// rule (the seek may land mid-line and mid-character).
fn decode_tail(bytes: &[u8]) -> FResult<(String, Vec<Range<usize>>)> {
    if let Ok(s) = std::str::from_utf8(bytes) {
        let (_, tail) = line_ranges(s.as_bytes(), 0, TAIL_LINES, true);
        return Ok((s.to_string(), tail));
    }
    // Invalid bytes confined to the dropped partial first line do not
    // affect the result.
    match bytes.iter().position(|&b| b == b'\n') {
        Some(idx) => {
            if has_line_boundary_bytes(&bytes[..idx]) {
                return Err(Fallback);
            }
            let rest = std::str::from_utf8(&bytes[idx + 1..]).map_err(|_| Fallback)?;
            let (_, tail) = line_ranges(rest.as_bytes(), 0, TAIL_LINES, false);
            Ok((rest.to_string(), tail))
        }
        None => {
            if has_line_boundary_bytes(bytes) {
                Err(Fallback)
            } else {
                Ok((String::new(), Vec::new())) // one partial line, dropped
            }
        }
    }
}

/// Head/tail lines as borrowed slices of the two decoded chunks.
struct HeadTail {
    head_text: String,
    tail_text: String,
    head: Vec<Range<usize>>,
    tail: Vec<Range<usize>>,
    tail_in_head: bool,
}

impl HeadTail {
    fn head_lines(&self) -> Vec<&str> {
        self.head
            .iter()
            .map(|r| &self.head_text[r.clone()])
            .collect()
    }
    fn tail_lines(&self) -> Vec<&str> {
        let text = if self.tail_in_head {
            &self.head_text
        } else {
            &self.tail_text
        };
        self.tail.iter().map(|r| &text[r.clone()]).collect()
    }
}

/// (head, tail) lines, or None when the file is unreadable (Python
/// raises OSError and the caller drops that one session).
fn head_tail_lines(path: &str) -> FResult<Option<HeadTail>> {
    let mut file = match File::open(path) {
        Ok(f) => f,
        Err(_) => return Ok(None),
    };
    let meta = match file.metadata() {
        Ok(m) if m.is_file() => m,
        _ => return Ok(None),
    };
    let size = meta.len();
    let head_len = size.min(HEAD_BYTES) as usize;
    let mut head_buf = vec![0u8; head_len];
    let mut read = 0;
    while read < head_len {
        match file.read(&mut head_buf[read..]) {
            Ok(0) => break,
            Ok(n) => read += n,
            Err(_) => return Ok(None),
        }
    }
    head_buf.truncate(read);
    let head_text = decode_head(&head_buf, size > HEAD_BYTES)?;
    if size <= HEAD_BYTES {
        let (head, tail) = line_ranges(
            head_text.as_bytes(),
            META_LINE_BUDGET + 1,
            TAIL_LINES,
            false,
        );
        return Ok(Some(HeadTail {
            head_text,
            tail_text: String::new(),
            head,
            tail,
            tail_in_head: true,
        }));
    }
    let (head, _) = line_ranges(head_text.as_bytes(), META_LINE_BUDGET + 1, 0, false);
    if file.seek(SeekFrom::Start(size - TAIL_BYTES)).is_err() {
        return Ok(None);
    }
    let mut tail_buf = Vec::with_capacity(TAIL_BYTES as usize);
    if Read::by_ref(&mut file)
        .take(TAIL_BYTES)
        .read_to_end(&mut tail_buf)
        .is_err()
    {
        return Ok(None);
    }
    let (tail_text, tail) = decode_tail(&tail_buf)?;
    Ok(Some(HeadTail {
        head_text,
        tail_text,
        head,
        tail,
        tail_in_head: false,
    }))
}

fn mtime_secs(path: &str) -> FResult<i64> {
    // Python _mtime: int(st_mtime), 0 on OSError.
    match std::fs::metadata(path).and_then(|m| m.modified()) {
        Ok(t) => match t.duration_since(std::time::UNIX_EPOCH) {
            Ok(d) => Ok(d.as_secs() as i64),
            Err(_) => Err(Fallback), // pre-epoch: Python keeps negatives
        },
        Err(_) => Ok(0),
    }
}

// ---------------------------------------------------------------------------
// Meta scans — line-for-line mirrors of the Python providers.
// Output is a JSON-ready object; None = dropped session.
// ---------------------------------------------------------------------------

enum Out {
    Null,
    Obj(Vec<(&'static str, OutVal)>),
}
enum OutVal {
    Str(String),
    Int(i64),
}
fn s(v: String) -> OutVal {
    OutVal::Str(v)
}

fn meta_claude(path: &str, slug: &str) -> FResult<Out> {
    let Some(ht) = head_tail_lines(path)? else {
        return Ok(Out::Null);
    };
    let mut title = String::new();
    let mut cwd = String::new();
    let mut last_ts: i64 = 0;
    for (index, line) in ht.head_lines().into_iter().enumerate() {
        if index > META_LINE_BUDGET {
            break;
        }
        let Some(record) = loads(line)? else { continue };
        let stamp = parse_ts(record.get("timestamp"))?;
        if stamp > last_ts {
            last_ts = stamp;
        }
        if cwd.is_empty() {
            if let Some(v) = record.get("cwd").and_then(Value::as_str) {
                if !v.is_empty() {
                    cwd = v.to_string();
                }
            }
        }
        let kind = record.get("type").and_then(Value::as_str);
        if !title.is_empty() || !matches!(kind, Some("user" | "assistant")) {
            continue;
        }
        if record.get("isSidechain").is_some_and(Value::truthy) {
            continue;
        }
        let Some(message) = record.get("message") else {
            continue;
        };
        if !matches!(message, Value::Obj(_))
            || message.get("role").and_then(Value::as_str) != Some("user")
        {
            continue;
        }
        let text = text_of(message.get("content"));
        let text = strip_python_ws(&text);
        if is_real_prompt(text) {
            title = truncate(text);
        }
        if !title.is_empty() && !cwd.is_empty() {
            break;
        }
    }
    for line in ht.tail_lines() {
        let Some(record) = loads(line)? else { continue };
        let stamp = parse_ts(record.get("timestamp"))?;
        if stamp > last_ts {
            last_ts = stamp;
        }
    }
    if title.is_empty() {
        title = if !cwd.is_empty() {
            cwd.clone()
        } else {
            let p = slug_to_path(slug);
            if p.is_empty() {
                slug.to_string()
            } else {
                p
            }
        };
    }
    let cwd_out = if cwd.is_empty() {
        slug_to_path(slug)
    } else {
        cwd
    };
    Ok(Out::Obj(vec![
        ("title", s(title)),
        ("cwd", s(cwd_out)),
        ("ts", OutVal::Int(last_ts)),
    ]))
}

fn meta_codex(path: &str) -> FResult<Out> {
    let Some(ht) = head_tail_lines(path)? else {
        return Ok(Out::Null);
    };
    let mut sid = String::new();
    let mut cwd = String::new();
    let mut title = String::new();
    let mut last_ts: i64 = 0;
    for (index, line) in ht.head_lines().into_iter().enumerate() {
        if index > META_LINE_BUDGET {
            break;
        }
        let Some(record) = loads(line)? else { continue };
        let stamp = parse_ts(record.get("timestamp"))?;
        if stamp > last_ts {
            last_ts = stamp;
        }
        let Some(payload) = record.get("payload") else {
            continue;
        };
        if !matches!(payload, Value::Obj(_)) {
            continue;
        }
        if sid.is_empty() {
            // payload.get("session_id") or payload.get("id")
            let value = match payload.get("session_id") {
                Some(v) if v.truthy() => Some(v),
                _ => payload.get("id"),
            };
            if let Some(v) = value.and_then(Value::as_str) {
                if !v.is_empty() {
                    sid = v.to_string();
                }
            }
        }
        if cwd.is_empty() {
            if let Some(v) = payload.get("cwd").and_then(Value::as_str) {
                if !v.is_empty() {
                    cwd = v.to_string();
                }
            }
        }
        if !title.is_empty() {
            continue;
        }
        let ptype = payload.get("type").and_then(Value::as_str);
        if ptype == Some("message") && payload.get("role").and_then(Value::as_str) == Some("user") {
            let text = text_of(payload.get("content"));
            let text = strip_python_ws(&text);
            if is_real_prompt(text) {
                title = truncate(text);
            }
        } else if ptype == Some("user_message") {
            if let Some(raw) = payload.get("message").and_then(Value::as_str) {
                if is_real_prompt(strip_python_ws(raw)) {
                    title = truncate(raw);
                }
            }
        }
    }
    for line in ht.tail_lines() {
        let Some(record) = loads(line)? else { continue };
        let stamp = parse_ts(record.get("timestamp"))?;
        if stamp > last_ts {
            last_ts = stamp;
        }
    }
    let id = if sid.is_empty() {
        python_stem(path)
    } else {
        sid
    };
    Ok(Out::Obj(vec![
        ("id", s(id)),
        ("cwd", s(cwd)),
        ("title", s(title)),
        ("ts", OutVal::Int(last_ts)),
    ]))
}

/// Python `str(value or "")` for the scalar shapes; containers/floats
/// (whose repr we do not reproduce) fall back.
fn python_str_or_empty(value: Option<&Value<'_>>) -> FResult<String> {
    match value {
        None => Ok(String::new()),
        Some(v) if !v.truthy() => Ok(String::new()),
        Some(Value::Str(text)) => Ok(text.to_string()),
        Some(Value::Bool(true)) => Ok("True".to_string()),
        Some(Value::Num(Num::Int(i))) => Ok(i.to_string()),
        Some(Value::Num(Num::Big(raw))) => Ok(raw.to_string()),
        Some(_) => Err(Fallback),
    }
}

fn meta_pi(path: &str) -> FResult<Out> {
    let Some(ht) = head_tail_lines(path)? else {
        return Ok(Out::Null);
    };
    let mut sid = String::new();
    let mut cwd = String::new();
    let mut title = String::new();
    let mut ts: i64 = 0;
    for line in ht.head_lines() {
        let Some(obj) = loads(line)? else { continue };
        match obj.get("type").and_then(Value::as_str) {
            Some("session") => {
                sid = python_str_or_empty(obj.get("id"))?;
                cwd = python_str_or_empty(obj.get("cwd"))?;
                ts = parse_ts(obj.get("timestamp"))?;
            }
            Some("message") if title.is_empty() => {
                // msg = obj.get("message") or {}
                let msg = obj.get("message");
                match msg {
                    Some(m) if m.truthy() && !matches!(m, Value::Obj(_)) => {
                        // Python: msg.get raises AttributeError and the
                        // caller drops this session.
                        return Ok(Out::Null);
                    }
                    Some(m)
                        if matches!(m, Value::Obj(_))
                            && m.get("role").and_then(Value::as_str) == Some("user") =>
                    {
                        let text = text_of(m.get("content"));
                        let text = strip_python_ws(&text);
                        if is_real_prompt(text) {
                            title = truncate(text);
                        }
                    }
                    _ => {}
                }
            }
            _ => {}
        }
        if !sid.is_empty() && !title.is_empty() {
            break;
        }
    }
    if sid.is_empty() {
        return Ok(Out::Null);
    }
    for line in ht.tail_lines().into_iter().rev() {
        let Some(obj) = loads(line)? else { continue };
        let stamp = parse_ts(obj.get("timestamp"))?;
        if stamp != 0 {
            ts = ts.max(stamp);
            break;
        }
    }
    let ts = if ts != 0 { ts } else { mtime_secs(path)? };
    Ok(Out::Obj(vec![
        ("id", s(sid)),
        ("cwd", s(cwd)),
        ("title", s(title)),
        ("ts", OutVal::Int(ts)),
    ]))
}

/// Python `_codex_index`: {session_id: truncated thread_name}.
fn codex_index(path: &str) -> FResult<BTreeMap<String, String>> {
    let mut index: BTreeMap<String, String> = BTreeMap::new();
    let file = match File::open(path) {
        Ok(f) => f,
        Err(_) => return Ok(index),
    };
    let mut reader = BufReader::new(file);
    let mut total_chars: usize = 0;
    let mut line_no: usize = 0;
    loop {
        // Python _read_lines bounds, checked before each yield.
        if line_no >= MAX_HISTORY_LINES || total_chars > MAX_HISTORY_CHARS {
            break;
        }
        let mut raw: Vec<u8> = Vec::new();
        match reader.read_until(b'\n', &mut raw) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => break, // Python returns the partial index
        }
        // Python text mode translates \r\n and lone \r to \n. Lone \r
        // would split lines differently here: fall back.
        let body = if raw.ends_with(b"\r\n") {
            &raw[..raw.len() - 2]
        } else if raw.ends_with(b"\n") || raw.ends_with(b"\r") {
            &raw[..raw.len() - 1]
        } else {
            &raw[..]
        };
        if body.contains(&b'\r') {
            return Err(Fallback);
        }
        let text = std::str::from_utf8(body).map_err(|_| Fallback)?;
        // len(line) in Python includes the translated newline.
        total_chars +=
            text.chars().count() + usize::from(raw.ends_with(b"\n") || raw.ends_with(b"\r"));
        line_no += 1;
        let clipped: String = text.chars().take(MAX_LINE_CHARS).collect();
        let Some(record) = loads(&clipped)? else {
            continue;
        };
        let sid = match record.get("id") {
            Some(v) if v.truthy() => Some(v),
            _ => record.get("session_id"),
        };
        let name = match record.get("thread_name") {
            Some(v) if v.truthy() => Some(v),
            _ => record.get("title"),
        };
        if let (Some(sid), Some(name)) = (sid.and_then(Value::as_str), name.and_then(Value::as_str))
        {
            if !strip_python_ws(name).is_empty() {
                index.insert(sid.to_string(), truncate(name));
            }
        }
    }
    Ok(index)
}

// ---------------------------------------------------------------------------
// Tokens log scan — mirror of atlas/bin/tokens_cli.py::collect_usage.
//
// The three Python regexes (RE_TOKENS search, RE_START match, RE_DONE
// match) are reproduced with a deterministic matcher instead of a regex
// engine: every quantifier junction in those patterns is forced except
// the status/duration one, which is enumerated explicitly below. Python
// class semantics (verified over all codepoints): \s is exactly the
// str.isspace set (is_python_ws above), \w is alnum + '_', \d is the Nd
// category. A non-ASCII numeric/alphanumeric char is treated as a
// digit/word char for structure but *taints* the attempt: if that
// attempt ultimately matches, the scan declines (Python's capture
// could differ); if it fails, Python fails there too whether the char
// was Nd/L* or Nl/No/a mark, so the search moves on untainted — junk
// and model names containing such chars do not force a fallback.
// Anything else the matcher cannot reproduce — invalid UTF-8 (Python reads
// with errors="replace"), an over-long line/file/number — declines with
// Fallback and the client redoes the scan in Python, so output is
// identical by construction. Records are returned in first-seen
// (dict insertion) order with the raw HH:MM:SS seconds that determine
// their final timestamp; the client applies its own _wallclock + stable
// sort, so date bucketing cannot diverge.
// ---------------------------------------------------------------------------

const TOKENS_MAX_FILE_BYTES: u64 = 128 * 1024 * 1024;
const TOKENS_MAX_LINE_CHARS: usize = 65_536;
/// Python int() refuses >4300 digits by default (and _to_int turns that
/// into None); decline well before any configured limit could differ.
const TOKENS_MAX_DIGITS: usize = 4_000;

#[derive(Debug, Default, PartialEq)]
struct TokenRec {
    rid: String,
    secs: i64,
    protocol: String,
    model: String,
    /// Numbers are kept as normalised decimal text (commas stripped,
    /// leading zeros stripped) and emitted as raw JSON numbers, so
    /// counts beyond i64 stay exact through Python's json parser.
    status: Option<String>,
    input_tokens: Option<String>,
    output_tokens: Option<String>,
    total_tokens: Option<String>,
    cached_tokens: Option<String>,
}

#[derive(Debug, Default, PartialEq)]
struct TokensOut {
    records: Vec<TokenRec>,
    requests_seen: u64,
    token_records: u64,
    files_scanned: u64,
}

/// Python \d: ASCII digits are exact. A non-ASCII numeric char might
/// be Nd (Python matches) or Nl/No (it does not) — std cannot tell, so
/// it matches structurally but taints the attempt (see header).
fn tok_digit(c: char, taint: &mut bool) -> bool {
    if c.is_ascii_digit() {
        true
    } else if !c.is_ascii() && c.is_numeric() {
        *taint = true;
        true
    } else {
        false
    }
}

/// Python \w: ASCII alnum + '_' are exact. A non-ASCII alphanumeric
/// might be a Python word char (L*/Nd/Nl/No) or only Rust-alphabetic
/// (Other_Alphabetic marks) — structural match, tainted attempt.
fn tok_word(c: char, taint: &mut bool) -> bool {
    if c.is_ascii_alphanumeric() || c == '_' {
        true
    } else if !c.is_ascii() && c.is_alphanumeric() {
        *taint = true;
        true
    } else {
        false
    }
}

fn ws_run(chars: &[char], pos: usize) -> usize {
    let mut end = pos;
    while end < chars.len() && is_python_ws(chars[end]) {
        end += 1;
    }
    end
}

/// Required \s+ before a non-whitespace token: the maximal run is the
/// only viable split (a shorter run leaves whitespace where the next
/// token must start), so this is exact, not an approximation.
fn req_ws(chars: &[char], pos: usize) -> Option<usize> {
    let end = ws_run(chars, pos);
    if end > pos {
        Some(end)
    } else {
        None
    }
}

fn lit_at(chars: &[char], pos: usize, lit: &str) -> Option<usize> {
    let mut end = pos;
    for want in lit.chars() {
        if chars.get(end) != Some(&want) {
            return None;
        }
        end += 1;
    }
    Some(end)
}

/// _TS = (\d{2}):(\d{2}):(\d{2}); returns (seconds, end). Hours/minutes/
/// seconds may exceed clock ranges (99:99:99 matches in Python too).
fn ts_at(chars: &[char], pos: usize, taint: &mut bool) -> Option<(i64, usize)> {
    let mut vals = [0i64; 3];
    let mut p = pos;
    for (i, val) in vals.iter_mut().enumerate() {
        for _ in 0..2 {
            match chars.get(p) {
                Some(&c) if tok_digit(c, taint) => {
                    // Exotic digits taint the attempt, so this value is
                    // only ever used when both digits are ASCII.
                    *val = *val * 10 + (c as i64 - '0' as i64).clamp(0, 9);
                    p += 1;
                }
                _ => return None,
            }
        }
        if i < 2 {
            if chars.get(p) != Some(&':') {
                return None;
            }
            p += 1;
        }
    }
    Some((vals[0] * 3600 + vals[1] * 60 + vals[2], p))
}

/// ([0-9a-f]{4,12}) — ASCII only in the Python pattern. A longer hex
/// run can never match: backtracking leaves a hex char where the
/// following \s+ must start.
fn hex_rid(chars: &[char], pos: usize) -> Option<(String, usize)> {
    let mut end = pos;
    while end < chars.len() && (chars[end].is_ascii_digit() || ('a'..='f').contains(&chars[end])) {
        end += 1;
    }
    if (4..=12).contains(&(end - pos)) {
        Some((chars[pos..end].iter().collect(), end))
    } else {
        None
    }
}

fn normalise_number(digits: &str) -> FResult<String> {
    if digits.len() > TOKENS_MAX_DIGITS {
        return Err(Fallback);
    }
    let stripped = digits.trim_start_matches('0');
    Ok(if stripped.is_empty() {
        "0".to_string()
    } else {
        stripped.to_string()
    })
}

/// _NUM = ([0-9][0-9,]*) — ASCII only; _to_int strips the commas, so
/// "1,,2," is 12 exactly as in Python.
fn num_at(chars: &[char], pos: usize) -> FResult<Option<(String, usize)>> {
    if !matches!(chars.get(pos), Some(c) if c.is_ascii_digit()) {
        return Ok(None);
    }
    let mut end = pos;
    let mut digits = String::new();
    while end < chars.len() && (chars[end].is_ascii_digit() || chars[end] == ',') {
        if chars[end] != ',' {
            digits.push(chars[end]);
        }
        end += 1;
    }
    Ok(Some((normalise_number(&digits)?, end)))
}

/// (\d+) status. A non-ASCII numeric char extends the run
/// structurally and taints the attempt.
fn digit_run(chars: &[char], pos: usize, taint: &mut bool) -> FResult<Option<(String, usize)>> {
    let mut end = pos;
    while end < chars.len() && tok_digit(chars[end], taint) {
        end += 1;
    }
    if end == pos {
        return Ok(None);
    }
    let digits: String = chars[pos..end].iter().collect();
    Ok(Some((normalise_number(&digits)?, end)))
}

/// [\d.]+s duration (".5s" and "8..s" match in Python; "8ss" cannot:
/// the maximal run is forced because a shorter run leaves a digit/dot
/// where the literal s must be).
fn duration_at(chars: &[char], pos: usize, taint: &mut bool) -> Option<usize> {
    let mut end = pos;
    while end < chars.len() && (tok_digit(chars[end], taint) || chars[end] == '.') {
        end += 1;
    }
    if end > pos && chars.get(end) == Some(&'s') {
        Some(end + 1)
    } else {
        None
    }
}

/// [\d,]+ tok/s count (leading commas match in Python).
fn count_run(chars: &[char], pos: usize, taint: &mut bool) -> Option<usize> {
    let mut end = pos;
    while end < chars.len() && (tok_digit(chars[end], taint) || chars[end] == ',') {
        end += 1;
    }
    if end > pos {
        Some(end)
    } else {
        None
    }
}

/// \w+ level word.
fn word_run(chars: &[char], pos: usize, taint: &mut bool) -> Option<usize> {
    let mut end = pos;
    while end < chars.len() && tok_word(chars[end], taint) {
        end += 1;
    }
    if end > pos {
        Some(end)
    } else {
        None
    }
}

/// \S+ field (protocol/model). Whitespace is the exact Python set, so
/// any other char — ESC, bidi controls, emoji — is field content and
/// goes through sanitize_log_field exactly as in Python.
fn nonws_run(chars: &[char], pos: usize) -> Option<(String, usize)> {
    let mut end = pos;
    while end < chars.len() && !is_python_ws(chars[end]) {
        end += 1;
    }
    if end > pos {
        Some((chars[pos..end].iter().collect(), end))
    } else {
        None
    }
}

struct TokMatch {
    secs: i64,
    rid: String,
    status: Option<String>,
    input_tokens: String,
    output_tokens: String,
    total_tokens: String,
    cached_tokens: Option<String>,
}

/// The one genuinely ambiguous junction in RE_TOKENS:
///   rid \s+ (\d+)? \s+ [\d.]+s
/// `p` is just after the maximal whitespace run of length `ws_len`.
/// Regex order is: status = full digit run (a shorter status leaves a
/// digit where \s+ must start), else status absent with the whitespace
/// split across the two \s+ (needs ws_len >= 2; this is how
/// "rid  8.08s" matches with status None while "rid 8.08s" cannot).
/// The two paths are mutually exclusive — after the digit run comes
/// either whitespace (status path) or 's'/'.' (duration path) — so
/// trying them in regex order is exact.
fn status_duration(
    chars: &[char],
    ws_len: usize,
    p: usize,
    taint: &mut bool,
) -> FResult<Option<(Option<String>, usize)>> {
    // Each path taints locally; only the winning path's taint counts.
    let mut probe = false;
    if p < chars.len() && tok_digit(chars[p], &mut probe) {
        let mut path_taint = probe;
        let (status, q) = digit_run(chars, p, &mut path_taint)?.expect("digit checked");
        if let Some(w) = req_ws(chars, q) {
            if let Some(end) = duration_at(chars, w, &mut path_taint) {
                *taint |= path_taint;
                return Ok(Some((Some(status), end)));
            }
        }
        if ws_len >= 2 {
            let mut path_taint = false;
            if let Some(end) = duration_at(chars, p, &mut path_taint) {
                *taint |= path_taint;
                return Ok(Some((None, end)));
            }
        }
        return Ok(None);
    }
    if ws_len >= 2 {
        let mut path_taint = false;
        if let Some(end) = duration_at(chars, p, &mut path_taint) {
            *taint |= path_taint;
            return Ok(Some((None, end)));
        }
    }
    Ok(None)
}

/// (?:\s+│\s+[\d,]+\s+tok/s)? — None means the group is absent; the
/// overall match still succeeds (no end anchor in RE_TOKENS).
fn tok_per_sec_group(chars: &[char], pos: usize, taint: &mut bool) -> Option<usize> {
    let p = req_ws(chars, pos)?;
    let p = lit_at(chars, p, "│")?;
    let p = req_ws(chars, p)?;
    // Taint counts only if the group actually matches: a failed group
    // is absent in Python either way, cached capture included.
    let mut group_taint = false;
    let p = count_run(chars, p, &mut group_taint)?;
    let p = req_ws(chars, p)?;
    let end = lit_at(chars, p, "tok/s");
    if end.is_some() {
        *taint |= group_taint;
    }
    end
}

/// (?:\s+│\s+cached\s+_NUM)? — same absent-group semantics.
fn cached_group(chars: &[char], pos: usize) -> FResult<Option<(String, usize)>> {
    let Some(p) = req_ws(chars, pos) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "│") else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "cached") else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    num_at(chars, p)
}

fn match_tokens_at(chars: &[char], start: usize) -> FResult<Option<TokMatch>> {
    let mut taint = false;
    let Some((secs, p)) = ts_at(chars, start, &mut taint) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let mut level_end = None;
    for level in ["SUCCESS", "INFO", "WARNING", "ERROR"] {
        if let Some(e) = lit_at(chars, p, level) {
            level_end = Some(e);
            break;
        }
    }
    let Some(p) = level_end else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    if !matches!(chars.get(p), Some('✓' | '✗')) {
        return Ok(None);
    }
    let Some(p) = req_ws(chars, p + 1) else {
        return Ok(None);
    };
    let Some((rid, p)) = hex_rid(chars, p) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    // req_ws consumed the maximal run; recover its length for the
    // status/duration junction by scanning back over whitespace (the
    // rid itself is hex, never whitespace, so this stops at the rid).
    let mut ws_start = p;
    while ws_start > 0 && is_python_ws(chars[ws_start - 1]) {
        ws_start -= 1;
    }
    let Some((status, p)) = status_duration(chars, p - ws_start, p, &mut taint)? else {
        return Ok(None);
    };
    // \s+│\s+IN\s+NUM\s+│\s+OUT\s+NUM\s+│\s+TOTAL\s+NUM
    let mut p = p;
    let mut nums: Vec<String> = Vec::new();
    for label in ["IN", "OUT", "TOTAL"] {
        let Some(q) = req_ws(chars, p) else {
            return Ok(None);
        };
        let Some(q) = lit_at(chars, q, "│") else {
            return Ok(None);
        };
        let Some(q) = req_ws(chars, q) else {
            return Ok(None);
        };
        let Some(q) = lit_at(chars, q, label) else {
            return Ok(None);
        };
        let Some(q) = req_ws(chars, q) else {
            return Ok(None);
        };
        let Some((num, q)) = num_at(chars, q)? else {
            return Ok(None);
        };
        nums.push(num);
        p = q;
    }
    let mut cached_tokens = None;
    if let Some(e) = tok_per_sec_group(chars, p, &mut taint) {
        p = e;
    }
    if let Some((cached, _e)) = cached_group(chars, p)? {
        cached_tokens = Some(cached);
    }
    if taint {
        return Err(Fallback);
    }
    let mut nums = nums.into_iter();
    Ok(Some(TokMatch {
        secs,
        rid,
        status,
        input_tokens: nums.next().expect("IN"),
        output_tokens: nums.next().expect("OUT"),
        total_tokens: nums.next().expect("TOTAL"),
        cached_tokens,
    }))
}

/// RE_TOKENS.search: leftmost match wins, including a timestamp nested
/// inside junk or a model name.
fn match_tokens_search(chars: &[char]) -> FResult<Option<TokMatch>> {
    for start in 0..chars.len() {
        // A match must start with a \d; other positions cannot match
        // in Python either, exotic numerics included via the taint path.
        let c = chars[start];
        if !c.is_ascii_digit() && (c.is_ascii() || !c.is_numeric()) {
            continue;
        }
        if let Some(m) = match_tokens_at(chars, start)? {
            return Ok(Some(m));
        }
    }
    Ok(None)
}

struct StartMatch {
    secs: i64,
    rid: String,
    protocol: String,
    model: String,
}

/// RE_START.match (anchored): TS \s+ \w+ \s+ ▶ \s+ rid \s+ protocol
/// \s+ model — the optional trailing field is ignored by Python, and
/// protocol/model are maximal \S+ runs (a shorter run leaves a
/// non-whitespace char where \s+ must start).
fn match_start(chars: &[char]) -> FResult<Option<StartMatch>> {
    let mut taint = false;
    let Some((secs, p)) = ts_at(chars, 0, &mut taint) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = word_run(chars, p, &mut taint) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "▶") else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some((rid, p)) = hex_rid(chars, p) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some((protocol, p)) = nonws_run(chars, p) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some((model, _p)) = nonws_run(chars, p) else {
        return Ok(None);
    };
    if taint {
        return Err(Fallback);
    }
    Ok(Some(StartMatch {
        secs,
        rid,
        protocol,
        model,
    }))
}

struct DoneMatch {
    rid: String,
    status: Option<String>,
}

/// rid \s+ (\d+)? with no end anchor. The \s+ is required, so a bare
/// trailing rid does not match, but "rid " / "rid\n" match with status
/// None and "rid 200abc" matches with status 200.
fn done_tail(chars: &[char], pos: usize, taint: &mut bool) -> FResult<Option<DoneMatch>> {
    let Some((rid, p)) = hex_rid(chars, pos) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let status = digit_run(chars, p, taint)?.map(|(s, _)| s);
    Ok(Some(DoneMatch { rid, status }))
}

/// RE_DONE.match (anchored): TS \s+ \w+ \s+ [✓✗] \s+ (?:REQ\s+)? rid…
/// "REQ" is not hex, so the optional group is unambiguous: try it
/// first (regex order), then without it.
fn match_done(chars: &[char]) -> FResult<Option<DoneMatch>> {
    let mut taint = false;
    let Some((_secs, p)) = ts_at(chars, 0, &mut taint) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = word_run(chars, p, &mut taint) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    if !matches!(chars.get(p), Some('✓' | '✗')) {
        return Ok(None);
    }
    let Some(p) = req_ws(chars, p + 1) else {
        return Ok(None);
    };
    if let Some(e) = lit_at(chars, p, "REQ") {
        if let Some(w) = req_ws(chars, e) {
            let mut path_taint = taint;
            if let Some(m) = done_tail(chars, w, &mut path_taint)? {
                if path_taint {
                    return Err(Fallback);
                }
                return Ok(Some(m));
            }
        }
    }
    match done_tail(chars, p, &mut taint)? {
        Some(_m) if taint => Err(Fallback),
        other => Ok(other),
    }
}

/// End (exclusive) of the ANSI escape at `i` (chars[i] is ESC), trying
/// _ANSI_ANY_RE's alternatives in order: OSC (BEL or ST terminated),
/// CSI, Fe escape, lone ESC. An unterminated OSC falls through to the
/// Fe alternative (ESC ] is two chars, payload stays); an incomplete
/// CSI falls through to the lone ESC ('[' is not an Fe final).
fn ansi_escape_end(chars: &[char], i: usize) -> usize {
    if let Some(&next) = chars.get(i + 1) {
        match next {
            ']' => {
                let mut j = i + 2;
                while j < chars.len() && chars[j] != '\u{07}' && chars[j] != '\u{1b}' {
                    j += 1;
                }
                if chars.get(j) == Some(&'\u{07}') {
                    return j + 1;
                }
                if chars.get(j) == Some(&'\u{1b}') && chars.get(j + 1) == Some(&'\\') {
                    return j + 2;
                }
                return i + 2;
            }
            '[' => {
                let mut j = i + 2;
                while j < chars.len() && ('\u{30}'..='\u{3f}').contains(&chars[j]) {
                    j += 1;
                }
                while j < chars.len() && ('\u{20}'..='\u{2f}').contains(&chars[j]) {
                    j += 1;
                }
                if j < chars.len() && ('\u{40}'..='\u{7e}').contains(&chars[j]) {
                    return j + 1;
                }
                return i + 1;
            }
            c if ('@'..='Z').contains(&c) || ('\\'..='_').contains(&c) => {
                return i + 2;
            }
            _ => {}
        }
    }
    i + 1
}

/// _CTRL_RE: C0/C1 controls (tab/newline kept for the split below) and
/// Cf format controls incl. bidi and U+2028/U+2029's neighbours.
fn is_ctrl(c: char) -> bool {
    matches!(
        c,
        '\u{00}'..='\u{08}'
            | '\u{0b}'..='\u{1f}'
            | '\u{7f}'..='\u{9f}'
            | '\u{200b}'..='\u{200f}'
            | '\u{202a}'..='\u{202e}'
            | '\u{2060}'..='\u{2064}'
            | '\u{feff}'
    )
}

/// sanitize_log_field: strip ANSI escapes, strip controls, collapse
/// Python-whitespace runs to single spaces, cap at 128 chars.
fn sanitize_log_field(value: &str) -> String {
    let chars: Vec<char> = value.chars().collect();
    let mut stage = String::new();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '\u{1b}' {
            i = ansi_escape_end(&chars, i);
        } else {
            stage.push(chars[i]);
            i += 1;
        }
    }
    let stage: String = stage.chars().filter(|&c| !is_ctrl(c)).collect();
    let joined = stage
        .split(is_python_ws)
        .filter(|p| !p.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    joined.chars().take(128).collect()
}

/// Python text-mode universal newlines: \r\n and \r become \n, lines
/// keep their translated terminator (the regexes can see it — e.g.
/// RE_DONE's trailing \s+ matches it), and a final unterminated line
/// has none. No phantom line after a trailing terminator.
fn universal_lines(text: &str) -> Vec<String> {
    let bytes = text.as_bytes();
    let mut lines = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i < bytes.len() {
        match bytes[i] {
            b'\n' => {
                lines.push(text[start..=i].to_string());
                i += 1;
                start = i;
            }
            b'\r' => {
                let mut line = text[start..i].to_string();
                line.push('\n');
                lines.push(line);
                i += if bytes.get(i + 1) == Some(&b'\n') {
                    2
                } else {
                    1
                };
                start = i;
            }
            _ => i += 1,
        }
    }
    if start < bytes.len() {
        lines.push(text[start..].to_string());
    }
    lines
}

/// Read one log file. Open failure mirrors Python (counted as scanned,
/// skipped); anything else Python would surface or replace — a
/// non-regular file, an over-cap file, a mid-read error, invalid
/// UTF-8 — declines to the Python scan.
fn read_tokens_file(path: &str) -> FResult<Option<String>> {
    let mut file = match File::open(path) {
        Ok(f) => f,
        Err(_) => return Ok(None),
    };
    let meta = file.metadata().map_err(|_| Fallback)?;
    if !meta.is_file() || meta.len() > TOKENS_MAX_FILE_BYTES {
        return Err(Fallback);
    }
    let mut bytes = Vec::new();
    Read::by_ref(&mut file)
        .take(TOKENS_MAX_FILE_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| Fallback)?;
    if bytes.len() as u64 > TOKENS_MAX_FILE_BYTES {
        return Err(Fallback);
    }
    String::from_utf8(bytes).map(Some).map_err(|_| Fallback)
}

fn tokens_collect(paths: &[String]) -> FResult<TokensOut> {
    let mut out = TokensOut::default();
    let mut index: std::collections::HashMap<String, usize> = std::collections::HashMap::new();
    for path in paths {
        out.files_scanned += 1;
        let Some(text) = read_tokens_file(path)? else {
            continue;
        };
        let mut chars: Vec<char> = Vec::new();
        for line in universal_lines(&text) {
            chars.clear();
            chars.extend(line.chars());
            if chars.len() > TOKENS_MAX_LINE_CHARS {
                return Err(Fallback);
            }
            if let Some(m) = match_tokens_search(&chars)? {
                let idx = match index.get(&m.rid) {
                    Some(&idx) => idx,
                    None => {
                        index.insert(m.rid.clone(), out.records.len());
                        out.records.push(TokenRec {
                            rid: m.rid.clone(),
                            secs: m.secs,
                            ..Default::default()
                        });
                        out.records.len() - 1
                    }
                };
                let rec = &mut out.records[idx];
                rec.secs = m.secs;
                rec.status = m.status;
                rec.input_tokens = Some(m.input_tokens);
                rec.output_tokens = Some(m.output_tokens);
                rec.total_tokens = Some(m.total_tokens);
                rec.cached_tokens = m.cached_tokens;
                out.token_records += 1;
                continue;
            }
            if let Some(m) = match_start(&chars)? {
                let idx = match index.get(&m.rid) {
                    Some(&idx) => idx,
                    None => {
                        index.insert(m.rid.clone(), out.records.len());
                        out.records.push(TokenRec {
                            rid: m.rid.clone(),
                            secs: m.secs,
                            ..Default::default()
                        });
                        out.records.len() - 1
                    }
                };
                let rec = &mut out.records[idx];
                // A start line never moves an existing record's time.
                rec.protocol = sanitize_log_field(&m.protocol);
                rec.model = sanitize_log_field(&m.model);
                out.requests_seen += 1;
                continue;
            }
            if let Some(m) = match_done(&chars)? {
                if let Some(&idx) = index.get(&m.rid) {
                    if out.records[idx].status.is_none() {
                        out.records[idx].status = m.status;
                    }
                }
            }
        }
    }
    Ok(out)
}

fn render_tokens(out: &TokensOut) -> String {
    fn num(out: &mut String, value: &Option<String>) {
        match value {
            Some(v) => out.push_str(v),
            None => out.push_str("null"),
        }
    }
    let mut text = String::from("{\"records\":[");
    for (i, rec) in out.records.iter().enumerate() {
        if i > 0 {
            text.push(',');
        }
        text.push_str("{\"rid\":");
        json_escape(&mut text, &rec.rid);
        text.push_str(",\"secs\":");
        text.push_str(&rec.secs.to_string());
        text.push_str(",\"protocol\":");
        json_escape(&mut text, &rec.protocol);
        text.push_str(",\"model\":");
        json_escape(&mut text, &rec.model);
        text.push_str(",\"status\":");
        num(&mut text, &rec.status);
        text.push_str(",\"input_tokens\":");
        num(&mut text, &rec.input_tokens);
        text.push_str(",\"output_tokens\":");
        num(&mut text, &rec.output_tokens);
        text.push_str(",\"total_tokens\":");
        num(&mut text, &rec.total_tokens);
        text.push_str(",\"cached_tokens\":");
        num(&mut text, &rec.cached_tokens);
        text.push('}');
    }
    text.push_str(&format!(
        "],\"requests_seen\":{},\"token_records\":{},\"files_scanned\":{}}}",
        out.requests_seen, out.token_records, out.files_scanned
    ));
    text
}

// ---------------------------------------------------------------------------
// Log-tail backfill parse — mirror of dashboard log_service.py
// (_ingest's raw entry + parse_line) for one backfill batch.
//
// The Python reference re-runs five anchored regexes plus redact /
// normalize_level / _collapse_key over up to 4,000 lines at dashboard
// boot (~180 ms of regex work measured on the VPS, before _wallclock).
// This subcommand replicates LogTail.backfill's byte-window selection
// exactly (backward 64 KiB chunks, newline/byte caps, first-partial-line
// drop, last-max_lines slice, handover offset) and returns per-line
// entries with raw HH:MM:SS seconds; the client applies _wallclock and
// the record assembly, so state handling cannot diverge.
//
// Parity strategy: a line containing a non-ASCII alphanumeric char
// declines the whole batch (Python \w/\d/\b and upper()/lower() over
// such chars are Unicode-category questions std cannot answer exactly);
// non-ASCII symbols/whitespace (▶ ✓ ✗ ⚠ « », NBSP, ...) are exact via
// is_python_ws. Invalid UTF-8 (Python errors="replace"), an over-long
// line, or a digit run long enough to trip Python's int() digit limit
// also decline. Every regex junction below is forced (maximal runs
// whose shortening leaves a class char where the next literal/class
// cannot start) except the ones enumerated explicitly: RE_WARNREQ's
// \s+ (.+) trailing-whitespace backtrack, RE_DONE's optional status
// group, and redact's bearer-group backtrack.
// ---------------------------------------------------------------------------

const LOGTAIL_MAX_LINE_CHARS: usize = 1_048_576;
const LOGTAIL_MAX_DIGITS: usize = 4_000;

struct RawEntry {
    secs: i64,
    level: String,
    msg: String,
    ck: String,
}

enum Parsed {
    Start {
        secs: i64,
        rid: String,
        provider: String,
        format: String,
        model: String,
        stream: bool,
    },
    KeyReq {
        secs: i64,
        rid: String,
        key_index: String,
        status: String,
    },
    Error {
        secs: i64,
        rid: String,
        status: String,
        detail: String,
    },
    Warn {
        secs: i64,
        rid: String,
        key_index: String,
        status: Option<String>,
        detail: String,
    },
    Done {
        secs: i64,
        rid: String,
        ok: bool,
        status: Option<String>,
        tail: String,
    },
}

struct LogEntry {
    raw: Option<RawEntry>,
    parsed: Option<Parsed>,
}

fn chars_str(chars: &[char]) -> String {
    chars.iter().collect()
}

fn take_chars(text: &str, n: usize) -> String {
    text.chars().take(n).collect()
}

/// ASCII \d+ as a normalised decimal string (Python int() value, raw
/// JSON number on output so big values stay exact). Over-long runs
/// decline: Python int() itself raises past its digit limit, and the
/// fallback reproduces that exactly.
fn ascii_digit_run(chars: &[char], pos: usize) -> FResult<Option<(String, usize)>> {
    let mut end = pos;
    while end < chars.len() && chars[end].is_ascii_digit() {
        end += 1;
    }
    if end == pos {
        return Ok(None);
    }
    if end - pos > LOGTAIL_MAX_DIGITS {
        return Err(Fallback);
    }
    Ok(Some((normalise_number(&chars_str(&chars[pos..end]))?, end)))
}

/// ASCII \w+ (non-ASCII word chars declined the batch already).
fn ascii_word_run(chars: &[char], pos: usize) -> Option<(String, usize)> {
    let mut end = pos;
    while end < chars.len() && (chars[end].is_ascii_alphanumeric() || chars[end] == '_') {
        end += 1;
    }
    if end > pos {
        Some((chars_str(&chars[pos..end]), end))
    } else {
        None
    }
}

fn is_word_char(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_'
}

/// `HH:MM:SS \s+` prefix shared by every log pattern.
fn log_ts_ws(chars: &[char]) -> Option<(i64, usize)> {
    let mut taint = false;
    let (secs, p) = ts_at(chars, 0, &mut taint)?;
    if taint {
        return None; // unreachable: exotic digits declined per line
    }
    req_ws(chars, p).map(|p| (secs, p))
}

/// `\w+ \s+` level word; returns (level, end).
fn log_level_ws(chars: &[char], pos: usize) -> Option<(String, usize)> {
    let (level, p) = ascii_word_run(chars, pos)?;
    req_ws(chars, p).map(|p| (level, p))
}

fn ci_lit_at(chars: &[char], pos: usize, lit: &str) -> Option<usize> {
    let mut end = pos;
    for want in lit.chars() {
        match chars.get(end) {
            Some(&c) if c.eq_ignore_ascii_case(&want) => end += 1,
            _ => return None,
        }
    }
    Some(end)
}

fn contains_ci(chars: &[char], lit: &str) -> bool {
    (0..chars.len()).any(|i| ci_lit_at(chars, i, lit).is_some())
}

// -- redact(): the four _SECRET_PATTERNS subs, in order ---------------------

fn redact_sub<F>(chars: &[char], matcher: F) -> Vec<char>
where
    F: Fn(&[char], usize) -> Option<usize>,
{
    let mut out: Vec<char> = Vec::with_capacity(chars.len());
    let mut i = 0;
    while i < chars.len() {
        if let Some(end) = matcher(chars, i) {
            out.extend("«redacted»".chars());
            i = end;
        } else {
            out.push(chars[i]);
            i += 1;
        }
    }
    out
}

/// `sk-[A-Za-z0-9_-]{8,}` / `nvapi-...` (literal is case-sensitive).
fn secret_prefix_match(lit: &'static str) -> impl Fn(&[char], usize) -> Option<usize> {
    move |chars, i| {
        let p = lit_at(chars, i, lit)?;
        let mut end = p;
        while end < chars.len()
            && (chars[end].is_ascii_alphanumeric() || chars[end] == '_' || chars[end] == '-')
        {
            end += 1;
        }
        if end - p >= 8 {
            Some(end)
        } else {
            None
        }
    }
}

/// `(?i)(authorization|api[_-]?key)\s*["']?\s*[:=]\s*["']?(?:bearer\s+)?
/// [^\s"',}]+` — every junction is forced (see header) except the bearer
/// group, which backtracks when no token follows it ("...= bearer "
/// redacts just "bearer" as the token).
fn secret_assign_match(chars: &[char], i: usize) -> Option<usize> {
    let name_end = if let Some(e) = ci_lit_at(chars, i, "authorization") {
        e
    } else {
        let p = ci_lit_at(chars, i, "api")?;
        // api[_-]?key: greedy separator first, then without.
        if matches!(chars.get(p), Some('_' | '-')) {
            if let Some(e) = ci_lit_at(chars, p + 1, "key") {
                e
            } else {
                ci_lit_at(chars, p, "key")?
            }
        } else {
            ci_lit_at(chars, p, "key")?
        }
    };
    let mut p = ws_run(chars, name_end);
    if matches!(chars.get(p), Some('"' | '\'')) {
        p = ws_run(chars, p + 1);
    }
    if !matches!(chars.get(p), Some(':' | '=')) {
        return None;
    }
    p = ws_run(chars, p + 1);
    if matches!(chars.get(p), Some('"' | '\'')) {
        p += 1;
    }
    let token_end = |start: usize| -> Option<usize> {
        let mut end = start;
        while end < chars.len()
            && !is_python_ws(chars[end])
            && !matches!(chars[end], '"' | '\'' | ',' | '}')
        {
            end += 1;
        }
        if end > start {
            Some(end)
        } else {
            None
        }
    };
    if let Some(b) = ci_lit_at(chars, p, "bearer") {
        let w = ws_run(chars, b);
        if w > b {
            if let Some(end) = token_end(w) {
                return Some(end);
            }
        }
    }
    token_end(p)
}

/// `(?i)\bbearer\s+[A-Za-z0-9._\-~+/=]{8,}`.
fn bearer_match(chars: &[char], i: usize) -> Option<usize> {
    if i > 0 && is_word_char(chars[i - 1]) {
        return None; // \b: 'b' is a word char, previous must not be
    }
    let p = ci_lit_at(chars, i, "bearer")?;
    let p = req_ws(chars, p)?;
    let mut end = p;
    while end < chars.len()
        && (chars[end].is_ascii_alphanumeric()
            || matches!(chars[end], '.' | '_' | '-' | '~' | '+' | '/' | '='))
    {
        end += 1;
    }
    if end - p >= 8 {
        Some(end)
    } else {
        None
    }
}

fn redact_chars(chars: &[char]) -> Vec<char> {
    let stage = redact_sub(chars, secret_prefix_match("sk-"));
    let stage = redact_sub(&stage, secret_prefix_match("nvapi-"));
    let stage = redact_sub(&stage, secret_assign_match);
    redact_sub(&stage, bearer_match)
}

fn redact_str(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    chars_str(&redact_chars(&chars))
}

/// summarize_error_body: keep only "type"/"message" string pairs.
fn summarize_error_body(body: &[char]) -> String {
    let mut kept: Vec<String> = Vec::new();
    let mut i = 0;
    while i < body.len() {
        let matched = (|| -> Option<usize> {
            let p = lit_at(body, i, "\"type\"")
                .or_else(|| lit_at(body, i, "\"message\""))?;
            let p = ws_run(body, p);
            if body.get(p) != Some(&':') {
                return None;
            }
            let p = ws_run(body, p + 1);
            if body.get(p) != Some(&'"') {
                return None;
            }
            let mut end = p + 1;
            while end < body.len() && body[end] != '"' {
                end += 1;
            }
            if end < body.len() {
                Some(end + 1)
            } else {
                None
            }
        })();
        match matched {
            Some(end) => {
                kept.push(chars_str(&body[i..end]));
                i = end;
            }
            None => i += 1,
        }
    }
    let joined = if kept.is_empty() {
        "«body omitted»".to_string()
    } else {
        kept.join(" ")
    };
    take_chars(&redact_str(&joined), 300)
}

// -- normalize_level / _collapse_key ----------------------------------------

/// RE_STATUS search: `status=(\d{3})`, leftmost; a 4th digit is allowed
/// (capture is still the first three).
fn status_search(chars: &[char]) -> Option<String> {
    for i in 0..chars.len() {
        if let Some(p) = lit_at(chars, i, "status=") {
            if p + 3 <= chars.len() && chars[p..p + 3].iter().all(|c| c.is_ascii_digit()) {
                let digits = chars_str(&chars[p..p + 3]);
                return normalise_number(&digits).ok();
            }
        }
    }
    None
}

/// `[✗⚠]\s+(?:REQ\s+)?[0-9a-f]{4,12}\s+(\d{3})` search (the rid length
/// is forced to the full hex run: a shorter rid leaves a hex char where
/// \s+ must start, a run over 12 can never match).
fn mark_status_search(chars: &[char]) -> Option<String> {
    for i in 0..chars.len() {
        if !matches!(chars[i], '✗' | '⚠') {
            continue;
        }
        let Some(p) = req_ws(chars, i + 1) else {
            continue;
        };
        let mut starts = vec![p];
        if let Some(e) = lit_at(chars, p, "REQ") {
            if let Some(w) = req_ws(chars, e) {
                starts.insert(0, w); // regex tries the REQ group first
            }
        }
        for start in starts {
            let Some((_rid, p)) = hex_rid(chars, start) else {
                continue;
            };
            let Some(p) = req_ws(chars, p) else {
                continue;
            };
            if p + 3 <= chars.len() && chars[p..p + 3].iter().all(|c| c.is_ascii_digit()) {
                let digits = chars_str(&chars[p..p + 3]);
                return normalise_number(&digits).ok();
            }
        }
    }
    None
}

fn normalize_level(level: &str, msg: &str) -> String {
    let upper: String = level.chars().map(|c| c.to_ascii_uppercase()).collect();
    let lvl = match upper.as_str() {
        "WARN" => "WARNING".to_string(),
        "FATAL" | "CRITICAL" => "ERROR".to_string(),
        _ => upper,
    };
    if lvl == "ERROR" || lvl == "SUCCESS" {
        return lvl;
    }
    let msg_chars: Vec<char> = msg.chars().collect();
    let status = status_search(&msg_chars).or_else(|| mark_status_search(&msg_chars));
    if msg.contains("upstream_error_body") || msg.contains('✗') {
        return "ERROR".to_string();
    }
    if let Some(status) = &status {
        // status is a normalised 3-digit capture: compare as integer.
        let value: i64 = status.parse().unwrap_or(0);
        if value >= 400 {
            if value == 408 || value == 429 || contains_ci(&msg_chars, "retry") {
                return "WARNING".to_string();
            }
            return "ERROR".to_string();
        }
    }
    if msg.contains("upstream rejected") || msg.contains("all keys unhealthy") {
        return if lvl == "INFO" {
            "WARNING".to_string()
        } else {
            lvl
        };
    }
    if lvl.is_empty() {
        "INFO".to_string()
    } else {
        lvl
    }
}

fn collapse_key(msg: &str) -> String {
    let chars: Vec<char> = msg.chars().collect();
    // statuses = RE_COLLAPSE_STATUS.findall (non-overlapping, leftmost)
    let mut statuses: Vec<String> = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        match lit_at(&chars, i, "status=") {
            Some(p)
                if p + 3 <= chars.len()
                    && chars[p..p + 3].iter().all(|c| c.is_ascii_digit()) =>
            {
                statuses.push(chars_str(&chars[p..p + 3]));
                i = p + 3;
            }
            _ => i += 1,
        }
    }
    // sub req=[0-9a-f]{4,12} -> req=# (greedy: a 13+ hex run keeps its tail)
    let mut stage: Vec<char> = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        let matched = lit_at(&chars, i, "req=").and_then(|p| {
            let mut end = p;
            while end < chars.len()
                && (chars[end].is_ascii_digit() || ('a'..='f').contains(&chars[end]))
            {
                end += 1;
            }
            if end - p >= 4 {
                Some(p + (end - p).min(12))
            } else {
                None
            }
        });
        match matched {
            Some(end) => {
                stage.extend("req=#".chars());
                i = end;
            }
            None => {
                stage.push(chars[i]);
                i += 1;
            }
        }
    }
    // sub \b[0-9a-f]{8,}\b -> # (maximal run, word-char neighbours)
    let mut stage2: Vec<char> = Vec::new();
    let mut i = 0;
    while i < stage.len() {
        let c = stage[i];
        if c.is_ascii_digit() || ('a'..='f').contains(&c) {
            let mut end = i;
            while end < stage.len()
                && (stage[end].is_ascii_digit() || ('a'..='f').contains(&stage[end]))
            {
                end += 1;
            }
            let left_ok = i == 0 || !is_word_char(stage[i - 1]);
            let right_ok = end >= stage.len() || !is_word_char(stage[end]);
            if end - i >= 8 && left_ok && right_ok {
                stage2.push('#');
            } else {
                stage2.extend_from_slice(&stage[i..end]);
            }
            i = end;
        } else {
            stage2.push(c);
            i += 1;
        }
    }
    // sub \d+ -> #
    let mut key = String::new();
    let mut i = 0;
    while i < stage2.len() {
        if stage2[i].is_ascii_digit() {
            key.push('#');
            while i < stage2.len() && stage2[i].is_ascii_digit() {
                i += 1;
            }
        } else {
            key.push(stage2[i]);
            i += 1;
        }
    }
    format!("{}|{}", key, statuses.join(","))
}

// -- parse_line patterns ------------------------------------------------------

fn match_log_start(chars: &[char]) -> Option<Parsed> {
    let (secs, p) = log_ts_ws(chars)?;
    let (_level, p) = log_level_ws(chars, p)?;
    let p = lit_at(chars, p, "▶")?;
    let p = req_ws(chars, p)?;
    let (rid, p) = hex_rid(chars, p)?;
    let p = req_ws(chars, p)?;
    let (tag, p) = nonws_run(chars, p)?;
    let p = req_ws(chars, p)?;
    let (model, _p) = nonws_run(chars, p)?;
    // RE_PROVIDER search over the whole line.
    let mut provider: Option<String> = None;
    for i in 0..chars.len() {
        if i > 0 && is_word_char(chars[i - 1]) {
            continue; // \b before 'p'
        }
        if let Some(p) = lit_at(chars, i, "provider=") {
            let mut end = p;
            while end < chars.len()
                && (chars[end].is_ascii_alphanumeric()
                    || matches!(chars[end], '_' | '.' | '-'))
            {
                end += 1;
            }
            if end > p {
                provider = Some(chars_str(&chars[p..end]));
                break;
            }
        }
    }
    let tag_upper: String = tag.chars().map(|c| c.to_ascii_uppercase()).collect();
    let is_format = matches!(tag_upper.as_str(), "OPENAI" | "ANTHROPIC" | "KILO");
    let provider = match provider {
        Some(p) => p,
        None if is_format => String::new(),
        None => tag.chars().map(|c| c.to_ascii_lowercase()).collect(),
    };
    // "STREAM" in line.upper().split()
    let stream = chars
        .split(|c| is_python_ws(*c))
        .any(|tok| tok.len() == 6 && ci_lit_at(tok, 0, "STREAM") == Some(6));
    Some(Parsed::Start {
        secs,
        rid,
        provider,
        format: if is_format { tag_upper } else { String::new() },
        model,
        stream,
    })
}

fn match_log_keyreq(chars: &[char]) -> FResult<Option<Parsed>> {
    let Some((secs, p)) = log_ts_ws(chars) else {
        return Ok(None);
    };
    let Some((_level, p)) = log_level_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "req=") else {
        return Ok(None);
    };
    let Some((rid, p)) = hex_rid(chars, p) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "key_idx=") else {
        return Ok(None);
    };
    let Some((key_index, p)) = ascii_digit_run(chars, p)? else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "status=") else {
        return Ok(None);
    };
    let Some((status, _p)) = ascii_digit_run(chars, p)? else {
        return Ok(None);
    };
    Ok(Some(Parsed::KeyReq {
        secs,
        rid,
        key_index,
        status,
    }))
}

/// RE_ERRBODY: returns (secs, rid, status-as-written, body chars).
fn match_log_errbody(chars: &[char]) -> FResult<Option<(i64, String, String, usize)>> {
    let Some((secs, p)) = log_ts_ws(chars) else {
        return Ok(None);
    };
    let Some((_level, p)) = log_level_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "req=") else {
        return Ok(None);
    };
    let Some((rid, p)) = hex_rid(chars, p) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "upstream_error_body") else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "status=") else {
        return Ok(None);
    };
    let digit_start = p;
    let Some((_status, p)) = ascii_digit_run(chars, p)? else {
        return Ok(None);
    };
    let status_written = chars_str(&chars[digit_start..p]);
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "body=") else {
        return Ok(None);
    };
    Ok(Some((secs, rid, status_written, p)))
}

fn match_log_warn(chars: &[char]) -> FResult<Option<Parsed>> {
    let Some((secs, p)) = log_ts_ws(chars) else {
        return Ok(None);
    };
    let Some((_level, p)) = log_level_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "req=") else {
        return Ok(None);
    };
    let Some((rid, p)) = hex_rid(chars, p) else {
        return Ok(None);
    };
    let Some(p) = req_ws(chars, p) else {
        return Ok(None);
    };
    let Some(p) = lit_at(chars, p, "key_idx=") else {
        return Ok(None);
    };
    let Some((key_index, p)) = ascii_digit_run(chars, p)? else {
        return Ok(None);
    };
    // \s+ (.+): maximal whitespace, but backtrack one char when the rest
    // is all whitespace so (.+) still gets its single character.
    let w = ws_run(chars, p);
    if w == p {
        return Ok(None);
    }
    let rest_start = if w < chars.len() {
        w
    } else if w - p >= 2 {
        w - 1
    } else {
        return Ok(None);
    };
    let rest = &chars[rest_start..];
    let status = status_search(rest);
    let detail = take_chars(&chars_str(&redact_chars(rest)), 200);
    Ok(Some(Parsed::Warn {
        secs,
        rid,
        key_index,
        status,
        detail,
    }))
}

fn match_log_done(chars: &[char]) -> FResult<Option<Parsed>> {
    let Some((secs, p)) = log_ts_ws(chars) else {
        return Ok(None);
    };
    let Some((level, p)) = log_level_ws(chars, p) else {
        return Ok(None);
    };
    if !matches!(chars.get(p), Some('✓' | '✗' | '⚠')) {
        return Ok(None);
    }
    let Some(p) = req_ws(chars, p + 1) else {
        return Ok(None);
    };
    let mut starts = vec![p];
    if let Some(e) = lit_at(chars, p, "REQ") {
        if let Some(w) = req_ws(chars, e) {
            starts.insert(0, w);
        }
    }
    for start in starts {
        let Some((rid, p)) = hex_rid(chars, start) else {
            continue;
        };
        // (?:\s+(\d+))? \s* (\S*): try the status group first; without
        // it the tail is the first non-whitespace run after the rid.
        let mut status: Option<String> = None;
        let mut tail_start = ws_run(chars, p);
        let w = ws_run(chars, p);
        if w > p {
            if let Some((digits, after)) = ascii_digit_run(chars, w)? {
                status = Some(digits);
                tail_start = ws_run(chars, after);
            }
        }
        let tail = match nonws_run(chars, tail_start) {
            Some((tail, _)) => tail,
            None => String::new(),
        };
        let status_ge_400 = status
            .as_deref()
            .map(|s| s.len() > 3 || s.parse::<i64>().unwrap_or(0) >= 400)
            .unwrap_or(false);
        let ok = (level == "SUCCESS" || level == "INFO") && !status_ge_400;
        return Ok(Some(Parsed::Done {
            secs,
            rid,
            ok,
            status,
            tail,
        }));
    }
    Ok(None)
}

fn parse_log_line(chars: &[char]) -> FResult<Option<Parsed>> {
    // if not line.strip(): return None
    if chars.iter().all(|c| is_python_ws(*c)) {
        return Ok(None);
    }
    if let Some(parsed) = match_log_start(chars) {
        return Ok(Some(parsed));
    }
    if let Some(parsed) = match_log_keyreq(chars)? {
        return Ok(Some(parsed));
    }
    if let Some((secs, rid, status_written, body_start)) = match_log_errbody(chars)? {
        let status = normalise_number(&status_written)?;
        return Ok(Some(Parsed::Error {
            secs,
            rid,
            status,
            detail: summarize_error_body(&chars[body_start..]),
        }));
    }
    if let Some(parsed) = match_log_warn(chars)? {
        return Ok(Some(parsed));
    }
    match_log_done(chars)
}

/// _ingest's raw-tail entry (RE_GENERIC + redact/errbody override +
/// normalize_level + _collapse_key).
fn raw_log_entry(chars: &[char]) -> FResult<Option<RawEntry>> {
    let Some((secs, p)) = log_ts_ws(chars) else {
        return Ok(None);
    };
    let Some((level_word, p)) = log_level_ws(chars, p) else {
        return Ok(None);
    };
    let msg_chars = &chars[p..];
    let mut msg = take_chars(&chars_str(&redact_chars(msg_chars)), 300);
    if let Some((_s, rid, status_written, body_start)) = match_log_errbody(chars)? {
        msg = format!(
            "req={} upstream_error_body status={} {}",
            rid,
            status_written,
            summarize_error_body(&chars[body_start..])
        );
    }
    let level = normalize_level(&level_word, &msg);
    let ck = collapse_key(&msg);
    Ok(Some(RawEntry {
        secs,
        level,
        msg,
        ck,
    }))
}

fn log_entry(line: &str) -> FResult<LogEntry> {
    let chars: Vec<char> = line.chars().collect();
    if chars.len() > LOGTAIL_MAX_LINE_CHARS {
        return Err(Fallback);
    }
    if chars
        .iter()
        .any(|c| !c.is_ascii() && c.is_alphanumeric())
    {
        return Err(Fallback);
    }
    Ok(LogEntry {
        raw: raw_log_entry(&chars)?,
        parsed: parse_log_line(&chars)?,
    })
}

struct LogTailOut {
    entries: Vec<LogEntry>,
    handover: u64,
    size: u64,
}

/// LogTail.backfill's window selection, byte for byte.
fn logtail_collect(path: &str, max_lines: i64, max_bytes: u64) -> FResult<LogTailOut> {
    let mut file = File::open(path).map_err(|_| Fallback)?;
    let meta = file.metadata().map_err(|_| Fallback)?;
    if !meta.is_file() {
        return Err(Fallback);
    }
    let size = meta.len();
    if size == 0 {
        return Ok(LogTailOut {
            entries: Vec::new(),
            handover: 0,
            size,
        });
    }
    let mut chunks: Vec<Vec<u8>> = Vec::new();
    let mut data_len: u64 = 0;
    let mut newlines: i64 = 0;
    let mut pos = size;
    while pos > 0 && newlines <= max_lines {
        let step = 65536u64.min(pos).min(max_bytes.saturating_sub(data_len));
        if step == 0 {
            break;
        }
        pos -= step;
        file.seek(SeekFrom::Start(pos)).map_err(|_| Fallback)?;
        let mut chunk = vec![0u8; step as usize];
        file.read_exact(&mut chunk).map_err(|_| Fallback)?;
        newlines += chunk.iter().filter(|b| **b == b'\n').count() as i64;
        data_len += step;
        chunks.push(chunk);
    }
    let mut data: Vec<u8> = Vec::with_capacity(data_len as usize);
    for chunk in chunks.iter().rev() {
        data.extend_from_slice(chunk);
    }
    let last_nl = data.iter().rposition(|b| *b == b'\n');
    let handover = match last_nl {
        Some(idx) => pos + idx as u64 + 1,
        None => pos,
    };
    let text = String::from_utf8(data).map_err(|_| Fallback)?;
    let mut complete: Vec<&str> = text.split('\n').collect();
    complete.pop(); // trailing partial / empty tail is poll()'s
    if pos > 0 && !complete.is_empty() {
        complete.remove(0); // first line may start mid-line
    }
    let complete: Vec<&str> = if max_lines > 0 {
        let keep = (max_lines as usize).min(complete.len());
        complete[complete.len() - keep..].to_vec()
    } else {
        Vec::new()
    };
    let mut entries = Vec::with_capacity(complete.len());
    for line in complete {
        entries.push(log_entry(line)?);
    }
    Ok(LogTailOut {
        entries,
        handover,
        size,
    })
}

fn render_logtail(out: &LogTailOut) -> String {
    fn num(text: &mut String, value: &Option<String>) {
        match value {
            Some(v) => text.push_str(v),
            None => text.push_str("null"),
        }
    }
    fn field_str(text: &mut String, key: &str, value: &str) {
        text.push_str(",\"");
        text.push_str(key);
        text.push_str("\":");
        json_escape(text, value);
    }
    let mut text = String::from("{\"entries\":[");
    for (i, entry) in out.entries.iter().enumerate() {
        if i > 0 {
            text.push(',');
        }
        text.push_str("{\"raw\":");
        match &entry.raw {
            None => text.push_str("null"),
            Some(raw) => {
                text.push_str("{\"secs\":");
                text.push_str(&raw.secs.to_string());
                field_str(&mut text, "level", &raw.level);
                field_str(&mut text, "msg", &raw.msg);
                field_str(&mut text, "ck", &raw.ck);
                text.push('}');
            }
        }
        text.push_str(",\"parsed\":");
        match &entry.parsed {
            None => text.push_str("null"),
            Some(Parsed::Start {
                secs,
                rid,
                provider,
                format,
                model,
                stream,
            }) => {
                text.push_str("{\"kind\":\"start\",\"secs\":");
                text.push_str(&secs.to_string());
                field_str(&mut text, "id", rid);
                field_str(&mut text, "provider", provider);
                field_str(&mut text, "format", format);
                field_str(&mut text, "model", model);
                text.push_str(",\"stream\":");
                text.push_str(if *stream { "true" } else { "false" });
                text.push('}');
            }
            Some(Parsed::KeyReq {
                secs,
                rid,
                key_index,
                status,
            }) => {
                text.push_str("{\"kind\":\"keyreq\",\"secs\":");
                text.push_str(&secs.to_string());
                field_str(&mut text, "id", rid);
                text.push_str(",\"key_index\":");
                text.push_str(key_index);
                text.push_str(",\"status\":");
                text.push_str(status);
                text.push('}');
            }
            Some(Parsed::Error {
                secs,
                rid,
                status,
                detail,
            }) => {
                text.push_str("{\"kind\":\"error\",\"secs\":");
                text.push_str(&secs.to_string());
                field_str(&mut text, "id", rid);
                text.push_str(",\"status\":");
                text.push_str(status);
                field_str(&mut text, "detail", detail);
                text.push('}');
            }
            Some(Parsed::Warn {
                secs,
                rid,
                key_index,
                status,
                detail,
            }) => {
                text.push_str("{\"kind\":\"warn\",\"secs\":");
                text.push_str(&secs.to_string());
                field_str(&mut text, "id", rid);
                text.push_str(",\"key_index\":");
                text.push_str(key_index);
                text.push_str(",\"status\":");
                num(&mut text, status);
                field_str(&mut text, "detail", detail);
                text.push('}');
            }
            Some(Parsed::Done {
                secs,
                rid,
                ok,
                status,
                tail,
            }) => {
                text.push_str("{\"kind\":\"done\",\"secs\":");
                text.push_str(&secs.to_string());
                field_str(&mut text, "id", rid);
                text.push_str(",\"ok\":");
                text.push_str(if *ok { "true" } else { "false" });
                text.push_str(",\"status\":");
                num(&mut text, status);
                field_str(&mut text, "tail", tail);
                text.push('}');
            }
        }
        text.push('}');
    }
    text.push_str(&format!(
        "],\"count\":{},\"handover\":{},\"size\":{}}}",
        out.entries.len(),
        out.handover,
        out.size
    ));
    text
}

// ---------------------------------------------------------------------------
// Vault search scoring — mirror of atlas/vault.py::search's token-overlap
// ranking over indexed chunks (the operator-memory search in store.py is
// the same shape but capped at 1,000 small rows / ~8 ms, so a spawn
// cannot win there; the vault scan is up to 20,000 chunks and measured
// ~1 s of Python regex tokenisation over 16 MB on the VPS).
//
// Protocol (stdin, binary): a header line
//   vaultsearch <limit> <query_len> <n_rows>\n
// then the query bytes, then per row a header line
//   <path_len> <heading_len> <chunk_len>\n
// followed by the three fields' raw UTF-8 bytes. Length-prefixing keeps
// the client's payload build at memcpy speed (no JSON escaping of chunk
// text). Output: {"hits":[[row_index,score],...]} in ranked order, or
// {"__fallback__":true}. Snippet/citation building stays in Python.
//
// _tokens is [a-z0-9]{3,} over lower(): a non-ASCII char is a separator
// exactly unless its lowercase contains an ASCII alphanumeric (İ -> i,
// K -> k), which declines. Accented letters, emoji and punctuation are
// separators in both implementations.
// ---------------------------------------------------------------------------

const VAULT_MAX_INPUT_BYTES: usize = 256 * 1024 * 1024;
const VAULT_MAX_ROWS: usize = 20_000;
const VAULT_MAX_FIELD_BYTES: usize = 4 * 1024 * 1024;

fn vault_exotic(text: &str) -> bool {
    // Fast path: pure ASCII can never lower into a different token.
    !text.is_ascii()
        && text
            .chars()
            .any(|c| !c.is_ascii() && c.to_lowercase().any(|l| l.is_ascii_alphanumeric()))
}

/// Query tokens ([a-z0-9]{3,} over lower(query)), deduplicated.
fn vault_query_tokens(query: &str) -> Vec<Vec<u8>> {
    let bytes = query.as_bytes();
    let mut out: Vec<Vec<u8>> = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_alphanumeric() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_alphanumeric() {
                i += 1;
            }
            if i - start >= 3 {
                let tok: Vec<u8> = bytes[start..i]
                    .iter()
                    .map(|b| b.to_ascii_lowercase())
                    .collect();
                if !out.contains(&tok) {
                    out.push(tok);
                }
            }
        } else {
            i += 1;
        }
    }
    out
}

/// Mark query tokens present in `field` ([a-z0-9]{3,} over lower(field);
/// non-ASCII bytes are separators, exotic chars declined earlier).
/// Byte scan + linear compare against the (small) query set: hashing
/// every token of every chunk cost more than the scan itself.
fn vault_mark_field(
    field: &str,
    query: &[Vec<u8>],
    seen: &mut [bool],
    marked: &mut Vec<usize>,
) -> bool {
    let bytes = field.as_bytes();
    let mut any = false;
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_alphanumeric() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_alphanumeric() {
                i += 1;
            }
            let tok = &bytes[start..i];
            if tok.len() >= 3 {
                for (qi, qt) in query.iter().enumerate() {
                    if qt.len() == tok.len()
                        && qt
                            .iter()
                            .zip(tok.iter())
                            .all(|(a, b)| *a == b.to_ascii_lowercase())
                    {
                        any = true;
                        if !seen[qi] {
                            seen[qi] = true;
                            marked.push(qi);
                        }
                        break;
                    }
                }
            }
        } else {
            i += 1;
        }
    }
    any
}

fn parse_header_usize(bytes: &[u8]) -> Option<usize> {
    if bytes.is_empty() || bytes.len() > 10 {
        return None;
    }
    let mut value: usize = 0;
    for b in bytes {
        if !b.is_ascii_digit() {
            return None;
        }
        value = value.checked_mul(10)?.checked_add((b - b'0') as usize)?;
    }
    Some(value)
}

/// Ranked (row_index, score) hits, or None for malformed input.
fn vault_search(input: &[u8]) -> FResult<Option<Vec<(usize, i64)>>> {
    fn read_line<'a>(input: &'a [u8], pos: &mut usize) -> Option<&'a [u8]> {
        let start = *pos;
        while *pos < input.len() && input[*pos] != b'\n' {
            *pos += 1;
            if *pos - start > 128 {
                return None;
            }
        }
        if *pos >= input.len() {
            return None;
        }
        let line = &input[start..*pos];
        *pos += 1;
        Some(line)
    }
    let mut pos = 0usize;
    let Some(header) = read_line(input, &mut pos) else {
        return Ok(None);
    };
    let parts: Vec<&[u8]> = header.split(|b| *b == b' ').collect();
    if parts.len() != 4 || parts[0] != b"vaultsearch" {
        return Ok(None);
    }
    let (Some(limit), Some(query_len), Some(n_rows)) = (
        parse_header_usize(parts[1]),
        parse_header_usize(parts[2]),
        parse_header_usize(parts[3]),
    ) else {
        return Ok(None);
    };
    if limit > 1000 || n_rows > VAULT_MAX_ROWS || query_len > VAULT_MAX_FIELD_BYTES {
        return Ok(None);
    }
    fn take<'a>(input: &'a [u8], pos: &mut usize, len: usize) -> Option<&'a [u8]> {
        if len > VAULT_MAX_FIELD_BYTES || *pos + len > input.len() {
            return None;
        }
        let slice = &input[*pos..*pos + len];
        *pos += len;
        Some(slice)
    }
    let Some(query_bytes) = take(input, &mut pos, query_len) else {
        return Ok(None);
    };
    let Ok(query) = std::str::from_utf8(query_bytes) else {
        return Err(Fallback);
    };
    if vault_exotic(query) {
        return Err(Fallback);
    }
    let query_tokens = vault_query_tokens(query);
    let n_query = query_tokens.len();
    let mut scored: Vec<(usize, i64)> = Vec::new();
    let mut seen: Vec<bool> = vec![false; n_query];
    let mut marked: Vec<usize> = Vec::new();
    for row_idx in 0..n_rows {
        let Some(line) = read_line(input, &mut pos) else {
            return Ok(None);
        };
        let lens: Vec<&[u8]> = line.split(|b| *b == b' ').collect();
        if lens.len() != 3 {
            return Ok(None);
        }
        let (Some(path_len), Some(heading_len), Some(chunk_len)) = (
            parse_header_usize(lens[0]),
            parse_header_usize(lens[1]),
            parse_header_usize(lens[2]),
        ) else {
            return Ok(None);
        };
        let (Some(path_b), Some(heading_b), Some(chunk_b)) = (
            take(input, &mut pos, path_len),
            take(input, &mut pos, heading_len),
            take(input, &mut pos, chunk_len),
        ) else {
            return Ok(None);
        };
        let (Ok(path), Ok(heading), Ok(chunk)) = (
            std::str::from_utf8(path_b),
            std::str::from_utf8(heading_b),
            std::str::from_utf8(chunk_b),
        ) else {
            return Err(Fallback);
        };
        if vault_exotic(path) || vault_exotic(heading) || vault_exotic(chunk) {
            return Err(Fallback);
        }
        // overlap = |q & tokens(chunk + " " + heading + " " + path)|;
        // the space joins make per-field tokenisation equivalent.
        marked.clear();
        vault_mark_field(chunk, &query_tokens, &mut seen, &mut marked);
        vault_mark_field(heading, &query_tokens, &mut seen, &mut marked);
        let title_hit = vault_mark_field(path, &query_tokens, &mut seen, &mut marked);
        let overlap = marked.len() as i64;
        for &qi in &marked {
            seen[qi] = false;
        }
        if n_query > 0 && overlap == 0 {
            continue;
        }
        let score = overlap + if title_hit { 3 } else { 0 };
        scored.push((row_idx, score));
    }
    if pos != input.len() {
        return Ok(None);
    }
    // Python sorted(..., reverse=True) is stable: ties keep row order.
    scored.sort_by(|a, b| b.1.cmp(&a.1));
    scored.truncate(limit);
    Ok(Some(scored))
}

fn render_vault_hits(hits: &[(usize, i64)]) -> String {
    let mut text = String::from("{\"hits\":[");
    for (i, (idx, score)) in hits.iter().enumerate() {
        if i > 0 {
            text.push(',');
        }
        text.push_str(&format!("[{},{}]", idx, score));
    }
    text.push_str("]}");
    text
}

// ---------------------------------------------------------------------------
// JSON output + CLI
// ---------------------------------------------------------------------------

fn json_escape(out: &mut String, text: &str) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{0008}' => out.push_str("\\b"),
            '\u{000C}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

fn render_out(out: &Out) -> String {
    match out {
        Out::Null => "null".to_string(),
        Out::Obj(pairs) => {
            let mut text = String::from("{");
            for (i, (key, value)) in pairs.iter().enumerate() {
                if i > 0 {
                    text.push(',');
                }
                json_escape(&mut text, key);
                text.push(':');
                match value {
                    OutVal::Str(v) => json_escape(&mut text, v),
                    OutVal::Int(v) => text.push_str(&v.to_string()),
                }
            }
            text.push('}');
            text
        }
    }
}

const FALLBACK_LINE: &str = "{\"__fallback__\":true}";

fn request_fields(line: &str) -> Option<(String, String)> {
    let value = loads(line).ok()??;
    let path = value.get("path")?.as_str()?.to_string();
    let slug = value
        .get("slug")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    Some((path, slug))
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());
    match args.get(1).map(String::as_str) {
        Some("health") => {
            let _ = writeln!(out, "OK atlas-cli-helper 0.1");
        }
        Some("meta") => {
            let agent = args.get(2).map(String::as_str).unwrap_or("");
            if !matches!(agent, "claude" | "codex" | "pi") {
                std::process::exit(2);
            }
            let stdin = io::stdin();
            let mut requests: Vec<(String, String)> = Vec::new();
            for line in stdin.lock().lines() {
                let Ok(line) = line else {
                    std::process::exit(2)
                };
                if line.trim().is_empty() {
                    continue;
                }
                let Some(request) = request_fields(&line) else {
                    std::process::exit(2);
                };
                requests.push(request);
            }
            // Files are independent and the scan is CPU-bound: fan the
            // batch over threads (the win Python's GIL cannot match),
            // preserving request order in the output.
            let render_one = |(path, slug): &(String, String)| -> String {
                let result = match agent {
                    "claude" => meta_claude(path, slug),
                    "codex" => meta_codex(path),
                    _ => meta_pi(path),
                };
                match result {
                    Ok(meta) => {
                        // Echo the path so the client can verify row
                        // order/count; a bare null row from a broken
                        // helper must not look like "unreadable file".
                        let mut line = String::from("{\"path\":");
                        json_escape(&mut line, path);
                        line.push_str(",\"meta\":");
                        line.push_str(&render_out(&meta));
                        line.push('}');
                        line
                    }
                    Err(Fallback) => FALLBACK_LINE.to_string(),
                }
            };
            let threads = std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(1)
                .min(4)
                .min(requests.len().max(1));
            let rows: Vec<String> = if threads <= 1 || requests.len() < 32 {
                requests.iter().map(&render_one).collect()
            } else {
                let chunk = requests.len().div_ceil(threads);
                std::thread::scope(|scope| {
                    let handles: Vec<_> = requests
                        .chunks(chunk)
                        .map(|part| {
                            scope.spawn(|| part.iter().map(&render_one).collect::<Vec<_>>())
                        })
                        .collect();
                    handles
                        .into_iter()
                        .flat_map(|h| h.join().unwrap_or_default())
                        .collect()
                })
            };
            for row in rows {
                let _ = writeln!(out, "{row}");
            }
        }
        Some("codex-index") => {
            let stdin = io::stdin();
            let mut lines = stdin.lock().lines();
            let Some(Ok(line)) = lines.next() else {
                std::process::exit(2);
            };
            let Some((path, _)) = request_fields(&line) else {
                std::process::exit(2);
            };
            match codex_index(&path) {
                Ok(index) => {
                    let mut text = String::from("{");
                    for (i, (k, v)) in index.iter().enumerate() {
                        if i > 0 {
                            text.push(',');
                        }
                        json_escape(&mut text, k);
                        text.push(':');
                        json_escape(&mut text, v);
                    }
                    text.push('}');
                    let _ = writeln!(out, "{text}");
                }
                Err(Fallback) => {
                    let _ = writeln!(out, "{FALLBACK_LINE}");
                }
            }
        }
        Some("tokens") => {
            let stdin = io::stdin();
            let mut paths: Vec<String> = Vec::new();
            for line in stdin.lock().lines() {
                let Ok(line) = line else {
                    std::process::exit(2)
                };
                if line.trim().is_empty() {
                    continue;
                }
                let Some((path, _slug)) = request_fields(&line) else {
                    std::process::exit(2);
                };
                paths.push(path);
            }
            match tokens_collect(&paths) {
                Ok(out_data) => {
                    let _ = writeln!(out, "{}", render_tokens(&out_data));
                }
                Err(Fallback) => {
                    let _ = writeln!(out, "{FALLBACK_LINE}");
                }
            }
        }
        Some("logtail") => {
            let stdin = io::stdin();
            let mut lines = stdin.lock().lines();
            let Some(Ok(line)) = lines.next() else {
                std::process::exit(2);
            };
            let Ok(Some(value)) = loads(&line) else {
                std::process::exit(2);
            };
            let (Some(path), Some(max_lines), Some(max_bytes)) = (
                value.get("path").and_then(Value::as_str),
                value.get("max_lines"),
                value.get("max_bytes"),
            ) else {
                std::process::exit(2);
            };
            let (Value::Num(Num::Int(max_lines)), Value::Num(Num::Int(max_bytes))) =
                (max_lines, max_bytes)
            else {
                std::process::exit(2);
            };
            if !(0..=100_000).contains(max_lines) || !(1..=67_108_864).contains(max_bytes) {
                std::process::exit(2);
            }
            match logtail_collect(path, *max_lines, *max_bytes as u64) {
                Ok(out_data) => {
                    let _ = writeln!(out, "{}", render_logtail(&out_data));
                }
                Err(Fallback) => {
                    let _ = writeln!(out, "{FALLBACK_LINE}");
                }
            }
        }
        Some("vaultsearch") => {
            let mut input = Vec::new();
            let read = io::stdin()
                .lock()
                .take((VAULT_MAX_INPUT_BYTES + 1) as u64)
                .read_to_end(&mut input);
            if read.is_err() || input.len() > VAULT_MAX_INPUT_BYTES {
                std::process::exit(2);
            }
            match vault_search(&input) {
                Ok(Some(hits)) => {
                    let _ = writeln!(out, "{}", render_vault_hits(&hits));
                }
                Ok(None) => std::process::exit(2),
                Err(Fallback) => {
                    let _ = writeln!(out, "{FALLBACK_LINE}");
                }
            }
        }
        _ => {
            eprintln!("usage: atlas-cli-helper health|meta <claude|codex|pi>|codex-index|tokens|logtail|vaultsearch");
            std::process::exit(2);
        }
    }
    let _ = out.flush();
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ts(v: Value) -> i64 {
        parse_ts(Some(&v)).unwrap()
    }

    #[test]
    fn parse_ts_shapes() {
        assert_eq!(ts(Value::Num(Num::Int(123))), 123);
        assert_eq!(ts(Value::Num(Num::Int(-5))), 0);
        assert_eq!(ts(Value::Bool(true)), 1);
        assert_eq!(ts(Value::Str("1798667835".into())), 1_798_667_835);
        assert_eq!(ts(Value::Str("123.9".into())), 123);
        assert_eq!(ts(Value::Str("nan".into())), 0);
        assert_eq!(ts(Value::Str("garbage".into())), 0);
        // 2026-02-02T10:00:09Z (same fixture as test_chat_discovery.py)
        assert_eq!(
            ts(Value::Str("2026-02-02T10:00:09.000Z".into())),
            1_770_026_409
        );
        assert_eq!(
            ts(Value::Str("2026-02-02T12:00:09+02:00".into())),
            1_770_026_409
        );
        assert_eq!(ts(Value::Str("2026-02-02".into())), 1_769_990_400);
        // Negative epoch with fraction truncates toward zero.
        assert_eq!(ts(Value::Str("1969-12-31T23:59:59.500Z".into())), 0);
        assert!(parse_ts(Some(&Value::Str("inf".into()))).is_err());
        assert!(parse_ts(Some(&Value::Str("2026-W06-1".into()))).is_err());
    }

    #[test]
    fn truncate_and_text() {
        assert_eq!(truncate("  hello \n\t world  "), "hello world");
        let long = "x".repeat(100);
        let cut = truncate(&long);
        assert_eq!(cut.chars().count(), 60);
        assert!(cut.ends_with('…'));
        // Unicode title: cap counts chars, not bytes.
        let uni = "é".repeat(100);
        assert_eq!(truncate(&uni).chars().count(), 60);
    }

    #[test]
    fn json_parser_python_semantics() {
        let v = loads(r#"{"a":1,"a":2,"b":[true,null,"xA"],"c":NaN}"#)
            .unwrap()
            .unwrap();
        assert_eq!(v.get("a"), Some(&Value::Num(Num::Int(2))));
        assert!(loads("{not json}").unwrap().is_none());
        assert!(loads("[1,2]").unwrap().is_none()); // non-dict -> None
        assert!(loads("").unwrap().is_none());
        assert!(loads(r#"{"a":"\ud800"}"#).is_err()); // lone surrogate
        let pair = loads(r#"{"a":"\ud83d\ude00"}"#).unwrap().unwrap();
        assert_eq!(pair.get("a").and_then(Value::as_str), Some("😀"));
    }

    #[test]
    fn splitlines_boundaries() {
        assert_eq!(split_python_lines("a\nb\r\nc\rd"), vec!["a", "b", "c", "d"]);
        assert_eq!(split_python_lines("a\n"), vec!["a"]);
        assert_eq!(split_python_lines(""), Vec::<String>::new());
        assert_eq!(split_python_lines("a\u{2028}b"), vec!["a", "b"]);
    }

    fn write_temp(name: &str, body: &str) -> String {
        let path = std::env::temp_dir().join(format!(
            "atlas-cli-helper-test-{}-{name}",
            std::process::id()
        ));
        std::fs::write(&path, body).unwrap();
        path.to_string_lossy().into_owned()
    }

    #[test]
    fn claude_meta_fixture() {
        let path = write_temp(
            "claude.jsonl",
            concat!(
                "{\"type\":\"queue-operation\",\"timestamp\":\"2026-01-01T09:00:00Z\"}\n",
                "{\"type\":\"user\",\"timestamp\":\"2026-01-01T10:00:00.000Z\",",
                "\"cwd\":\"/root/atlas\",\"message\":{\"role\":\"user\",",
                "\"content\":\"<command-name>/clear</command-name>\"}}\n",
                "{\"type\":\"user\",\"timestamp\":\"2026-01-01T10:00:01Z\",",
                "\"cwd\":\"/root/atlas\",\"message\":{\"role\":\"user\",",
                "\"content\":[{\"type\":\"text\",\"text\":\"Fix the flaky test\"}]}}\n",
                "{\"type\":\"assistant\",\"timestamp\":\"2026-01-01T10:00:05Z\",",
                "\"message\":{\"role\":\"assistant\",\"content\":\"ok\"}}\n",
            ),
        );
        match meta_claude(&path, "-root-atlas").unwrap() {
            Out::Obj(pairs) => {
                assert_eq!(
                    render_out(&Out::Obj(pairs)),
                    "{\"title\":\"Fix the flaky test\",\"cwd\":\"/root/atlas\",\"ts\":1767261605}"
                );
            }
            Out::Null => panic!("expected meta"),
        }
        // Unreadable -> Null, slug fallback for empty file.
        assert!(matches!(
            meta_claude("/nonexistent/x.jsonl", "-a").unwrap(),
            Out::Null
        ));
        let empty = write_temp("empty.jsonl", "");
        assert_eq!(
            render_out(&meta_claude(&empty, "-tmp-scratch").unwrap()),
            "{\"title\":\"/tmp/scratch\",\"cwd\":\"/tmp/scratch\",\"ts\":0}"
        );
    }

    #[test]
    fn codex_and_pi_meta_fixtures() {
        let codex = write_temp(
            "rollout-abc.jsonl",
            concat!(
                "{\"timestamp\":\"2026-01-01T10:00:00Z\",\"type\":\"session_meta\",",
                "\"payload\":{\"session_id\":\"abc\",\"cwd\":\"/root\"}}\n",
                "{\"timestamp\":\"2026-01-01T10:00:02Z\",\"type\":\"event_msg\",",
                "\"payload\":{\"type\":\"user_message\",\"message\":\"hello codex\"}}\n",
            ),
        );
        assert_eq!(
            render_out(&meta_codex(&codex).unwrap()),
            "{\"id\":\"abc\",\"cwd\":\"/root\",\"title\":\"hello codex\",\"ts\":1767261602}"
        );
        let pi = write_temp(
            "pi.jsonl",
            concat!(
                "{\"type\":\"session\",\"id\":\"pi-1\",\"cwd\":\"/root/atlas\",",
                "\"timestamp\":\"2026-01-01T10:00:00Z\"}\n",
                "{\"type\":\"message\",\"timestamp\":\"2026-01-01T10:00:03Z\",",
                "\"message\":{\"role\":\"user\",\"content\":\"hello pi\"}}\n",
            ),
        );
        assert_eq!(
            render_out(&meta_pi(&pi).unwrap()),
            "{\"id\":\"pi-1\",\"cwd\":\"/root/atlas\",\"title\":\"hello pi\",\"ts\":1767261603}"
        );
        let no_sid = write_temp("pi2.jsonl", "{\"type\":\"message\"}\n");
        assert!(matches!(meta_pi(&no_sid).unwrap(), Out::Null));
    }

    #[test]
    fn codex_index_fixture() {
        let path = write_temp(
            "session_index.jsonl",
            "{\"id\":\"a\",\"thread_name\":\"First title\"}\n\
             {\"id\":\"a\",\"thread_name\":\"Renamed\"}\n\
             {\"session_id\":\"b\",\"title\":\"  spaced   out  \"}\n\
             not json\n",
        );
        let index = codex_index(&path).unwrap();
        assert_eq!(index.get("a").map(String::as_str), Some("Renamed"));
        assert_eq!(index.get("b").map(String::as_str), Some("spaced out"));
        assert!(codex_index("/nonexistent/index.jsonl").unwrap().is_empty());
    }

    #[test]
    fn tokens_sanitize_parity() {
        // Same fixtures as tests/test_tokens_cli.py::TestSanitize plus
        // the ANSI alternation fall-throughs.
        assert_eq!(sanitize_log_field("evil\u{1b}[31mRED"), "evilRED");
        assert_eq!(sanitize_log_field("a\u{1b}[31"), "a[31"); // incomplete CSI
        assert_eq!(sanitize_log_field("a\u{1b}]0;t\u{07}b"), "ab"); // OSC/BEL
        assert_eq!(sanitize_log_field("a\u{1b}]0;t\u{1b}\\b"), "ab"); // OSC/ST
        assert_eq!(sanitize_log_field("a\u{1b}]0;tb"), "a0;tb"); // unterminated OSC
        assert_eq!(sanitize_log_field("a\u{1b}]0;t\u{1b}Xb"), "a0;tb");
        assert_eq!(sanitize_log_field("a\u{1b}\u{1b}[31mb"), "ab");
        assert_eq!(sanitize_log_field("a\u{1b}Pb"), "ab"); // Fe escape
        assert_eq!(sanitize_log_field("a\u{1b}[b"), "a"); // CSI final byte
        assert_eq!(
            sanitize_log_field("x\u{200b}y\u{202e}z\u{feff}w\u{85}v"),
            "xyzwv"
        );
        assert_eq!(sanitize_log_field("\u{1c} a \u{85} b \u{a0} c"), "a b c");
        assert_eq!(sanitize_log_field(&"é".repeat(200)).chars().count(), 128);
        assert_eq!(sanitize_log_field(""), "");
    }

    fn tok_line(s: &str) -> Vec<char> {
        s.chars().collect()
    }

    #[test]
    fn tokens_regex_edges() {
        // Status absent needs the whitespace split: two spaces match,
        // one cannot (the duration would have to be the status).
        let m = match_tokens_search(&tok_line(
            "00:12:48  SUCCESS ✓ 19d0d3  8.08s  │ IN 1 │ OUT 2 │ TOTAL 3",
        ))
        .unwrap()
        .unwrap();
        assert_eq!(m.status, None);
        assert_eq!(m.total_tokens, "3");
        assert!(match_tokens_search(&tok_line(
            "00:12:48  SUCCESS ✓ 19d0d3 8.08s  │ IN 1 │ OUT 2 │ TOTAL 3"
        ))
        .unwrap()
        .is_none());
        // Comma-mangled numbers normalise like _to_int.
        let m = match_tokens_search(&tok_line(
            "00:12:48 SUCCESS ✓ 19d0d3 200 8s │ IN 1,,2, │ OUT 007 │ TOTAL 3 │ cached 4abc",
        ))
        .unwrap()
        .unwrap();
        assert_eq!(m.input_tokens, "12");
        assert_eq!(m.output_tokens, "7");
        assert_eq!(m.cached_tokens.as_deref(), Some("4"));
        // Search is unanchored; tok/s group absent leaves cached to match.
        let m = match_tokens_search(&tok_line(
            "junk 00:12:48 ERROR ✗ abc123 500 .5s │ IN 1 │ OUT 2 │ TOTAL 3 │ cached 9",
        ))
        .unwrap()
        .unwrap();
        assert_eq!(m.status.as_deref(), Some("500"));
        assert_eq!(m.cached_tokens.as_deref(), Some("9"));
        // rid length bounds: 3 and 13 hex chars never match.
        for rid in ["abc", "abcdef0123456"] {
            assert!(match_tokens_search(&tok_line(&format!(
                "00:12:48 SUCCESS ✓ {rid} 200 8s │ IN 1 │ OUT 2 │ TOTAL 3"
            )))
            .unwrap()
            .is_none());
        }
        // Start: anchored, protocol/model maximal, extra field ignored.
        let s = match_start(&tok_line(
            "11:48:37  INFO    ▶ 402e39 ANTHROPIC nvidia/model:free STREAM",
        ))
        .unwrap()
        .unwrap();
        assert_eq!(s.protocol, "ANTHROPIC");
        assert_eq!(s.model, "nvidia/model:free");
        assert!(match_start(&tok_line("11:48:37 INFO ▶ 402e39 ANTHROPIC"))
            .unwrap()
            .is_none());
        // Done: REQ form, trailing-whitespace requirement, status run.
        let d = match_done(&tok_line("11:48:37 SUCCESS ✓ REQ abc123 200abc"))
            .unwrap()
            .unwrap();
        assert_eq!(d.status.as_deref(), Some("200"));
        assert!(match_done(&tok_line("11:48:37 SUCCESS ✓ abc123"))
            .unwrap()
            .is_none());
        let d = match_done(&tok_line("11:48:37 SUCCESS ✓ abc123\n"))
            .unwrap()
            .unwrap();
        assert_eq!(d.status, None);
        // Exotic numeric/alphanumeric chars decline, never guess.
        assert!(match_tokens_search(&tok_line(
            "00:12:48 SUCCESS ✓ abc123 ٢٠٠ 8s │ IN 1 │ OUT 2 │ TOTAL 3"
        ))
        .is_err());
        assert!(match_start(&tok_line("11:48:37 INFé ▶ abc123 P M")).is_err());
        // ...but exotic chars in junk/model fields do not taint: the
        // attempt that probes them fails structurally either way.
        let s = match_start(&tok_line("11:48:37 INFO ▶ abc123 OPENAI modél-߃²/x STREAM"))
            .unwrap()
            .unwrap();
        assert_eq!(s.model, "modél-߃²/x");
        assert!(
            match_tokens_search(&tok_line("garbage ߃² not a token line at all"))
                .unwrap()
                .is_none()
        );
    }

    #[test]
    fn tokens_collect_merge_and_decline() {
        let path = write_temp(
            "tokens.log",
            concat!(
                "11:48:37  INFO    ▶ 402e39 ANTHROPIC nvidia/model:free STREAM\n",
                "11:49:01  SUCCESS ✓ 402e39  200  2.10s  │ IN 1,000 │ OUT 500 ",
                "│ TOTAL 1,500 │ 700 tok/s  │ cached 900\n",
                "11:50:00  INFO    ▶ 402e39 OPENAI other/model STREAM\n",
                "11:51:00  SUCCESS ✓ deadbeef 404\n",
            ),
        );
        let out = tokens_collect(&[path]).unwrap();
        assert_eq!(out.files_scanned, 1);
        assert_eq!(out.requests_seen, 2);
        assert_eq!(out.token_records, 1);
        assert_eq!(out.records.len(), 1);
        let rec = &out.records[0];
        // Later start overwrites protocol/model, never the token time.
        assert_eq!(rec.protocol, "OPENAI");
        assert_eq!(rec.model, "other/model");
        assert_eq!(rec.secs, 11 * 3600 + 49 * 60 + 1);
        assert_eq!(rec.status.as_deref(), Some("200"));
        // Missing file: counted as scanned, skipped (Python open error).
        let out = tokens_collect(&["/nonexistent/atlas-proxy.log".to_string()]).unwrap();
        assert_eq!(out.files_scanned, 1);
        assert!(out.records.is_empty());
        // Invalid UTF-8 declines to Python's errors="replace" scan.
        let bad = std::env::temp_dir().join(format!(
            "atlas-cli-helper-test-{}-tokens-bad.log",
            std::process::id()
        ));
        std::fs::write(&bad, b"11:48:37 INFO \xff\xfe\n").unwrap();
        assert!(tokens_collect(&[bad.to_string_lossy().into_owned()]).is_err());
        // Universal newlines: \r and \r\n both terminate, terminator kept.
        assert_eq!(
            universal_lines("a\rb\r\nc\nd"),
            vec!["a\n", "b\n", "c\n", "d"]
        );
        assert_eq!(universal_lines(""), Vec::<String>::new());
        assert_eq!(universal_lines("a\n"), vec!["a\n"]);
    }
    #[test]
    fn logtail_redact_and_collapse() {
        assert_eq!(redact_str("key sk-abcdefgh1234 end"), "key «redacted» end");
        assert_eq!(redact_str("sk-short"), "sk-short");
        assert_eq!(
            redact_str("Authorization: Bearer abcdefgh1234"),
            "«redacted»"
        );
        assert_eq!(redact_str("api_key='xyz123'"), "«redacted»'");
        // Bearer group backtracks when no token follows it.
        assert_eq!(redact_str("authorization= bearer "), "«redacted» ");
        assert_eq!(redact_str("bearer abcdefgh1234"), "«redacted»");
        assert_eq!(redact_str("xbearer abcdefgh1234"), "xbearer abcdefgh1234");
        assert_eq!(
            collapse_key("req=abcdef1234567 status=500 attempt 12 deadbeefcafe"),
            "req=## status=# attempt # #|500"
        );
        assert_eq!(normalize_level("WARN", "plain"), "WARNING");
        assert_eq!(normalize_level("INFO", "status=429 retry"), "WARNING");
        assert_eq!(normalize_level("INFO", "status=500"), "ERROR");
        assert_eq!(normalize_level("SUCCESS", "status=500"), "SUCCESS");
        assert_eq!(normalize_level("", "plain"), "INFO");
    }

    #[test]
    fn logtail_entry_shapes() {
        let e = log_entry(
            "11:57:05  INFO    ▶ fb34f0 OPENAI baidu/ernie-5.5:free provider=openrouter STREAM",
        )
        .unwrap();
        match e.parsed {
            Some(Parsed::Start {
                provider,
                format,
                model,
                stream,
                ..
            }) => {
                assert_eq!(provider, "openrouter");
                assert_eq!(format, "OPENAI");
                assert_eq!(model, "baidu/ernie-5.5:free");
                assert!(stream);
            }
            _ => panic!("expected start"),
        }
        // Warn trailing-whitespace backtrack: (.+) keeps one space.
        let e = log_entry("11:37:55  WARNING req=2b9ecc key_idx=23   ").unwrap();
        match e.parsed {
            Some(Parsed::Warn { detail, status, .. }) => {
                assert_eq!(detail, " ");
                assert_eq!(status, None);
            }
            _ => panic!("expected warn"),
        }
        // Done without status: tail is the first non-ws run.
        let e = log_entry("11:57:07  SUCCESS ✓ fb34f0 OPENAI/model").unwrap();
        match e.parsed {
            Some(Parsed::Done {
                ok, status, tail, ..
            }) => {
                assert!(ok);
                assert_eq!(status, None);
                assert_eq!(tail, "OPENAI/model");
            }
            _ => panic!("expected done"),
        }
        // Error body: raw msg is summarised, never the body.
        let e = log_entry(
            "11:38:31  ERROR   req=36edb7 upstream_error_body status=400 body={\"type\":\"bad\",\"message\":\"nope\",\"prompt\":\"secret text\"}",
        )
        .unwrap();
        let raw = e.raw.expect("raw");
        assert!(raw.msg.contains("\"type\":\"bad\""));
        assert!(!raw.msg.contains("secret text"));
        assert_eq!(raw.level, "ERROR");
        // Non-ASCII alphanumeric declines; symbols do not.
        assert!(log_entry("11:57:05  INFO    ▶ fb34f0 OPENAI modél STREAM").is_err());
        assert!(log_entry("").unwrap().parsed.is_none());
    }

    #[test]
    fn logtail_window_and_handover() {
        let mut body = String::new();
        for i in 0..10 {
            body.push_str(&format!("11:57:0{}  INFO    req={:06x} key_idx=1 status=200\n", i, i));
        }
        body.push_str("11:57:09  INFO    partial-no-newline");
        let path = write_temp("logtail.log", &body);
        let out = logtail_collect(&path, 3, 16 * 1024 * 1024).unwrap();
        assert_eq!(out.entries.len(), 3);
        // Handover is just past the last complete line's newline.
        assert_eq!(out.handover as usize, body.rfind('\n').unwrap() + 1);
        assert_eq!(out.size as usize, body.len());
        let out = logtail_collect(&path, 4000, 16 * 1024 * 1024).unwrap();
        assert_eq!(out.entries.len(), 10);
    }

    #[test]
    fn vault_search_ranking_and_decline() {
        fn payload(query: &str, rows: &[(&str, &str, &str)], limit: usize) -> Vec<u8> {
            let mut out = format!(
                "vaultsearch {} {} {}\n",
                limit,
                query.len(),
                rows.len()
            )
            .into_bytes();
            out.extend(query.as_bytes());
            for (path, heading, chunk) in rows {
                out.extend(
                    format!("{} {} {}\n", path.len(), heading.len(), chunk.len()).as_bytes(),
                );
                out.extend(path.as_bytes());
                out.extend(heading.as_bytes());
                out.extend(chunk.as_bytes());
            }
            out
        }
        let rows = [
            ("notes/atlas.md", "Rust", "atlas rust proxy"),
            ("notes/other.md", "Other", "atlas only here"),
            ("notes/none.md", "None", "nothing relevant"),
            ("notes/rust.md", "Rust", "rust rust rust"),
        ];
        let hits = vault_search(&payload("atlas rust", &rows, 8))
            .unwrap()
            .unwrap();
        // Row0: overlap2+title3=5; row3: overlap1+title3=4; row1: 1.
        assert_eq!(hits, vec![(0, 5), (3, 4), (1, 1)]);
        // Empty query: every row scores 0, stable order, limit applied.
        let hits = vault_search(&payload("", &rows, 2)).unwrap().unwrap();
        assert_eq!(hits, vec![(0, 0), (1, 0)]);
        // Accented letters are separators in both; İ declines.
        let rows2 = [("n.md", "Café", "café atlas")];
        assert!(vault_search(&payload("atlas", &rows2, 8)).unwrap().is_some());
        let rows3 = [("n.md", "x", "İstanbul atlas")];
        assert!(vault_search(&payload("atlas", &rows3, 8)).is_err());
        // Malformed input is None (client falls back), never a guess.
        assert!(vault_search(b"garbage").unwrap().is_none());
    }

}
