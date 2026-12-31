//! Shadow-mode SSE analysis for the Atlas proxy.
//!
//! This crate deliberately does not serve traffic. It parses the same
//! byte chunks Python received, classifies/routes each SSE frame, and
//! counts estimated/reported tokens so the Python client can compare
//! the result byte-for-byte and field-for-field with the Python
//! reference before any future cutover is even considered.
//!
//! Stdlib only: the JSON parser below is intentionally small and
//! strict. Anything it cannot parse exactly is reported as malformed
//! (or makes the whole analysis fail at the protocol layer), and the
//! Python client falls back to serving the Python result.

#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Number(String),
    String(String),
    Array(Vec<Value>),
    Object(Vec<(String, Value)>),
}

impl Value {
    pub fn get<'a>(&'a self, key: &str) -> Option<&'a Value> {
        match self {
            Value::Object(items) => items.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Value::String(s) => Some(s),
            _ => None,
        }
    }
    pub fn truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(b) => *b,
            Value::Number(raw) => raw.parse::<f64>().map(|n| n != 0.0).unwrap_or(false),
            Value::String(s) => !s.is_empty(),
            Value::Array(items) => !items.is_empty(),
            Value::Object(items) => !items.is_empty(),
        }
    }
}

struct Parser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }
    fn bump(&mut self) -> Option<u8> {
        let b = self.peek()?;
        self.pos += 1;
        Some(b)
    }
    fn skip_ws(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.pos += 1;
        }
    }
    fn expect(&mut self, want: u8) -> Result<(), ()> {
        if self.bump() == Some(want) {
            Ok(())
        } else {
            Err(())
        }
    }
    fn literal(&mut self, word: &str, value: Value) -> Result<Value, ()> {
        if self.bytes[self.pos..].starts_with(word.as_bytes()) {
            self.pos += word.len();
            Ok(value)
        } else {
            Err(())
        }
    }
    fn hex4(&mut self) -> Result<u32, ()> {
        let mut value = 0u32;
        for _ in 0..4 {
            let b = self.bump().ok_or(())?;
            let digit = match b {
                b'0'..=b'9' => u32::from(b - b'0'),
                b'a'..=b'f' => u32::from(b - b'a' + 10),
                b'A'..=b'F' => u32::from(b - b'A' + 10),
                _ => return Err(()),
            };
            value = value * 16 + digit;
        }
        Ok(value)
    }
    fn string(&mut self) -> Result<String, ()> {
        self.expect(b'"')?;
        let mut out: Vec<u8> = Vec::new();
        loop {
            let b = self.bump().ok_or(())?;
            match b {
                b'"' => break,
                b'\\' => {
                    let esc = self.bump().ok_or(())?;
                    match esc {
                        b'"' => out.push(b'"'),
                        b'\\' => out.push(b'\\'),
                        b'/' => out.push(b'/'),
                        b'b' => out.push(0x08),
                        b'f' => out.push(0x0c),
                        b'n' => out.push(b'\n'),
                        b'r' => out.push(b'\r'),
                        b't' => out.push(b'\t'),
                        b'u' => {
                            let first = self.hex4()?;
                            let ch = if (0xd800..0xdc00).contains(&first) {
                                // High surrogate: require a low pair.
                                if self.bump() != Some(b'\\') || self.bump() != Some(b'u') {
                                    return Err(());
                                }
                                let second = self.hex4()?;
                                if !(0xdc00..0xe000).contains(&second) {
                                    return Err(());
                                }
                                let scalar = 0x10000 + ((first - 0xd800) << 10) + (second - 0xdc00);
                                char::from_u32(scalar).ok_or(())?
                            } else if (0xdc00..0xe000).contains(&first) {
                                return Err(());
                            } else {
                                char::from_u32(first).ok_or(())?
                            };
                            let mut buf = [0u8; 4];
                            out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                        }
                        _ => return Err(()),
                    }
                }
                0x00..=0x1f => return Err(()),
                _ => out.push(b),
            }
        }
        String::from_utf8(out).map_err(|_| ())
    }
    fn number(&mut self) -> Result<Value, ()> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        match self.peek() {
            Some(b'0') => self.pos += 1,
            Some(b'1'..=b'9') => {
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(()),
        }
        if self.peek() == Some(b'.') {
            self.pos += 1;
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(());
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.peek(), Some(b'0'..=b'9')) {
                return Err(());
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }
        Ok(Value::Number(
            String::from_utf8_lossy(&self.bytes[start..self.pos]).into_owned(),
        ))
    }
    fn value(&mut self, depth: usize) -> Result<Value, ()> {
        if depth > 128 {
            return Err(());
        }
        self.skip_ws();
        match self.peek().ok_or(())? {
            b'{' => {
                self.pos += 1;
                let mut items = Vec::new();
                self.skip_ws();
                if self.peek() == Some(b'}') {
                    self.pos += 1;
                    return Ok(Value::Object(items));
                }
                loop {
                    self.skip_ws();
                    let key = self.string()?;
                    self.skip_ws();
                    self.expect(b':')?;
                    let value = self.value(depth + 1)?;
                    items.push((key, value));
                    self.skip_ws();
                    match self.bump() {
                        Some(b',') => continue,
                        Some(b'}') => break,
                        _ => return Err(()),
                    }
                }
                Ok(Value::Object(items))
            }
            b'[' => {
                self.pos += 1;
                let mut items = Vec::new();
                self.skip_ws();
                if self.peek() == Some(b']') {
                    self.pos += 1;
                    return Ok(Value::Array(items));
                }
                loop {
                    items.push(self.value(depth + 1)?);
                    self.skip_ws();
                    match self.bump() {
                        Some(b',') => continue,
                        Some(b']') => break,
                        _ => return Err(()),
                    }
                }
                Ok(Value::Array(items))
            }
            b'"' => Ok(Value::String(self.string()?)),
            b't' => self.literal("true", Value::Bool(true)),
            b'f' => self.literal("false", Value::Bool(false)),
            b'n' => self.literal("null", Value::Null),
            b'-' | b'0'..=b'9' => self.number(),
            _ => Err(()),
        }
    }
}

