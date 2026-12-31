//! OpenAI Responses API adapter: request conversion to chat
//! completions, custom/namespace tool adaptation, non-streaming
//! response translation and Responses SSE stream translation.
//!
//! Rust port of `proxy/responses_api.py`, `proxy/responses_tools.py`
//! and `proxy/responses_stream.py`. Pure state machines: the
//! coordinator owns HTTP, timers and the upstream stream, feeding
//! bytes into [`ResponsesStreamTranslator`] and writing frames out.
//! Keepalive/stall handling mirrors streaming.py via
//! `crate::streaming::timeout_decision` + `on_timeout`.
//!
//! Coordinator wiring: `pub mod responses;`. Requires `serde_json`,
//! `crate::translation`, `crate::streaming`.

use crate::streaming::{is_openai_done_frame, split_sse_frames, sse_event};
use crate::translation::{
    get, get_str, prepare_chat_body, py_str, truthy, truthy_opt, PrepareOptions,
};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashSet};

pub const CUSTOM_TOOL_TYPES: [&str; 2] = ["custom", "freeform"];
pub const DEFAULT_NAMESPACE: &str = "functions";

// ---------------------------------------------------------------------------
// Tool metadata (responses_tools.py). Vec-backed maps preserve
// Python dict insertion order for name-resolution parity.
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq)]
pub struct ToolMeta {
    pub name: String,
    pub namespace: Option<String>,
    pub tool_type: Option<String>,
}

pub type ToolMetaMap = Vec<(String, ToolMeta)>;
pub type CustomToolMap = Vec<(String, String)>; // name -> original type

pub fn tool_meta_get<'a>(meta: &'a ToolMetaMap, upstream_name: &str) -> Option<&'a ToolMeta> {
    meta.iter()
        .find(|(k, _)| k == upstream_name)
        .map(|(_, v)| v)
}

/// Request-local metadata for Codex custom/freeform tools.
pub fn custom_tool_map(tools: Option<&Value>) -> CustomToolMap {
    let mut result: CustomToolMap = Vec::new();
    let Some(arr) = tools.and_then(|t| t.as_array()) else {
        return result;
    };
    for tool in arr {
        if !tool.is_object() {
            continue;
        }
        let name = get_str(tool, "name").filter(|n| !n.is_empty());
        let tool_type = get_str(tool, "type").unwrap_or("");
        if let Some(name) = name {
            if CUSTOM_TOOL_TYPES.contains(&tool_type) {
                result.push((name.to_string(), tool_type.to_string()));
            }
        }
        if tool_type == "apply_patch" && name.is_none() {
            result.push(("apply_patch".to_string(), "custom".to_string()));
        }
    }
    result
}

pub fn custom_tool_kind(name: &str, custom_tools: &CustomToolMap) -> Option<String> {
    custom_tools
        .iter()
        .find(|(k, _)| k == name)
        .map(|(_, v)| v.clone())
}

/// Undo the internal JSON transport wrapper for custom/freeform tools.
pub fn unwrap_custom_tool_args(raw: &Value) -> String {
    let Some(raw_str) = raw.as_str() else {
        return if truthy(raw) {
            py_str(raw)
        } else {
            String::new()
        };
    };
    match serde_json::from_str::<Value>(raw_str) {
        Ok(parsed) => {
            if let Some(input) = get(&parsed, "input") {
                return match input {
                    Value::String(s) => s.clone(),
                    other => py_str(other),
                };
            }
            raw_str.to_string()
        }
        Err(_) => raw_str.to_string(),
    }
}

/// Flatten `additional_tools` namespace groups into plain tools.
/// Returns (tools, meta upstream_name -> {name, namespace, type}).
/// Same bare name in multiple namespaces qualifies non-default ones;
/// collisions with existing names get `__2`, `__3`, ... suffixes.
pub fn flatten_namespace_tools(
    items: &[Value],
    existing_names: &HashSet<String>,
) -> (Vec<Value>, ToolMetaMap) {
    fn collect(entries: &[Value], namespace: &str, groups: &mut Vec<(String, Value)>) {
        for entry in entries {
            if !entry.is_object() {
                continue;
            }
            if get_str(entry, "type") == Some("namespace") {
                let ns = get_str(entry, "name")
                    .filter(|n| !n.is_empty())
                    .unwrap_or(namespace);
                if let Some(children) = get(entry, "tools").and_then(|t| t.as_array()) {
                    collect(children, ns, groups);
                }
            } else if truthy_opt(get(entry, "name")) {
                groups.push((namespace.to_string(), entry.clone()));
            }
        }
    }

    let mut groups: Vec<(String, Value)> = Vec::new();
    for item in items {
        if get_str(item, "type") != Some("additional_tools") {
            continue;
        }
        if let Some(declared) = get(item, "tools").and_then(|t| t.as_array()) {
            collect(declared, DEFAULT_NAMESPACE, &mut groups);
        }
    }
    if groups.is_empty() {
        return (Vec::new(), Vec::new());
    }

    let mut name_namespaces: BTreeMap<String, HashSet<String>> = BTreeMap::new();
    for (namespace, child) in &groups {
        name_namespaces
            .entry(get_str(child, "name").unwrap_or("").to_string())
            .or_default()
            .insert(namespace.clone());
    }

    let mut taken: HashSet<String> = existing_names.clone();
    let mut tools: Vec<Value> = Vec::new();
    let mut meta: ToolMetaMap = Vec::new();
    for (namespace, child) in &groups {
        let name = get_str(child, "name").unwrap_or("").to_string();
        let mut upstream = name.clone();
        if name_namespaces
            .get(&name)
            .map(|s| s.len() > 1)
            .unwrap_or(false)
            && namespace != DEFAULT_NAMESPACE
        {
            upstream = format!("{}__{}", namespace, name);
        }
        let mut suffix = 2;
        while taken.contains(&upstream) {
            upstream = format!("{}__{}__{}", namespace, name, suffix);
            suffix += 1;
        }
        taken.insert(upstream.clone());
        let mut tool = child.clone();
        if let Some(o) = tool.as_object_mut() {
            o.insert("name".to_string(), json!(upstream));
        }
        tools.push(tool);
        meta.push((
            upstream,
            ToolMeta {
                name,
                namespace: Some(namespace.clone()),
                tool_type: get_str(child, "type").map(|s| s.to_string()),
            },
        ));
    }
    (tools, meta)
}