pub fn parse_json(data: &[u8]) -> Result<Value, ()> {
    let mut parser = Parser {
        bytes: data,
        pos: 0,
    };
    let value = parser.value(0)?;
    parser.skip_ws();
    if parser.pos == data.len() {
        Ok(value)
    } else {
        Err(())
    }
}

/// Exact port of `split_sse_frames` in proxy/translation_pkg/responses.py,
/// including its quirk: `\n\n` is searched first across the whole buffer;
/// `\r\n\r\n` is only considered when no `\n\n` exists at all.
pub fn split_sse_frames(buffer: &[u8]) -> (Vec<Vec<u8>>, Vec<u8>) {
    let mut frames = Vec::new();
    let mut buf = buffer;
    loop {
        let (sep, width) = match find_subslice(buf, b"\n\n") {
            Some(pos) => (pos, 2),
            None => match find_subslice(buf, b"\r\n\r\n") {
                Some(pos) => (pos, 4),
                None => break,
            },
        };
        frames.push(buf[..sep].to_vec());
        buf = &buf[sep + width..];
    }
    (frames, buf.to_vec())
}

fn find_subslice(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || haystack.len() < needle.len() {
        return None;
    }
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn trim_ascii(mut bytes: &[u8]) -> &[u8] {
    while matches!(
        bytes.first(),
        Some(b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
    ) {
        bytes = &bytes[1..];
    }
    while matches!(
        bytes.last(),
        Some(b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c)
    ) {
        bytes = &bytes[..bytes.len() - 1];
    }
    bytes
}

/// Exact port of `is_openai_done_frame` in proxy/utils.py. Note the
/// existing Python behaviour that an empty frame counts as done.
pub fn is_openai_done_frame(frame: &[u8]) -> bool {
    let normalized: Vec<u8> = {
        let mut out = Vec::with_capacity(frame.len());
        let mut i = 0;
        while i < frame.len() {
            if frame[i..].starts_with(b"\r\n") {
                out.push(b'\n');
                i += 2;
            } else {
                out.push(frame[i]);
                i += 1;
            }
        }
        out
    };
    let text = trim_ascii(&normalized);
    if text.is_empty() {
        return true;
    }
    for line in text.split(|b| *b == b'\n') {
        let line = trim_ascii(line);
        if line.starts_with(b"data:") && trim_ascii(&line[5..]) == b"[DONE]" {
            return true;
        }
        if line == b"event: data" && find_subslice(text, b"[DONE]").is_some() {
            return true;
        }
    }
    false
}

fn event_and_data(frame: &[u8]) -> (Option<String>, Option<Vec<u8>>) {
    let mut event_name = None;
    let mut data_raw: Option<Vec<u8>> = None;
    for line in frame.split(|b| *b == b'\n') {
        let line = trim_cr(line);
        if line.starts_with(b"event:") {
            event_name = Some(String::from_utf8_lossy(trim_ascii(&line[6..])).into_owned());
        } else if line.starts_with(b"data:") {
            let piece = trim_ascii(&line[5..]);
            match &mut data_raw {
                None => data_raw = Some(piece.to_vec()),
                Some(existing) => existing.extend_from_slice(piece),
            }
        }
    }
    (event_name, data_raw)
}

fn trim_cr(mut line: &[u8]) -> &[u8] {
    while line.first() == Some(&b'\r') {
        line = &line[1..];
    }
    while line.last() == Some(&b'\r') {
        line = &line[..line.len() - 1];
    }
    line
}

fn python_str(value: &Value) -> String {
    match value {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(raw) => raw.clone(),
        Value::String(s) => s.clone(),
        Value::Array(items) => {
            let inner: Vec<String> = items.iter().map(python_repr).collect();
            format!("[{}]", inner.join(", "))
        }
        Value::Object(items) => {
            let inner: Vec<String> = items
                .iter()
                .map(|(k, v)| {
                    format!(
                        "{}: {}",
                        python_repr(&Value::String(k.clone())),
                        python_repr(v)
                    )
                })
                .collect();
            format!("{{{}}}", inner.join(", "))
        }
    }
}

fn python_repr(value: &Value) -> String {
    match value {
        Value::String(s) => {
            let escaped = s
                .replace('\\', "\\\\")
                .replace('\'', "\\'")
                .replace('\n', "\\n")
                .replace('\r', "\\r")
                .replace('\t', "\\t");
            format!("'{escaped}'")
        }
        _ => python_str(value),
    }
}

fn str_or_empty(value: Option<&Value>) -> String {
    match value {
        Some(v) if v.truthy() => python_str(v),
        _ => String::new(),
    }
}

/// Port of `_classify_sse_frame` in proxy/classify.py: returns
/// (kind, raw_type) for a structured provider error, else None.
/// Content text is never substring-matched.
pub fn classify_sse_frame(frame: &[u8]) -> Option<(String, String)> {
    let (event_name, data_raw) = event_and_data(frame);
    let is_named_error = event_name.as_deref() == Some("error");
    let obj = match &data_raw {
        Some(data) if !data.is_empty() && data.as_slice() != b"[DONE]" => parse_json(data).ok(),
        _ => None,
    };
    let obj = match obj {
        Some(value @ Value::Object(_)) => value,
        _ => {
            if is_named_error {
                return Some(("generic_error".to_string(), String::new()));
            }
            return None;
        }
    };
    let top_type = obj.get("type");
    let err_obj = match obj.get("error") {
        Some(value @ Value::Object(_)) => Some(value),
        _ => None,
    };
    if !is_named_error && top_type.and_then(Value::as_str) != Some("error") && err_obj.is_none() {
        return None;
    }
    let mut err_type = String::new();
    let mut err_message = String::new();
    if let Some(err) = err_obj.filter(|err| err.truthy()) {
        err_type = str_or_empty(err.get("type")).to_lowercase();
        err_message = str_or_empty(err.get("message"));
    } else if top_type.and_then(Value::as_str) == Some("error") {
        err_message = str_or_empty(obj.get("message"));
    }
    let hay = format!("{err_type} {err_message}").to_lowercase();
    let has = |words: &[&str]| words.iter().any(|w| hay.contains(w));
    let policy = has(&[
        "filtered due to the prompt",
        "content management policy",
        "content policy",
        "content filtered",
        "policy_violation",
        "policy violation",
    ]);
    let kind = if policy
        || err_type == "invalid_request_error"
        || err_type == "content_policy_violation"
    {
        // Mirrors the Python branch structure exactly; every path in
        // this arm currently lands on content_filtered.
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
    let raw_type = if !err_type.is_empty() {
        err_type
    } else {
        str_or_empty(top_type)
    };
    Some((kind.to_string(), raw_type))
}

pub fn kind_to_status(kind: &str) -> u16 {
    match kind {
        "rate_limit" | "concurrency" => 429,
        "idle_timeout" => 408,
        "overloaded" => 503,
        "context_length" | "content_filtered" => 400,
        "generic_error" => 502,
        _ => 0,
    }
}

/// Port of `_is_content_sse_frame` in proxy/classify.py, made total:
/// shapes that would raise AttributeError in Python (non-object
/// delta/content_block) count as non-content here, and the Python
/// shadow reference applies the same guard.
pub fn is_content_sse_frame(frame: &[u8]) -> bool {
    if find_subslice(frame, b"data:").is_none() {
        return false;
    }
    let mut data_raw: Option<Vec<u8>> = None;
    for line in frame.split(|b| *b == b'\n') {
        let line = trim_cr(line);
        if line.starts_with(b"data:") {
            data_raw = Some(trim_ascii(&line[5..]).to_vec());
            break;
        }
    }
    let data = match data_raw {
        Some(data) if !data.is_empty() && data.as_slice() != b"[DONE]" => data,
        _ => return false,
    };
    let obj = match parse_json(&data) {
        Ok(value @ Value::Object(_)) => value,
        _ => return false,
    };
    match obj.get("type").and_then(Value::as_str).unwrap_or("") {
        "content_block_delta" => {
            let delta_type = obj
                .get("delta")
                .and_then(|d| d.get("type"))
                .and_then(Value::as_str)
                .unwrap_or("");
            matches!(
                delta_type,
                "text_delta" | "input_json_delta" | "thinking_delta"
            )
        }
        "content_block_start" => {
            let block_type = obj
                .get("content_block")
                .and_then(|b| b.get("type"))
                .and_then(Value::as_str)
                .unwrap_or("");
            matches!(block_type, "text" | "tool_use" | "thinking")
        }
        "message_start" => true,
        _ => {
            if let Some(Value::Array(choices)) = obj.get("choices") {
                for choice in choices {
                    let delta = match choice.get("delta") {
                        Some(delta @ Value::Object(_)) => delta,
                        _ => continue,
                    };
                    for key in [
                        "content",
                        "tool_calls",
                        "reasoning_content",
                        "reasoning",
                        "reasoning_details",
                    ] {
                        if delta.get(key).map(Value::truthy).unwrap_or(false) {
                            return true;
                        }
                    }
                }
            }
            false
        }
    }
}

/// Port of `_estimate_tokens` (proxy/translation_pkg/trim.py):
/// max(1, int(chars / 3.6)) for non-empty text, else 0. Char count is
/// Unicode scalar values, matching Python len(str).
pub fn estimate_tokens(text: &str) -> usize {
    if text.is_empty() {
        0
    } else {
        ((text.chars().count() as f64) / 3.6) as usize
    }
    .max(if text.is_empty() { 0 } else { 1 })
}

fn add_estimate(total: &mut usize, value: Option<&Value>) {
    if let Some(text) = value.and_then(Value::as_str) {
        *total += estimate_tokens(text);
    }
}

fn estimated_frame_tokens(obj: &Value) -> usize {
    let mut total = 0usize;
    if let Some(delta) = obj.get("delta") {
        for key in ["text", "thinking", "partial_json"] {
            add_estimate(&mut total, delta.get(key));
        }
    }
    if let Some(block) = obj.get("content_block") {
        for key in ["text", "thinking", "name"] {
            add_estimate(&mut total, block.get(key));
        }
    }
    if let Some(Value::Array(choices)) = obj.get("choices") {
        for choice in choices {
            if let Some(delta) = choice.get("delta") {
                for key in ["content", "reasoning_content", "reasoning"] {
                    add_estimate(&mut total, delta.get(key));
                }
                if let Some(Value::Array(tool_calls)) = delta.get("tool_calls") {
                    for tool_call in tool_calls {
                        if let Some(function) = tool_call.get("function") {
                            add_estimate(&mut total, function.get("name"));
                            add_estimate(&mut total, function.get("arguments"));
                        }
                    }
                }
            }
        }
    }
    total
}

fn usage_int(usage: &Value, names: &[&str]) -> Option<i64> {
    for name in names {
        match usage.get(name) {
            Some(Value::Number(raw)) => {
                if let Ok(value) = raw.parse::<i64>() {
                    return Some(value);
                }
                if let Ok(value) = raw.parse::<f64>() {
                    if value.is_finite()
                        && value.fract() == 0.0
                        && value >= i64::MIN as f64
                        && value <= i64::MAX as f64
                    {
                        return Some(value as i64);
                    }
                }
            }
            _ => continue,
        }
    }
    None
}

/// Port of `extract_usage` in proxy/prettylog.py.
pub fn extract_usage(obj: &Value) -> (Option<i64>, Option<i64>, Option<i64>) {
    let usage = match obj.get("usage") {
        Some(value @ Value::Object(_)) => Some(value),
        _ => obj
            .get("message")
            .and_then(|m| m.get("usage"))
            .filter(|u| matches!(u, Value::Object(_))),
    };
    let usage = match usage {
        Some(usage) => usage,
        None => return (None, None, None),
    };
    let prompt = usage_int(usage, &["prompt_tokens", "input_tokens"]);
    let completion = usage_int(usage, &["completion_tokens", "output_tokens"]);
    let mut total = usage_int(usage, &["total_tokens"]);
    if total.is_none() {
        if let (Some(p), Some(c)) = (prompt, completion) {
            total = p.checked_add(c);
        }
    }
    (prompt, completion, total)
}

#[derive(Debug, Clone, PartialEq)]
pub struct FrameAnalysis {
    pub route: String,
    pub partial: bool,
    pub error_kind: String,
    pub error_status: u16,
    pub content: bool,
    pub done: bool,
    pub message_stop: bool,
    pub malformed: bool,
    pub estimated_tokens: usize,
    pub usage: (Option<i64>, Option<i64>, Option<i64>),
    pub provider: String,
    pub model: String,
    pub finish_reason: String,
    pub bytes: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Analysis {
    pub frames: Vec<FrameAnalysis>,
    pub input: Vec<u8>,
}

impl Analysis {
    pub fn content_frames(&self) -> usize {
        self.frames.iter().filter(|f| f.content).count()
    }
    pub fn error_frames(&self) -> usize {
        self.frames
            .iter()
            .filter(|f| !f.error_kind.is_empty())
            .count()
    }
    pub fn done_frames(&self) -> usize {
        self.frames
            .iter()
            .filter(|f| f.done && !f.bytes.iter().all(|b| b.is_ascii_whitespace()))
            .count()
    }
    pub fn estimated_tokens(&self) -> usize {
        self.frames.iter().map(|f| f.estimated_tokens).sum()
    }
    pub fn last_usage(&self) -> (Option<i64>, Option<i64>, Option<i64>) {
        let mut last = (None, None, None);
        for frame in &self.frames {
            if frame.usage != (None, None, None) {
                last = frame.usage;
            }
        }
        last
    }
}

pub fn analyze_frame(frame: &[u8], partial: bool) -> FrameAnalysis {
    let (_, data_raw) = event_and_data(frame);
    let parsed = match &data_raw {
        Some(data) if !data.is_empty() && data.as_slice() != b"[DONE]" => parse_json(data).ok(),
        _ => None,
    };
    let malformed = match &data_raw {
        Some(data) if !data.is_empty() && data.as_slice() != b"[DONE]" => {
            !matches!(parsed, Some(Value::Object(_)))
        }
        _ => false,
    };
    let (error_kind, _raw_type) =
        classify_sse_frame(frame).unwrap_or_else(|| (String::new(), String::new()));
    let content = is_content_sse_frame(frame);
    let done = is_openai_done_frame(frame);
    let route = if trim_ascii(frame).is_empty() {
        "empty"
    } else if !error_kind.is_empty() {
        "error"
    } else if done {
        "done"
    } else if content {
        "content"
    } else {
        "other"
    }
    .to_string();
    let (estimated_tokens, usage, provider, model, finish_reason) = match &parsed {
        Some(obj @ Value::Object(_)) => {
            let model = obj
                .get("model")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let provider = match obj.get("provider").and_then(Value::as_str) {
                Some(provider) if !provider.is_empty() => provider.to_string(),
                _ => model
                    .split_once('/')
                    .map(|(prefix, _)| prefix.to_string())
                    .unwrap_or_default(),
            };
            let finish_reason = obj
                .get("finish_reason")
                .and_then(Value::as_str)
                .map(str::to_string)
                .or_else(|| {
                    obj.get("delta")
                        .and_then(|d| d.get("stop_reason"))
                        .and_then(Value::as_str)
                        .map(str::to_string)
                })
                .or_else(|| match obj.get("choices") {
                    Some(Value::Array(choices)) => choices.iter().find_map(|choice| {
                        choice
                            .get("finish_reason")
                            .and_then(Value::as_str)
                            .map(str::to_string)
                    }),
                    _ => None,
                })
                .unwrap_or_default();
            (
                estimated_frame_tokens(obj),
                extract_usage(obj),
                provider,
                model,
                finish_reason,
            )
        }
        _ => (
            0,
            (None, None, None),
            String::new(),
            String::new(),
            String::new(),
        ),
    };
    FrameAnalysis {
        route,
        partial,
        error_status: kind_to_status(&error_kind),
        error_kind,
        content,
        done,
        message_stop: find_subslice(frame, b"message_stop").is_some(),
        malformed,
        estimated_tokens,
        usage,
        provider,
        model,
        finish_reason,
        bytes: frame.to_vec(),
    }
}

/// Analyze a stream exactly as chunked by the transport. Chunk
/// boundaries never change the result: bytes are buffered and split
/// with the same algorithm Python uses, and a non-empty unterminated
/// remainder is reported as one partial frame.
pub fn analyze_chunks(chunks: &[Vec<u8>]) -> Analysis {
    let mut input = Vec::new();
    for chunk in chunks {
        input.extend_from_slice(chunk);
    }
    let (frames, remainder) = split_sse_frames(&input);
    let mut analyzed: Vec<FrameAnalysis> = frames
        .iter()
        .map(|frame| analyze_frame(frame, false))
        .collect();
    if !remainder.is_empty() {
        analyzed.push(analyze_frame(&remainder, true));
    }
    Analysis {
        frames: analyzed,
        input,
    }
}

const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

pub fn base64_encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b0 = u32::from(chunk[0]);
        let b1 = u32::from(*chunk.get(1).unwrap_or(&0));
        let b2 = u32::from(*chunk.get(2).unwrap_or(&0));
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(B64[(n >> 18) as usize & 63] as char);
        out.push(B64[(n >> 12) as usize & 63] as char);
        out.push(if chunk.len() > 1 {
            B64[(n >> 6) as usize & 63] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            B64[n as usize & 63] as char
        } else {
            '='
        });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chunks(parts: &[&[u8]]) -> Vec<Vec<u8>> {
        parts.iter().map(|p| p.to_vec()).collect()
    }

    #[test]
    fn split_matches_python_quirks() {
        let (frames, rest) = split_sse_frames(b"a\r\n\r\nb\n\nc");
        assert_eq!(frames, vec![b"a\r\n\r\nb".to_vec()]);
        assert_eq!(rest, b"c");
        let (frames, rest) = split_sse_frames(b"a\r\n\r\nb\r\n\r\n");
        assert_eq!(frames, vec![b"a".to_vec(), b"b".to_vec()]);
        assert!(rest.is_empty());
    }

    #[test]
    fn content_tool_and_done_routes() {
        let analysis = analyze_chunks(&chunks(&[
            b"data: {\"model\":\"nvidia/x\",\"choices\":[{\"delta\":{\"tool_calls\":[{\"function\":{\"name\":\"f\",\"arguments\":\"{}\"}}]}}]}\n\n",
            b"data: [DONE]\n\n",
        ]));
        assert_eq!(analysis.frames[0].route, "content");
        assert_eq!(analysis.frames[0].provider, "nvidia");
        assert!(analysis.frames[0].estimated_tokens >= 2);
        assert_eq!(analysis.frames[1].route, "done");
    }

    #[test]
    fn malformed_partial_and_empty() {
        let analysis = analyze_chunks(&chunks(&[b"\n\ndata: {nope}\n\ndata: {\"choices\":"]));
        assert_eq!(analysis.frames[0].route, "empty");
        assert!(analysis.frames[1].malformed);
        assert!(analysis.frames[2].partial);
        assert!(analysis.frames[2].malformed);
    }

    #[test]
    fn error_classification_is_structural() {
        let content = analyze_frame(
            b"data: {\"choices\":[{\"delta\":{\"content\":\"rate limit capacity\"}}]}",
            false,
        );
        assert_eq!(content.route, "content");
        let error = analyze_frame(
            b"event: error\ndata: {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\",\"message\":\"slow down\"}}",
            false,
        );
        assert_eq!(error.route, "error");
        assert_eq!(error.error_kind, "rate_limit");
        assert_eq!(error.error_status, 429);
    }

    #[test]
    fn token_estimate_and_usage() {
        assert_eq!(estimate_tokens(""), 0);
        assert_eq!(estimate_tokens("x"), 1);
        assert_eq!(estimate_tokens(&"x".repeat(36)), 10);
        let frame = analyze_frame(
            b"data: {\"choices\":[{\"delta\":{\"content\":\"hello world\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":3,\"completion_tokens\":2}}",
            false,
        );
        assert_eq!(frame.usage, (Some(3), Some(2), Some(5)));
        assert_eq!(frame.finish_reason, "stop");
    }

    #[test]
    fn chunk_boundaries_do_not_change_frames() {
        let whole =
            b"data: {\"choices\":[{\"delta\":{\"content\":\"hi\"}}]}\r\n\r\ndata: [DONE]\n\n";
        let bytewise: Vec<Vec<u8>> = whole.iter().map(|b| vec![*b]).collect();
        assert_eq!(analyze_chunks(&[whole.to_vec()]), analyze_chunks(&bytewise));
    }
}