/// Metadata for every advertised tool; namespace meta wins.
pub fn tool_meta(tools: Option<&Value>, namespace_meta: &ToolMetaMap) -> ToolMetaMap {
    let mut meta: ToolMetaMap = Vec::new();
    if let Some(arr) = tools.and_then(|t| t.as_array()) {
        for tool in arr {
            if !tool.is_object() {
                continue;
            }
            let Some(name) = get_str(tool, "name").filter(|n| !n.is_empty()) else {
                continue;
            };
            meta.retain(|(k, _)| k != name);
            meta.push((
                name.to_string(),
                ToolMeta {
                    name: name.to_string(),
                    namespace: None,
                    tool_type: get_str(tool, "type").map(|s| s.to_string()),
                },
            ));
        }
    }
    for (upstream, info) in namespace_meta {
        meta.retain(|(k, _)| k != upstream);
        meta.push((upstream.clone(), info.clone()));
    }
    meta
}

/// Map a replayed tool name/namespace back to the upstream tool name.
pub fn upstream_tool_name(
    name: Option<&str>,
    namespace: Option<&str>,
    meta: &ToolMetaMap,
) -> Option<String> {
    let name = name?;
    if name.is_empty() {
        return Some(name.to_string());
    }
    if let Some(ns) = namespace.filter(|n| !n.is_empty()) {
        for (upstream, info) in meta {
            if info.namespace.as_deref() == Some(ns) && info.name == name {
                return Some(upstream.clone());
            }
        }
    }
    let matches: Vec<&String> = meta
        .iter()
        .filter(|(_, info)| info.name == name)
        .map(|(upstream, _)| upstream)
        .collect();
    if matches.len() == 1 {
        return Some(matches[0].clone());
    }
    Some(name.to_string())
}

/// Resolve an upstream tool call to (display name, namespace, kind).
pub fn tool_call_info(
    name: &str,
    meta: &ToolMetaMap,
    custom_tools: &CustomToolMap,
) -> (String, Option<String>, Option<String>) {
    if let Some(info) = tool_meta_get(meta, name) {
        let display = if info.name.is_empty() {
            name.to_string()
        } else {
            info.name.clone()
        };
        if let Some(kind) = &info.tool_type {
            if CUSTOM_TOOL_TYPES.contains(&kind.as_str()) {
                return (display, info.namespace.clone(), Some(kind.clone()));
            }
        }
        return (
            display,
            info.namespace.clone(),
            custom_tool_kind(name, custom_tools),
        );
    }
    (name.to_string(), None, custom_tool_kind(name, custom_tools))
}

const JS_MARKERS: [&str; 11] = [
    "tools.",
    "await ",
    "const ",
    "let ",
    "var ",
    "function",
    "=>",
    "text(",
    "exit(",
    "// @exec",
    "ALL_TOOLS",
];

/// Repair a plain-shell `exec` input into the JS Codex expects.
pub fn repair_exec_input(raw: &str) -> String {
    let text = raw.trim();
    if text.is_empty() || JS_MARKERS.iter().any(|m| text.contains(m)) {
        return raw.to_string();
    }
    format!(
        "const r = await tools.exec_command({{cmd: {}}}); text(r.output);",
        json!(text)
    )
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct ToolCallState {
    pub id: String,
    pub name: String,
    pub upstream_name: String,
    pub namespace: Option<String>,
    pub custom_kind: Option<String>,
    pub args: String,
}

/// Build a Responses output item for a tool call: custom/freeform as
/// `custom_tool_call` with raw `input`, else `function_call`.
pub fn tool_call_item(state: &ToolCallState, status: &str, include_args: bool) -> Value {
    let custom = state
        .custom_kind
        .as_deref()
        .map(|k| CUSTOM_TOOL_TYPES.contains(&k))
        .unwrap_or(false);
    let name = if !state.name.is_empty() {
        state.name.clone()
    } else {
        state.upstream_name.clone()
    };
    let mut item = Map::new();
    item.insert(
        "id".to_string(),
        json!(format!(
            "{}_{}",
            if custom { "ctc" } else { "fc" },
            state.id
        )),
    );
    item.insert("call_id".to_string(), json!(state.id));
    item.insert(
        "type".to_string(),
        json!(if custom {
            "custom_tool_call"
        } else {
            "function_call"
        }),
    );
    item.insert("status".to_string(), json!(status));
    item.insert("name".to_string(), json!(name));
    if let Some(ns) = &state.namespace {
        item.insert("namespace".to_string(), json!(ns));
    }
    if custom {
        let mut raw_input = if include_args {
            unwrap_custom_tool_args(&json!(state.args))
        } else {
            String::new()
        };
        if name == "exec"
            && include_args
            && matches!(state.namespace.as_deref(), None | Some(DEFAULT_NAMESPACE))
        {
            raw_input = repair_exec_input(&raw_input);
        }
        item.insert("input".to_string(), json!(raw_input));
    } else {
        item.insert(
            "arguments".to_string(),
            json!(if include_args {
                state.args.clone()
            } else {
                String::new()
            }),
        );
    }
    Value::Object(item)
}

// ---------------------------------------------------------------------------
// Request conversion (responses_api.py)
// ---------------------------------------------------------------------------

/// Responses tool output to chat tool-message content string.
pub fn flatten_tool_output(output: Option<&Value>) -> String {
    match output {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(blocks)) => blocks
            .iter()
            .filter_map(|block| {
                if block.is_object() {
                    if let Some(text) = get_str(block, "text") {
                        Some(text.to_string())
                    } else if matches!(
                        get_str(block, "type"),
                        Some("input_image") | Some("image_url")
                    ) {
                        Some("[image output omitted]".to_string())
                    } else {
                        Some(block.to_string())
                    }
                } else if block.is_null() {
                    None
                } else {
                    Some(py_str(block))
                }
            })
            .collect::<Vec<_>>()
            .join("\n"),
        Some(Value::Object(_)) => {
            let output = output.unwrap();
            if let Some(text) = get_str(output, "text") {
                text.to_string()
            } else {
                output.to_string()
            }
        }
        Some(other) => py_str(other),
    }
}

/// Responses message content parts to chat message content. Text-only
/// stays a plain string; images become image_url parts.
pub fn message_content(parts: Option<&Value>) -> Value {
    match parts {
        Some(Value::String(s)) => json!(s),
        Some(Value::Array(parts)) => {
            let mut texts: Vec<String> = Vec::new();
            let mut multimodal: Vec<Value> = Vec::new();
            let mut has_image = false;
            for part in parts {
                if !part.is_object() {
                    continue;
                }
                match get_str(part, "type") {
                    Some("input_text") | Some("output_text") | Some("text") => {
                        if let Some(text) = get_str(part, "text").filter(|t| !t.is_empty()) {
                            texts.push(text.to_string());
                            multimodal.push(json!({"type": "text", "text": text}));
                        }
                    }
                    Some("input_image") | Some("image_url") => {
                        let url = match get(part, "image_url") {
                            Some(Value::String(s)) => Some(s.clone()),
                            Some(v) if v.is_object() => get_str(v, "url").map(|s| s.to_string()),
                            _ => get_str(part, "url").map(|s| s.to_string()),
                        };
                        if let Some(url) = url.filter(|u| !u.is_empty()) {
                            has_image = true;
                            multimodal.push(json!({"type": "image_url",
                                                   "image_url": {"url": url}}));
                        }
                    }
                    Some("input_file") => {
                        let name = get_str(part, "filename").unwrap_or("file");
                        let label = format!("[attached file: {}]", name);
                        texts.push(label.clone());
                        multimodal.push(json!({"type": "text", "text": label}));
                    }
                    _ => {}
                }
            }
            if has_image {
                Value::Array(multimodal)
            } else {
                json!(texts.join("\n"))
            }
        }
        _ => json!(""),
    }
}

fn wrap_custom_args(raw: &Value) -> String {
    // Already a JSON object string: pass through. Else wrap {input}.
    if let Some(s) = raw.as_str() {
        if s.trim_start().starts_with('{') {
            if let Ok(parsed) = serde_json::from_str::<Value>(s) {
                if parsed.is_object() {
                    return s.to_string();
                }
            }
        }
    }
    json!({"input": raw}).to_string()
}

#[derive(Debug, Clone, PartialEq)]
pub struct ConvertedResponsesRequest {
    /// Chat-shaped body, NOT yet run through prepare_chat_body.
    pub body: Value,
    pub tool_meta: ToolMetaMap,
    pub original_custom_tools: CustomToolMap,
}

/// Convert a Responses request body to chat shape (input/instructions
/// to messages, namespace tools flattened, Responses-only keys
/// dropped). Tool metadata is captured before prepare_chat_body
/// rewrites custom tools, exactly as in Python.
pub fn convert_responses_request(body: &Value) -> ConvertedResponsesRequest {
    let mut body: Map<String, Value> = body.as_object().cloned().unwrap_or_default();
    let mut meta: ToolMetaMap = Vec::new();

    if body.contains_key("input") || body.contains_key("instructions") {
        let mut msgs: Vec<Value> = Vec::new();
        if let Some(instructions) = body.remove("instructions").filter(|v| truthy(v)) {
            msgs.push(json!({"role": "system", "content": instructions}));
        }
        let raw_input = body.remove("input").unwrap_or_else(|| json!([]));
        let raw_input: Vec<Value> = match &raw_input {
            Value::Array(items) => items.clone(),
            Value::String(s) => vec![json!({"type": "message",
                                            "role": "user", "content": s})],
            Value::Null => Vec::new(),
            other => vec![json!({"type": "message", "role": "user",
                                 "content": py_str(other)})],
        };

        let existing_tools: Vec<Value> = body
            .get("tools")
            .and_then(|t| t.as_array())
            .cloned()
            .unwrap_or_default();
        let existing_names: HashSet<String> = existing_tools
            .iter()
            .filter_map(|t| get_str(t, "name").map(|n| n.to_string()))
            .collect();
        let (namespace_tools, namespace_meta) =
            flatten_namespace_tools(&raw_input, &existing_names);
        if !namespace_tools.is_empty() {
            let mut all = existing_tools.clone();
            all.extend(namespace_tools);
            body.insert("tools".to_string(), Value::Array(all));
        }
        meta = tool_meta(body.get("tools"), &namespace_meta);

        for item in &raw_input {
            if !item.is_object() {
                continue;
            }
            match get_str(item, "type").unwrap_or("") {
                "additional_tools" => continue,
                "function_call" => {
                    msgs.push(json!({
                        "role": "assistant", "content": Value::Null,
                        "tool_calls": [{
                            "id": get(item, "call_id").cloned().unwrap_or(Value::Null),
                            "type": "function",
                            "function": {
                                "name": upstream_tool_name(
                                    get_str(item, "name"),
                                    get_str(item, "namespace"),
                                    &meta),
                                "arguments": get(item, "arguments")
                                    .cloned().unwrap_or_else(|| json!("")),
                            }}]
                    }));
                }
                "function_call_output" | "custom_tool_call_output" | "apply_patch_call_output" => {
                    msgs.push(json!({
                        "role": "tool",
                        "tool_call_id": get(item, "call_id")
                            .cloned().unwrap_or(Value::Null),
                        "content": flatten_tool_output(get(item, "output")),
                    }));
                }
                "custom_tool_call" => {
                    let raw = get(item, "input").cloned().unwrap_or_else(|| json!(""));
                    msgs.push(json!({
                        "role": "assistant", "content": Value::Null,
                        "tool_calls": [{
                            "id": get(item, "call_id").cloned().unwrap_or(Value::Null),
                            "type": "function",
                            "function": {
                                "name": upstream_tool_name(
                                    get_str(item, "name"),
                                    get_str(item, "namespace"),
                                    &meta),
                                "arguments": wrap_custom_args(&raw),
                            }}]
                    }));
                }
                "apply_patch_call" => {
                    let raw = get(item, "input").cloned().unwrap_or_else(|| {
                        get(item, "operation")
                            .and_then(|op| get(op, "diff"))
                            .cloned()
                            .unwrap_or_else(|| json!(""))
                    });
                    let args = match raw.as_str() {
                        Some(s) if s.trim_start().starts_with('{') => s.to_string(),
                        _ => json!({"input": raw}).to_string(),
                    };
                    msgs.push(json!({
                        "role": "assistant", "content": Value::Null,
                        "tool_calls": [{
                            "id": get(item, "call_id").cloned().unwrap_or(Value::Null),
                            "type": "function",
                            "function": {"name": "apply_patch",
                                         "arguments": args}}]
                    }));
                }
                _ => {
                    let role = get_str(item, "role").unwrap_or("user");
                    let role = if role == "developer" { "system" } else { role };
                    if !matches!(role, "system" | "user" | "assistant") {
                        continue;
                    }
                    let content = message_content(get(item, "content"));
                    if truthy(&content) {
                        msgs.push(json!({"role": role, "content": content}));
                    }
                }
            }
        }
        if !msgs.is_empty() {
            body.insert("messages".to_string(), Value::Array(msgs));
        }
    }

    body.remove("text");
    body.remove("store");
    body.remove("include");

    let original_custom_tools = custom_tool_map(body.get("tools"));
    ConvertedResponsesRequest {
        body: Value::Object(body),
        tool_meta: meta,
        original_custom_tools,
    }
}

/// Convert + prepare_chat_body in one step (the route's order).
pub fn prepare_responses_body(body: &Value, opts: &PrepareOptions) -> ConvertedResponsesRequest {
    let mut converted = convert_responses_request(body);
    converted.body = prepare_chat_body(&converted.body, opts);
    converted
}

// ---------------------------------------------------------------------------
// Non-streaming chat response -> Responses object
// ---------------------------------------------------------------------------

/// Translate a chat/completions response into a Responses object.
/// Returns None when Python passes the upstream response through
/// untouched (error / no choices); caller checks status itself.
pub fn chat_response_to_responses(
    payload: &Value,
    rid: &str,
    model: Option<&Value>,
    meta: &ToolMetaMap,
    custom_tools: &CustomToolMap,
) -> Option<Value> {
    if !payload.is_object()
        || truthy_opt(get(payload, "error"))
        || !truthy_opt(get(payload, "choices"))
    {
        return None;
    }
    let choice = get(payload, "choices")
        .and_then(|c| c.as_array())
        .and_then(|a| a.first())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let message = get(&choice, "message")
        .cloned()
        .unwrap_or_else(|| json!({}));
    let mut output: Vec<Value> = Vec::new();
    let content = match get(&message, "content") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(parts)) => parts
            .iter()
            .filter(|p| p.is_object())
            .map(|p| get_str(p, "text").unwrap_or(""))
            .collect::<Vec<_>>()
            .join(""),
        _ => String::new(),
    };
    if !content.is_empty() {
        output.push(json!({
            "id": format!("msg_{}", rid),
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": content}],
        }));
    }
    if let Some(tcs) = get(&message, "tool_calls").and_then(|v| v.as_array()) {
        for (i, tc) in tcs.iter().enumerate() {
            let fnv = get(tc, "function").cloned().unwrap_or_else(|| json!({}));
            let name = get_str(&fnv, "name").unwrap_or("");
            let (display, namespace, kind) = tool_call_info(name, meta, custom_tools);
            let args = match get(&fnv, "arguments") {
                Some(Value::String(s)) => s.clone(),
                Some(v) if v.is_object() || v.is_array() => v.to_string(),
                _ => String::new(),
            };
            let id = get_str(tc, "id")
                .filter(|s| !s.is_empty())
                .map(|s| s.to_string())
                .unwrap_or_else(|| format!("call_{}_{}", rid, i));
            output.push(tool_call_item(
                &ToolCallState {
                    id,
                    name: display,
                    upstream_name: name.to_string(),
                    namespace,
                    custom_kind: kind,
                    args,
                },
                "completed",
                true,
            ));
        }
    }
    let usage = get(payload, "usage").cloned().unwrap_or_else(|| json!({}));
    let usage_int = |key: &str| {
        get(&usage, key)
            .and_then(|v| v.as_f64())
            .map(|n| n as i64)
            .unwrap_or(0)
    };
    Some(json!({
        "id": format!("resp_{}", rid),
        "object": "response",
        "status": "completed",
        "model": model.cloned().unwrap_or(Value::Null),
        "output": output,
        "usage": {
            "input_tokens": usage_int("prompt_tokens"),
            "output_tokens": usage_int("completion_tokens"),
            "total_tokens": usage_int("total_tokens"),
        },
    }))
}

// ---------------------------------------------------------------------------
// Responses SSE stream translation (responses_stream.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Default)]
struct StreamToolState {
    id: String,
    synthetic_id: bool,
    name: String,
    upstream_name: String,
    namespace: Option<String>,
    args: String,
    custom_kind: Option<String>,
    output_index: Option<usize>,
    added: bool,
}

impl StreamToolState {
    fn to_call_state(&self) -> ToolCallState {
        ToolCallState {
            id: self.id.clone(),
            name: self.name.clone(),
            upstream_name: self.upstream_name.clone(),
            namespace: self.namespace.clone(),
            custom_kind: self.custom_kind.clone(),
            args: self.args.clone(),
        }
    }
}

/// Stateful chat-SSE to Responses-SSE translator. Feed upstream bytes,
/// write returned frames. `finish` flushes the trailing frame and
/// emits done/completed or an explicit response.failed (empty,
/// truncated/filtered, nameless or malformed tool calls never become
/// a clean completion).
#[derive(Debug)]
pub struct ResponsesStreamTranslator {
    response_id: String,
    item_id: String,
    model_name: Value,
    rid: String,
    tool_meta: ToolMetaMap,
    original_custom_tools: CustomToolMap,
    buf: Vec<u8>,
    text_so_far: Vec<String>,
    started_item: bool,
    tool_call_state: BTreeMap<i64, StreamToolState>,
    emitted_any: bool,
    next_output_index: usize,
    message_output_index: Option<usize>,
    finish_reason: Option<String>,
    usage: Option<Value>,
    pub finished: bool,
    /// Content events seen; the coordinator watches this counter to
    /// run Python's first-content/idle stall guards.
    pub content_events: u64,
}

impl ResponsesStreamTranslator {
    pub fn new(
        response_id: &str,
        item_id: &str,
        model_name: Value,
        rid: &str,
        tool_meta: ToolMetaMap,
        original_custom_tools: CustomToolMap,
    ) -> Self {
        ResponsesStreamTranslator {
            response_id: response_id.to_string(),
            item_id: item_id.to_string(),
            model_name,
            rid: rid.to_string(),
            tool_meta,
            original_custom_tools,
            buf: Vec::new(),
            text_so_far: Vec::new(),
            started_item: false,
            tool_call_state: BTreeMap::new(),
            emitted_any: false,
            next_output_index: 0,
            message_output_index: None,
            finish_reason: None,
            usage: None,
            finished: false,
            content_events: 0,
        }
    }

    pub fn start_frames(&self) -> Vec<Vec<u8>> {
        vec![sse_event(
            "response.created",
            &json!({"type": "response.created", "response": {
                "id": self.response_id, "object": "response",
                "status": "in_progress", "model": self.model_name}}),
        )]
    }

    fn failed_event(&self, message: &str) -> Vec<u8> {
        sse_event(
            "response.failed",
            &json!({"type": "response.failed", "response": {
                "id": self.response_id, "object": "response",
                "status": "failed", "model": self.model_name,
                "error": {"type": "server_error", "message": message}}}),
        )
    }

    /// Stall-guard expiry (first-content vs idle), then stop.
    pub fn on_timeout(&mut self, first_content_seen: bool) -> Vec<Vec<u8>> {
        self.finished = true;
        vec![self.failed_event(if first_content_seen {
            "Upstream stream stalled; retry the turn"
        } else {
            "Upstream produced no output; retry the turn"
        })]
    }

    pub fn saw_content(&self) -> bool {
        self.emitted_any
    }

    fn ensure_message_item(&mut self, out: &mut Vec<Vec<u8>>) {
        if self.started_item {
            return;
        }
        self.message_output_index = Some(self.next_output_index);
        self.next_output_index += 1;
        out.push(sse_event(
            "response.output_item.added",
            &json!({"type": "response.output_item.added",
                    "output_index": self.message_output_index,
                    "item": {"id": self.item_id, "type": "message",
                             "role": "assistant", "status": "in_progress",
                             "content": []}}),
        ));
        out.push(sse_event(
            "response.content_part.added",
            &json!({"type": "response.content_part.added",
                    "item_id": self.item_id,
                    "output_index": self.message_output_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""}}),
        ));
        self.started_item = true;
    }

    fn emit_content(&mut self, out: &mut Vec<Vec<u8>>, content: &str) {
        self.ensure_message_item(out);
        self.emitted_any = true;
        self.content_events += 1;
        self.text_so_far.push(content.to_string());
        out.push(sse_event(
            "response.output_text.delta",
            &json!({"type": "response.output_text.delta",
                    "item_id": self.item_id,
                    "output_index": self.message_output_index,
                    "content_index": 0,
                    "delta": content}),
        ));
    }

    /// Process one parsed chat chunk. Returns false when a failed
    /// event was emitted and the stream must stop.
    fn feed_chunk(&mut self, data: &Value, out: &mut Vec<Vec<u8>>) -> bool {
        if let Some(err) = get(data, "error").filter(|e| e.is_object()) {
            let message = get_str(err, "message")
                .filter(|s| !s.is_empty())
                .unwrap_or("Upstream stream failed; retry the turn")
                .to_string();
            out.push(self.failed_event(&message));
            self.finished = true;
            return false;
        }
        if get(data, "usage").map(|u| u.is_object()).unwrap_or(false) {
            self.usage = get(data, "usage").cloned();
        }
        let choices = get(data, "choices")
            .and_then(|c| c.as_array())
            .cloned()
            .unwrap_or_default();
        if choices.is_empty() {
            return true;
        }
        let choice = &choices[0];
        if let Some(fr) = get_str(choice, "finish_reason").filter(|s| !s.is_empty()) {
            self.finish_reason = Some(fr.to_string());
        }
        let delta = get(choice, "delta")
            .filter(|d| d.is_object())
            .cloned()
            .unwrap_or_else(|| json!({}));

        let reasoning = get_str(&delta, "reasoning_content")
            .filter(|s| !s.is_empty())
            .or_else(|| get_str(&delta, "reasoning").filter(|s| !s.is_empty()));
        if reasoning.is_some() {
            self.emitted_any = true;
            self.content_events += 1;
        }

        if let Some(tcs) = get(&delta, "tool_calls")
            .and_then(|v| v.as_array())
            .cloned()
        {
            for tc in &tcs {
                self.feed_tool_call(tc, out);
            }
        }

        let content = match get(&delta, "content") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Array(parts)) => parts
                .iter()
                .filter(|p| p.is_object())
                .map(|p| get_str(p, "text").unwrap_or(""))
                .collect::<Vec<_>>()
                .join(""),
            Some(v) if !v.is_null() => py_str(v),
            _ => String::new(),
        };
        if !content.is_empty() {
            self.emit_content(out, &content);
        }
        true
    }

    fn feed_tool_call(&mut self, tc: &Value, out: &mut Vec<Vec<u8>>) {
        let idx = get(tc, "index")
            .and_then(|v| v.as_f64())
            .map(|n| n as i64)
            .unwrap_or(0);
        let call_id = get_str(tc, "id").filter(|s| !s.is_empty());
        let fnv = get(tc, "function").cloned().unwrap_or_else(|| json!({}));
        let name = get_str(&fnv, "name").filter(|s| !s.is_empty());
        let args_piece = match get(&fnv, "arguments") {
            Some(Value::String(s)) => s.clone(),
            Some(v) if v.is_object() || v.is_array() => v.to_string(),
            Some(v) if !v.is_null() => py_str(v),
            _ => String::new(),
        };

        let rid = self.rid.clone();
        let state = self
            .tool_call_state
            .entry(idx)
            .or_insert_with(|| StreamToolState {
                id: call_id
                    .map(|s| s.to_string())
                    .unwrap_or_else(|| format!("call_{}_{}", rid, idx)),
                synthetic_id: call_id.is_none(),
                ..Default::default()
            });
        if let Some(call_id) = call_id {
            if state.synthetic_id {
                state.id = call_id.to_string();
                state.synthetic_id = false;
            }
        }
        // Tool names may stream in fragments: accumulate.
        if let Some(name) = name {
            let prev = state.upstream_name.clone();
            if prev.is_empty() || name.starts_with(&prev) {
                state.upstream_name = name.to_string();
            } else if !prev.starts_with(name) {
                state.upstream_name = format!("{}{}", prev, name);
            }
            let (display, namespace, kind) = tool_call_info(
                &state.upstream_name.clone(),
                &self.tool_meta,
                &self.original_custom_tools,
            );
            state.name = display;
            state.namespace = namespace;
            state.custom_kind = kind;
        }

        let state = self.tool_call_state.get_mut(&idx).unwrap();
        if !state.upstream_name.is_empty() && !state.added {
            state.added = true;
            state.output_index = Some(self.next_output_index);
            self.next_output_index += 1;
            self.emitted_any = true;
            self.content_events += 1;
            let item = tool_call_item(&state.to_call_state(), "in_progress", false);
            out.push(sse_event(
                "response.output_item.added",
                &json!({"type": "response.output_item.added",
                        "output_index": state.output_index,
                        "item": item}),
            ));
        }
        if !args_piece.is_empty() {
            let state = self.tool_call_state.get_mut(&idx).unwrap();
            state.args.push_str(&args_piece);
            let is_custom = state
                .custom_kind
                .as_deref()
                .map(|k| CUSTOM_TOOL_TYPES.contains(&k))
                .unwrap_or(false);
            if state.added && !is_custom {
                out.push(sse_event(
                    "response.function_call_arguments.delta",
                    &json!({"type": "response.function_call_arguments.delta",
                            "item_id": state.id,
                            "output_index": state.output_index,
                            "delta": args_piece}),
                ));
            }
        }
    }

    fn feed_frame(&mut self, frame: &[u8], out: &mut Vec<Vec<u8>>) -> bool {
        let mut data_line: Option<Vec<u8>> = None;
        for raw_line in frame.split(|b| *b == b'\n') {
            let line = raw_line.trim_ascii();
            if let Some(rest) = line.strip_prefix(b"data:") {
                data_line = Some(rest.trim_ascii().to_vec());
                break;
            }
        }
        let Some(data_line) = data_line else {
            return true;
        };
        if data_line == b"[DONE]" {
            return true;
        }
        let data: Value = match serde_json::from_slice::<Value>(&data_line) {
            Ok(v) if v.is_object() => v,
            _ => {
                out.push(self.failed_event("Upstream stream failed; retry the turn"));
                self.finished = true;
                return false;
            }
        };
        self.feed_chunk(&data, out)
    }

    pub fn feed_bytes(&mut self, chunk: &[u8]) -> Vec<Vec<u8>> {
        let mut out = Vec::new();
        if self.finished || chunk.is_empty() {
            return out;
        }
        self.buf.extend_from_slice(chunk);
        let (frames, rest) = split_sse_frames(&self.buf);
        self.buf = rest;
        for frame in &frames {
            if !self.feed_frame(frame, &mut out) {
                break;
            }
        }
        out
    }

    /// EOF: flush trailing frame, validate, emit done/completed or
    /// response.failed. Idempotent.
    pub fn finish(&mut self) -> Vec<Vec<u8>> {
        let mut out: Vec<Vec<u8>> = Vec::new();
        if self.finished {
            return out;
        }
        self.finished = true;

        let tail = std::mem::take(&mut self.buf);
        if !tail.trim_ascii().is_empty() && !is_openai_done_frame(&tail) {
            let tail_trimmed = tail.trim_ascii().to_vec();
            // Python's trailing-frame path is a reduced copy (content,
            // error, tool calls); feed_frame covers all of it plus
            // usage/finish_reason, a strict superset.
            if !self.feed_frame(&tail_trimmed, &mut out) {
                return out;
            }
        }

        if !self.emitted_any {
            out.push(self.failed_event("Upstream produced no output; retry the turn"));
            return out;
        }
        if matches!(
            self.finish_reason.as_deref(),
            Some("length") | Some("content_filter")
        ) {
            let reason = self.finish_reason.clone().unwrap();
            out.push(self.failed_event(&format!(
                "Upstream stopped early ({}); retry the turn",
                reason
            )));
            return out;
        }

        // Validate tool calls before emitting any done events.
        let indices: Vec<i64> = self.tool_call_state.keys().cloned().collect();
        for idx in &indices {
            let state = self.tool_call_state.get(idx).unwrap();
            if state.upstream_name.is_empty() {
                out.push(
                    self.failed_event("Upstream sent a tool call with no name; retry the turn"),
                );
                return out;
            }
            let is_custom = state
                .custom_kind
                .as_deref()
                .map(|k| CUSTOM_TOOL_TYPES.contains(&k))
                .unwrap_or(false);
            if !is_custom && !state.args.is_empty() {
                if serde_json::from_str::<Value>(&state.args).is_err() {
                    out.push(
                        self.failed_event("Upstream sent malformed tool arguments; retry the turn"),
                    );
                    return out;
                }
            }
        }
        for idx in &indices {
            let state = self.tool_call_state.get_mut(idx).unwrap();
            if state.output_index.is_none() {
                state.output_index = Some(self.next_output_index);
                self.next_output_index += 1;
                state.added = true;
                let item = tool_call_item(&state.to_call_state(), "in_progress", false);
                out.push(sse_event(
                    "response.output_item.added",
                    &json!({"type": "response.output_item.added",
                            "output_index": state.output_index,
                            "item": item}),
                ));
            }
        }

        let mut ordered: Vec<&StreamToolState> = self.tool_call_state.values().collect();
        ordered.sort_by_key(|s| s.output_index.unwrap_or(usize::MAX));
        for state in &ordered {
            let is_custom = state
                .custom_kind
                .as_deref()
                .map(|k| CUSTOM_TOOL_TYPES.contains(&k))
                .unwrap_or(false);
            if is_custom {
                let item = tool_call_item(&state.to_call_state(), "completed", true);
                out.push(sse_event(
                    "response.custom_tool_call_arguments.done",
                    &json!({"type": "response.custom_tool_call_arguments.done",
                            "item_id": state.id,
                            "output_index": state.output_index,
                            "input": item["input"]}),
                ));
                out.push(sse_event(
                    "response.output_item.done",
                    &json!({"type": "response.output_item.done",
                            "output_index": state.output_index,
                            "item": item}),
                ));
            } else {
                out.push(sse_event(
                    "response.function_call_arguments.done",
                    &json!({"type": "response.function_call_arguments.done",
                            "item_id": state.id,
                            "output_index": state.output_index,
                            "arguments": state.args}),
                ));
                out.push(sse_event(
                    "response.output_item.done",
                    &json!({"type": "response.output_item.done",
                            "output_index": state.output_index,
                            "item": tool_call_item(
                                &state.to_call_state(), "completed", true)}),
                ));
            }
        }

        let full_text = self.text_so_far.join("");
        if self.started_item {
            out.push(sse_event(
                "response.output_text.done",
                &json!({"type": "response.output_text.done",
                        "item_id": self.item_id,
                        "output_index": self.message_output_index,
                        "content_index": 0,
                        "text": full_text}),
            ));
            out.push(sse_event(
                "response.content_part.done",
                &json!({"type": "response.content_part.done",
                        "item_id": self.item_id,
                        "output_index": self.message_output_index,
                        "content_index": 0,
                        "part": {"type": "output_text", "text": full_text}}),
            ));
            out.push(sse_event(
                "response.output_item.done",
                &json!({"type": "response.output_item.done",
                        "output_index": self.message_output_index,
                        "item": {"id": self.item_id, "type": "message",
                                 "role": "assistant", "status": "completed",
                                 "content": [{"type": "output_text",
                                              "text": full_text}]}}),
            ));
        }

        let mut final_items: Vec<(usize, Value)> = self
            .tool_call_state
            .values()
            .map(|s| {
                (
                    s.output_index.unwrap_or(usize::MAX),
                    tool_call_item(&s.to_call_state(), "completed", true),
                )
            })
            .collect();
        if self.started_item {
            final_items.push((
                self.message_output_index.unwrap_or(usize::MAX),
                json!({"id": self.item_id, "type": "message",
                       "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text",
                                    "text": full_text}]}),
            ));
        }
        final_items.sort_by_key(|(i, _)| *i);
        let final_output: Vec<Value> = final_items.into_iter().map(|(_, item)| item).collect();

        let mut response = Map::new();
        response.insert("id".to_string(), json!(self.response_id));
        response.insert("object".to_string(), json!("response"));
        response.insert("status".to_string(), json!("completed"));
        response.insert("model".to_string(), self.model_name.clone());
        response.insert("output".to_string(), Value::Array(final_output));
        if let Some(usage) = &self.usage {
            let usage_int = |key: &str| {
                get(usage, key)
                    .and_then(|v| v.as_f64())
                    .map(|n| n as i64)
                    .unwrap_or(0)
            };
            response.insert(
                "usage".to_string(),
                json!({"input_tokens": usage_int("prompt_tokens"),
                       "output_tokens": usage_int("completion_tokens"),
                       "total_tokens": usage_int("total_tokens")}),
            );
        }
        out.push(sse_event(
            "response.completed",
            &json!({"type": "response.completed",
                    "response": Value::Object(response)}),
        ));
        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn opts() -> PrepareOptions {
        PrepareOptions {
            default_model: "default-model".to_string(),
            ..Default::default()
        }
    }

    fn frames_text(frames: &[Vec<u8>]) -> String {
        frames
            .iter()
            .map(|f| String::from_utf8_lossy(f).into_owned())
            .collect()
    }

    #[test]
    fn convert_basic_input_and_instructions() {
        let converted = convert_responses_request(&json!({
            "model": "gpt-x",
            "instructions": "be terse",
            "input": [
                {"type": "message", "role": "developer",
                 "content": [{"type": "input_text", "text": "dev note"}]},
                {"type": "message", "role": "user", "content": "hello"},
                {"type": "function_call", "call_id": "call_1",
                 "name": "read", "arguments": "{\"path\":\"/x\"}"},
                {"type": "function_call_output", "call_id": "call_1",
                 "output": [{"type": "input_text", "text": "body"}]}
            ],
            "text": {"format": {"type": "json_schema"}},
            "store": false
        }));
        let msgs = converted.body["messages"].as_array().unwrap();
        assert_eq!(msgs[0], json!({"role": "system", "content": "be terse"}));
        assert_eq!(msgs[1], json!({"role": "system", "content": "dev note"}));
        assert_eq!(msgs[2], json!({"role": "user", "content": "hello"}));
        assert_eq!(msgs[3]["tool_calls"][0]["id"], "call_1");
        assert_eq!(msgs[4]["role"], "tool");
        assert_eq!(msgs[4]["content"], "body");
        assert!(converted.body.get("text").is_none());
        assert!(converted.body.get("store").is_none());
        assert!(converted.body.get("input").is_none());
    }

    #[test]
    fn convert_string_and_scalar_input() {
        let converted = convert_responses_request(&json!({"input": "hello"}));
        assert_eq!(converted.body["messages"][0]["content"], "hello");
        let converted = convert_responses_request(&json!({"input": 42}));
        assert_eq!(converted.body["messages"][0]["content"], "42");
    }

    #[test]
    fn convert_custom_and_apply_patch_history() {
        let converted = convert_responses_request(&json!({
            "input": [
                {"type": "custom_tool_call", "call_id": "c1",
                 "name": "exec", "input": "cat file"},
                {"type": "custom_tool_call_output", "call_id": "c1",
                 "output": "contents"},
                {"type": "apply_patch_call", "call_id": "c2",
                 "operation": {"diff": "*** Begin Patch"}},
                {"type": "apply_patch_call_output", "call_id": "c2",
                 "output": "done"}
            ],
            "tools": [{"type": "custom", "name": "exec"}]
        }));
        let msgs = converted.body["messages"].as_array().unwrap();
        assert_eq!(
            msgs[0]["tool_calls"][0]["function"]["arguments"],
            "{\"input\":\"cat file\"}"
        );
        assert_eq!(msgs[1]["content"], "contents");
        assert_eq!(msgs[2]["tool_calls"][0]["function"]["name"], "apply_patch");
        assert_eq!(
            msgs[2]["tool_calls"][0]["function"]["arguments"],
            "{\"input\":\"*** Begin Patch\"}"
        );
        assert_eq!(
            custom_tool_kind("exec", &converted.original_custom_tools).as_deref(),
            Some("custom")
        );
    }

    #[test]
    fn namespace_flattening_and_collision() {
        let items = vec![json!({
            "type": "additional_tools", "role": "developer",
            "tools": [
                {"type": "namespace", "name": "functions", "tools": [
                    {"type": "custom", "name": "exec"}]},
                {"type": "namespace", "name": "browser", "tools": [
                    {"type": "function", "name": "exec",
                     "parameters": {"type": "object"}},
                    {"type": "function", "name": "open",
                     "parameters": {"type": "object"}}]}
            ]
        })];
        let (tools, meta) = flatten_namespace_tools(&items, &HashSet::new());
        let names: Vec<&str> = tools.iter().map(|t| t["name"].as_str().unwrap()).collect();
        assert_eq!(names, vec!["exec", "browser__exec", "open"]);
        assert_eq!(
            upstream_tool_name(Some("exec"), Some("browser"), &meta).as_deref(),
            Some("browser__exec")
        );
        assert_eq!(
            upstream_tool_name(Some("exec"), Some("functions"), &meta).as_deref(),
            Some("exec")
        );
        let (display, ns, kind) = tool_call_info("browser__exec", &meta, &Vec::new());
        assert_eq!(display, "exec");
        assert_eq!(ns.as_deref(), Some("browser"));
        assert_eq!(kind, None);
        let (_, _, kind) = tool_call_info("exec", &meta, &Vec::new());
        assert_eq!(kind.as_deref(), Some("custom"));
    }

    #[test]
    fn prepare_responses_body_end_to_end() {
        let converted = prepare_responses_body(
            &json!({
                "model": "gpt-x",
                "input": [{"type": "message", "role": "user",
                           "content": "hi"}],
                "tools": [{"type": "custom", "name": "exec",
                           "description": "run"}],
                "stream": true
            }),
            &opts(),
        );
        assert_eq!(converted.body["model"], "default-model");
        assert_eq!(converted.body["messages"][0]["content"], "hi");
        // Custom tool adapted to function with input field.
        assert_eq!(
            converted.body["tools"][0]["function"]["parameters"]["required"],
            json!(["input"])
        );
    }

    #[test]
    fn tool_call_item_shapes() {
        let custom = tool_call_item(
            &ToolCallState {
                id: "c1".to_string(),
                name: "exec".to_string(),
                upstream_name: "exec".to_string(),
                namespace: Some("functions".to_string()),
                custom_kind: Some("custom".to_string()),
                args: "{\"input\":\"cat file.txt\"}".to_string(),
            },
            "completed",
            true,
        );
        assert_eq!(custom["type"], "custom_tool_call");
        assert_eq!(custom["id"], "ctc_c1");
        assert_eq!(custom["namespace"], "functions");
        // Plain shell repaired into JS exec form.
        assert!(custom["input"]
            .as_str()
            .unwrap()
            .contains("tools.exec_command"));

        let function = tool_call_item(
            &ToolCallState {
                id: "c2".to_string(),
                name: "read".to_string(),
                upstream_name: "read".to_string(),
                namespace: None,
                custom_kind: None,
                args: "{\"path\":\"/x\"}".to_string(),
            },
            "completed",
            true,
        );
        assert_eq!(function["type"], "function_call");
        assert_eq!(function["arguments"], "{\"path\":\"/x\"}");
        assert!(function.get("namespace").is_none());
        assert_eq!(repair_exec_input("const x = 1;"), "const x = 1;");
    }

    #[test]
    fn nonstream_response_translation() {
        let payload = json!({
            "choices": [{"message": {
                "content": "answer",
                "tool_calls": [{"id": "call_1", "function": {
                    "name": "exec",
                    "arguments": "{\"input\":\"ls\"}"}}]
            }}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                      "total_tokens": 15}
        });
        let meta = tool_meta(
            Some(&json!([{"type": "custom", "name": "exec"}])),
            &Vec::new(),
        );
        let custom = custom_tool_map(Some(&json!([{"type": "custom", "name": "exec"}])));
        let out =
            chat_response_to_responses(&payload, "rid", Some(&json!("model")), &meta, &custom)
                .unwrap();
        assert_eq!(out["id"], "resp_rid");
        assert_eq!(out["output"][0]["content"][0]["text"], "answer");
        assert_eq!(out["output"][1]["type"], "custom_tool_call");
        assert_eq!(out["usage"]["input_tokens"], 10);
        // Errors pass through (None).
        assert!(chat_response_to_responses(
            &json!({"error": {"message": "x"}}),
            "rid",
            None,
            &meta,
            &custom
        )
        .is_none());
    }

    fn translator() -> ResponsesStreamTranslator {
        ResponsesStreamTranslator::new(
            "resp_rid",
            "msg_rid",
            json!("model"),
            "rid",
            Vec::new(),
            Vec::new(),
        )
    }

    fn chat_frame(delta: Value, finish: Option<&str>) -> Vec<u8> {
        format!(
            "data: {}\n\n",
            json!({"choices": [{"delta": delta, "finish_reason": finish}]})
        )
        .into_bytes()
    }

    #[test]
    fn stream_text_completion() {
        let mut t = translator();
        let mut out = t.start_frames();
        out.extend(t.feed_bytes(&chat_frame(json!({"content": "hel"}), None)));
        out.extend(t.feed_bytes(&chat_frame(json!({"content": "lo"}), Some("stop"))));
        out.extend(t.finish());
        let text = frames_text(&out);
        assert!(text.contains("response.created"));
        assert!(text.contains("response.output_text.delta"));
        assert!(text.contains("\"text\":\"hello\""));
        assert!(text.contains("response.completed"));
        assert!(!text.contains("response.failed"));
    }

    #[test]
    fn stream_tool_call_completion() {
        let meta = tool_meta(
            Some(&json!([{"type": "function", "name": "read"}])),
            &Vec::new(),
        );
        let mut t = ResponsesStreamTranslator::new(
            "resp_rid",
            "msg_rid",
            json!("model"),
            "rid",
            meta,
            Vec::new(),
        );
        let mut out = t.start_frames();
        out.extend(t.feed_bytes(&chat_frame(
            json!({"tool_calls": [{"index": 0, "id": "call_1",
                "function": {"name": "rea", "arguments": "{\"pa"}}]}),
            None,
        )));
        out.extend(t.feed_bytes(&chat_frame(
            json!({"tool_calls": [{"index": 0,
                "function": {"name": "read", "arguments": "th\":1}"}}]}),
            Some("tool_calls"),
        )));
        out.extend(t.finish());
        let text = frames_text(&out);
        assert!(text.contains("response.output_item.added"));
        assert!(text.contains("response.function_call_arguments.done"));
        assert!(text.contains("\"arguments\":\"{\\\"path\\\":1}\""));
        assert!(text.contains("response.completed"));
    }

    #[test]
    fn stream_empty_and_truncated_fail() {
        let mut t = translator();
        let _ = t.start_frames();
        let out = t.finish();
        assert!(frames_text(&out).contains("response.failed"));
        assert!(frames_text(&out).contains("no output"));

        let mut t = translator();
        let _ = t.start_frames();
        let _ = t.feed_bytes(&chat_frame(json!({"content": "partial"}), Some("length")));
        let out = t.finish();
        assert!(frames_text(&out).contains("stopped early (length)"));

        // Malformed tool arguments never complete cleanly.
        let mut t = translator();
        let _ = t.start_frames();
        let _ = t.feed_bytes(&chat_frame(
            json!({"tool_calls": [{"index": 0, "id": "c1",
                "function": {"name": "read", "arguments": "{oops"}}]}),
            Some("tool_calls"),
        ));
        let out = t.finish();
        assert!(frames_text(&out).contains("malformed tool arguments"));
    }

    #[test]
    fn stream_upstream_error_and_malformed() {
        let mut t = translator();
        let _ = t.start_frames();
        let out =
            t.feed_bytes(format!("data: {}\n\n", json!({"error": {"message": "boom"}})).as_bytes());
        assert!(frames_text(&out).contains("response.failed"));
        assert!(frames_text(&out).contains("boom"));
        assert!(t.finish().is_empty());

        let mut t = translator();
        let _ = t.start_frames();
        let out = t.feed_bytes(b"data: {not json}\n\n");
        assert!(frames_text(&out).contains("response.failed"));
    }

    #[test]
    fn stream_trailing_frame_flush() {
        let mut t = translator();
        let _ = t.start_frames();
        // No terminating blank line on the final frame.
        let frame = chat_frame(json!({"content": "tail"}), Some("stop"));
        let _ = t.feed_bytes(&frame[..frame.len() - 2]);
        let out = t.finish();
        let text = frames_text(&out);
        assert!(text.contains("tail"));
        assert!(text.contains("response.completed"));
    }

    #[test]
    fn flatten_and_message_content() {
        assert_eq!(
            flatten_tool_output(Some(&json!([
                {"type": "input_text", "text": "a"},
                {"type": "input_image", "image_url": "x"},
                {"type": "other", "v": 1}
            ]))),
            "a\n[image output omitted]\n{\"type\":\"other\",\"v\":1}"
        );
        assert_eq!(
            message_content(Some(&json!([
                {"type": "input_text", "text": "see"},
                {"type": "input_image", "image_url": "https://e/i.png"}
            ]))),
            json!([{"type": "text", "text": "see"},
                   {"type": "image_url",
                    "image_url": {"url": "https://e/i.png"}}])
        );
        assert_eq!(
            message_content(Some(&json!([
                {"type": "input_file", "filename": "a.txt"}
            ]))),
            json!("[attached file: a.txt]")
        );
    }
}
