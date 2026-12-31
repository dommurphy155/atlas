//! Multi-Chat room rendering — Rust port of tui/room_render.py (the
//! deliberate blend of the three native harness TUIs; see tui/README.md
//! "Room blend map"). Pure functions returning ANSI strings so they
//! unit-test without a terminal. Agent text is untrusted: control/escape
//! bytes are stripped before painting, so a message cannot inject
//! terminal escapes (the Rich-markup escaping role in Python).

use crate::json::Value;
use crate::term::{fg, local_hm, paint, paint_bold, BOLD, ITALIC, RESET};
use std::collections::HashMap;

pub fn identity(author: &str) -> (&'static str, &'static str, String, &'static str) {
    match author.to_lowercase().as_str() {
        "hermes" => ("◆", "#d9a520", "Hermes".into(), "orchestrator"),
        "claude" => ("✳", "#c97a52", "Claude".into(), "coder"),
        "codex" => ("⬡", "#f4ede3", "Codex".into(), "reviewer"),
        "dominic" | "user" | "human" => ("●", "#e8e3da", "Dominic".into(), "you"),
        "system" => ("⚙", "#8a7f72", "Atlas".into(), "dispatcher"),
        _ => (
            "●",
            "#e8e3da",
            if author.is_empty() {
                "?".into()
            } else {
                author.into()
            },
            "",
        ),
    }
}

const VERBS: &[(&str, &[&str])] = &[
    (
        "hermes",
        &[
            "Orchestrating",
            "Delegating",
            "Weighing",
            "Coordinating",
            "Digesting",
        ],
    ),
    (
        "claude",
        &[
            "Forging",
            "Sculpting",
            "Wiring",
            "Refactoring",
            "Chiselling",
        ],
    ),
    (
        "codex",
        &[
            "Reviewing",
            "Auditing",
            "Verifying",
            "Scrutinising",
            "Checking",
        ],
    ),
];
const SPINNER: &str = "✳✴✶✷✸✹✺✻✼✽";
pub const BUSY: &[&str] = &[
    "thinking",
    "working",
    "delegated",
    "queued",
    "active",
    "running",
    "busy",
    "awaiting_approval",
];
pub const SLASH: &[(&str, &str)] = &[
    ("/stop", "stop all agents (kill switch)"),
    ("/status", "room status, budget, members"),
    ("/board", "task board overlay"),
    ("/rooms", "switch room"),
    ("/new", "new room in current folder"),
    ("/approve", "allow pending approval once"),
    ("/deny", "deny pending approval"),
    ("/clear", "clear the timeline view"),
    ("/help", "commands + keys"),
];
pub const MENTIONS: &[&str] = &["@hermes", "@claude", "@codex", "@all"];

/// Strip terminal control bytes from untrusted text (keep \n, \t->space).
pub fn sanitize(text: &str) -> String {
    text.chars()
        .filter_map(|c| match c {
            '\n' => Some('\n'),
            '\t' => Some(' '),
            c if (c as u32) < 0x20 || (0x7f..0xa0).contains(&(c as u32)) => None,
            c => Some(c),
        })
        .collect()
}

fn time_hm(ts: Option<&Value>) -> String {
    match ts.and_then(|v| v.as_f64()) {
        Some(t) if t != 0.0 => local_hm(t as i64),
        _ => String::new(),
    }
}

const BOILER: &[&str] = &[
    "no result yet",
    "dispatch confirmation",
    "sequenced to verify",
    "i'll report",
    "once the room returns",
    "that's just the dispatch",
];

/// Strip `t_<hex>` internal ids: `\s*\(?`?t_[0-9a-f]{16,}`?\)?\s*:?`
fn strip_ids(line: &str) -> String {
    let mut out = String::new();
    let bytes: Vec<char> = line.chars().collect();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == 't' && i + 1 < bytes.len() && bytes[i + 1] == '_' {
            let mut j = i + 2;
            while j < bytes.len() && bytes[j].is_ascii_hexdigit() && !bytes[j].is_ascii_uppercase()
            {
                j += 1;
            }
            if j - (i + 2) >= 16 {
                // swallow surrounding ()/backticks/colon like the regex
                while out.ends_with([' ', '(', '`']) {
                    out.pop();
                }
                let mut k = j;
                while k < bytes.len() && matches!(bytes[k], '`' | ')' | ':' | ' ') {
                    k += 1;
                    if bytes[k - 1] == ':' {
                        break;
                    }
                }
                i = k;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    out
}

pub fn clean_body(body: &str) -> String {
    let mut out: Vec<String> = Vec::new();
    let mut in_diff = false;
    for line in sanitize(body).lines() {
        if line.starts_with("diff --git") {
            in_diff = true;
            continue;
        }
        if in_diff {
            if line.starts_with("@@")
                || line.starts_with('+')
                || line.starts_with('-')
                || line.starts_with("index ")
                || line.starts_with("---")
                || line.starts_with("+++")
            {
                continue;
            }
            in_diff = false;
        }
        let low = line.to_lowercase();
        if BOILER.iter().any(|b| low.contains(b)) {
            continue;
        }
        out.push(strip_ids(line).trim_end().to_string());
    }
    let text = out.join("\n");
    let text = text.trim_matches('\n');
    // collapse 3+ newlines to 2
    let mut collapsed = String::new();
    let mut run = 0;
    for c in text.chars() {
        if c == '\n' {
            run += 1;
            if run > 2 {
                continue;
            }
        } else {
            run = 0;
        }
        collapsed.push(c);
    }
    collapsed
}

/// Markdown-lite: **bold**, `code`, headings. Input already sanitized.
pub fn md_lite(line: &str) -> String {
    let mut e = line.to_string();
    e = replace_pairs(&e, "**", &format!("{BOLD}"), RESET);
    e = replace_pairs(&e, "`", &fg("#f0a35e"), RESET);
    if e.starts_with('#') {
        e = format!("{BOLD}{}{RESET}", e.trim_start_matches(['#', ' ']));
    }
    e
}

fn replace_pairs(text: &str, delim: &str, open: &str, close: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(start) = rest.find(delim) {
        let after = &rest[start + delim.len()..];
        match after.find(delim) {
            Some(end) if end > 0 => {
                out.push_str(&rest[..start]);
                out.push_str(open);
                out.push_str(&after[..end]);
                out.push_str(close);
                rest = &after[end + delim.len()..];
            }
            _ => break,
        }
    }
    out.push_str(rest);
    out
}

fn short_path(path: &str) -> String {
    let parts: Vec<&str> = path.split('/').filter(|x| !x.is_empty()).collect();
    if parts.len() > 2 {
        parts[parts.len() - 2..].join("/")
    } else {
        path.to_string()
    }
}

fn meta_obj(m: &Value) -> Value {
    match m.get("meta") {
        Some(Value::Str(txt)) => crate::json::parse(txt).unwrap_or(Value::Null),
        Some(v) => v.clone(),
        None => Value::Null,
    }
}

pub fn tool_line(m: &Value, expanded: bool) -> String {
    let meta = meta_obj(m);
    let tool = meta
        .get("tool")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string())
        .or_else(|| {
            m.get("body")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
        })
        .unwrap_or_else(|| "tool".into());
    let args = match meta.get("args") {
        Some(Value::Str(txt)) => crate::json::parse(txt)
            .unwrap_or_else(|_| crate::json::obj(vec![("detail", crate::json::s(txt))])),
        Some(v) => v.clone(),
        None => Value::Null,
    };
    let arg = |k: &str| {
        args.get(k)
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string()
    };
    let path = ["file_path", "path", "notebook_path"]
        .iter()
        .map(|k| arg(k))
        .find(|p| !p.is_empty())
        .unwrap_or_default();
    let name = tool.rsplit("__").next().unwrap_or(&tool).to_string();
    let low = name.to_lowercase();
    let head = |label: &str, detail: &str| {
        if detail.is_empty() {
            format!("⏺ {BOLD}{label}{RESET}")
        } else {
            format!("⏺ {BOLD}{label}{RESET}({})", sanitize(detail))
        }
    };
    match low.as_str() {
        "write" | "write_file" | "create_file" => {
            // Write never shows content.
            head("Write", &short_path(&path))
        }
        "edit" | "multiedit" | "patch" | "apply_patch" | "notebookedit" => {
            let mut out = head("Update", &short_path(&path));
            let (mut old, mut new) = (arg("old_string"), arg("new_string"));
            if old.is_empty() {
                if let Some(edits) = args.get("edits").and_then(|v| v.as_arr()) {
                    if let Some(e0) = edits.first() {
                        old = e0
                            .get("old_string")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .into();
                        new = e0
                            .get("new_string")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .into();
                    }
                }
            }
            if !old.is_empty() || !new.is_empty() {
                let new_lines: Vec<&str> = new.lines().collect();
                let old_lines: Vec<&str> = old.lines().collect();
                let removed: Vec<&str> = old_lines
                    .iter()
                    .filter(|l| !new_lines.contains(l))
                    .copied()
                    .collect();
                let added: Vec<&str> = new_lines
                    .iter()
                    .filter(|l| !old_lines.contains(l))
                    .copied()
                    .collect();
                out.push_str(&paint(
                    &format!("  added {} · removed {}", added.len(), removed.len()),
                    "#8a7f72",
                ));
                let shown_r = if expanded {
                    removed.len()
                } else {
                    removed.len().min(4)
                };
                let shown_a = if expanded {
                    added.len()
                } else {
                    added.len().min(4)
                };
                for l in &removed[..shown_r] {
                    out.push_str(&format!(
                        "\n  {}",
                        paint(
                            &format!("- {}", sanitize(&truncate_chars(l, 100))),
                            "#c75146"
                        )
                    ));
                }
                for l in &added[..shown_a] {
                    out.push_str(&format!(
                        "\n  {}",
                        paint(
                            &format!("+ {}", sanitize(&truncate_chars(l, 100))),
                            "#7fb069"
                        )
                    ));
                }
                let extra = (removed.len() - shown_r) + (added.len() - shown_a);
                if extra > 0 {
                    out.push_str(&format!(
                        "\n  {}",
                        paint(&format!("… +{extra} lines (o)"), "#8a7f72")
                    ));
                }
            }
            out
        }
        "bash" | "terminal" | "execute" | "command_execution" | "shell" => {
            let cmd = {
                let c = arg("command");
                if c.is_empty() {
                    arg("detail")
                } else {
                    c
                }
            };
            let first = cmd.lines().next().unwrap_or("");
            head("Bash", &truncate_chars(first, 90))
        }
        "read" | "read_file" | "glob" | "grep" | "search" | "ls" => {
            let target = if !path.is_empty() {
                short_path(&path)
            } else {
                let p = arg("pattern");
                let p = if p.is_empty() { arg("query") } else { p };
                truncate_chars(&p, 60)
            };
            let label = capitalize(&name);
            head(&label, &target)
        }
        _ => {
            let detail = if !path.is_empty() {
                path.clone()
            } else {
                let q = arg("query");
                let q = if q.is_empty() { arg("url") } else { q };
                truncate_chars(&q, 60)
            };
            head(&name, &short_path(&detail))
        }
    }
}

fn truncate_chars(s: &str, n: usize) -> String {
    s.chars().take(n).collect()
}
fn capitalize(s: &str) -> String {
    let mut chars = s.chars();
    match chars.next() {
        Some(c) => c.to_uppercase().collect::<String>() + &chars.as_str().to_lowercase(),
        None => String::new(),
    }
}

pub fn render_message(m: &Value, expanded: bool) -> String {
    let author = ["author", "role", "agent"]
        .iter()
        .filter_map(|k| m.get(k).and_then(|v| v.as_str()))
        .next()
        .unwrap_or("?")
        .to_string();
    let (glyph, colour, name, role) = identity(&author);
    let kind = m.get("kind").and_then(|v| v.as_str()).unwrap_or("text");
    let raw_body = ["body", "content", "text"]
        .iter()
        .filter_map(|k| m.get(k).and_then(|v| v.as_str()))
        .next()
        .unwrap_or("");
    let body = clean_body(raw_body);
    let when = time_hm(m.get("ts"));
    let mut head = paint_bold(&format!("{glyph} {name}"), colour);
    if !role.is_empty() {
        head.push_str(&paint(&format!(" {role}"), "#8a7f72"));
    }
    if !when.is_empty() {
        head.push_str(&paint(&format!(" {when}"), "#8a7f72"));
    }
    let rule = format!("{} ", paint("│", colour));
    let ruled = |lines: Vec<String>| {
        lines
            .iter()
            .map(|l| format!("{rule}{l}"))
            .collect::<Vec<_>>()
            .join("\n")
    };
    match kind {
        "status" | "system_note" => {
            let low = body.to_lowercase();
            if [
                "delegation rejected",
                "duplicate dispatch",
                "wall-clock warning",
                "token usage at",
            ]
            .iter()
            .any(|k| low.contains(k))
            {
                return String::new();
            }
            paint(&format!("⚙ {body}"), "#8a7f72")
        }
        "delegation" => format!(
            "{head}{}\n{}",
            paint(" → delegation", "#e07b39"),
            ruled(body.lines().map(md_lite).collect())
        ),
        "tool_group" => format!(
            "{head}\n{}",
            ruled(
                tool_line(m, expanded)
                    .lines()
                    .map(|l| l.to_string())
                    .collect()
            )
        ),
        "approval" => format!(
            "{} {head}\n{}",
            paint("⚠ approval", "#e07b39"),
            ruled(body.lines().map(|l| l.to_string()).collect())
        ),
        "result" => {
            let up = body.to_uppercase();
            let verdict = if up.contains("PASS") {
                paint_bold(" ✓ PASS", "#7fb069")
            } else if up.contains("FAIL") || up.contains("REJECT") {
                paint_bold(" ✗ FAIL", "#c75146")
            } else {
                String::new()
            };
            format!(
                "{head}{verdict}\n{}",
                ruled(body.lines().map(md_lite).collect())
            )
        }
        "plan" => {
            let mut out = vec![format!("{head}{}", paint(" plan", "#8a7f72"))];
            for l in body.lines() {
                let s = l.trim().trim_start_matches(['-', '*', ' ']);
                let done = s.to_lowercase().starts_with("[x]")
                    || s.starts_with('✓')
                    || s.to_lowercase().starts_with("done");
                let bx = if done {
                    paint("☑", "#7fb069")
                } else {
                    "☐".into()
                };
                out.push(format!("{rule}{bx} {s}"));
            }
            out.join("\n")
        }
        _ => {
            if body.is_empty() {
                return String::new();
            }
            format!("{head}\n{}", ruled(body.lines().map(md_lite).collect()))
        }
    }
}

pub fn dedupe_messages(messages: &[Value]) -> Vec<Value> {
    let mut out: Vec<Value> = Vec::new();
    let mut seen: HashMap<(String, String, String), Option<f64>> = HashMap::new();
    for m in messages {
        if m.as_obj().is_none() {
            out.push(m.clone());
            continue;
        }
        let body = ["body", "content", "text"]
            .iter()
            .filter_map(|k| m.get(k).and_then(|v| v.as_str()))
            .next()
            .unwrap_or("")
            .to_string();
        let author = ["author", "role", "agent"]
            .iter()
            .filter_map(|k| m.get(k).and_then(|v| v.as_str()))
            .next()
            .unwrap_or("")
            .to_lowercase();
        let kind = m
            .get("kind")
            .and_then(|v| v.as_str())
            .unwrap_or("text")
            .to_string();
        let ts = m.get("ts").and_then(|v| v.as_f64());
        let key = (author, kind, body.clone());
        if let Some(prev) = seen.get(&key) {
            if !body.is_empty()
                && (ts.is_none() || prev.is_none() || (ts.unwrap() - prev.unwrap()).abs() <= 120.0)
            {
                continue;
            }
        }
        seen.insert(key, ts);
        out.push(m.clone());
    }
    out
}

fn board_obj(tasks: &Value) -> Option<&Value> {
    tasks.get("board").or_else(|| tasks.get("tasks"))
}

#[allow(dead_code)] // parity with room_render.py; unit-tested
pub fn board_summary(tasks: &Value) -> String {
    let board = match board_obj(tasks) {
        Some(b) if b.as_obj().map(|o| !o.is_empty()).unwrap_or(false) => b,
        _ => return "☐ board: no tasks · /board".into(),
    };
    let mut bits = Vec::new();
    for (column, items) in board.as_obj().unwrap() {
        if let Some(items) = items.as_arr() {
            if !items.is_empty() {
                bits.push(format!(
                    "{} {} {}",
                    column_icon(column),
                    column,
                    items.len()
                ));
            }
        }
    }
    format!(
        "board: {} · /board",
        if bits.is_empty() {
            "empty".into()
        } else {
            bits.join(" · ")
        }
    )
}

pub fn column_icon(column: &str) -> &'static str {
    match column {
        "pending" | "Pending" => "☐",
        "in_progress" | "In progress" => "◐",
        "awaiting_review" | "Awaiting review" => "◑",
        "blocked" | "Blocked" => "⚠",
        "completed" | "Completed" => "☑",
        "failed" | "Failed" => "✗",
        _ => "•",
    }
}

pub fn render_board(tasks: &Value) -> String {
    let mut lines: Vec<String> = Vec::new();
    match board_obj(tasks) {
        Some(board) if board.as_obj().is_some() => {
            for (column, items) in board.as_obj().unwrap() {
                let Some(items) = items.as_arr() else {
                    continue;
                };
                lines.push(paint_bold(
                    &format!(
                        "{} {} ({})",
                        column_icon(column),
                        sanitize(column),
                        items.len()
                    ),
                    "#f0a35e",
                ));
                for t in items.iter().take(8) {
                    if t.as_obj().is_some() {
                        let title = ["title", "objective", "intent"]
                            .iter()
                            .filter_map(|k| t.get(k).and_then(|v| v.as_str()))
                            .next()
                            .unwrap_or("?");
                        let to = t
                            .get("to_agent")
                            .or_else(|| t.get("to"))
                            .and_then(|v| v.as_str())
                            .unwrap_or("");
                        let who = if to.is_empty() {
                            String::new()
                        } else {
                            let (g, c, n, _) = identity(to);
                            paint(&format!(" {g} {n}"), c)
                        };
                        lines.push(format!("  {}{who}", sanitize(&truncate_chars(title, 30))));
                    } else {
                        lines.push(format!("  {}", sanitize(&truncate_chars(&t.display(), 30))));
                    }
                }
            }
        }
        Some(board) if board.as_arr().is_some() => {
            for t in board.as_arr().unwrap().iter().take(20) {
                if t.as_obj().is_some() {
                    let state = t.get("state").and_then(|v| v.as_str()).unwrap_or("");
                    let title = t.get("title").and_then(|v| v.as_str()).unwrap_or("");
                    lines.push(format!(
                        "{} {}",
                        column_icon(state),
                        sanitize(&truncate_chars(title, 28))
                    ));
                }
            }
        }
        _ => {}
    }
    if lines.is_empty() {
        "No tasks yet.".into()
    } else {
        lines.join("\n")
    }
}

pub fn busy_members(members: &[Value]) -> Vec<&Value> {
    members
        .iter()
        .filter(|m| {
            m.get("status")
                .and_then(|v| v.as_str())
                .map(|s| BUSY.contains(&s.to_lowercase().as_str()))
                .unwrap_or(false)
        })
        .collect()
}

pub fn spinner_line(members: &[Value], tick: u64, now: f64, queued: usize) -> String {
    let busy = busy_members(members);
    if busy.is_empty() {
        return if queued > 0 {
            paint(
                &format!("{queued} queued — sends when room is idle"),
                "#8a7f72",
            )
        } else {
            String::new()
        };
    }
    let spin: Vec<char> = SPINNER.chars().collect();
    let mut parts: Vec<String> = Vec::new();
    for m in &busy {
        let agent = m
            .get("agent")
            .and_then(|v| v.as_str())
            .unwrap_or("?")
            .to_lowercase();
        let (_, colour, name, _) = identity(&agent);
        let verbs = VERBS
            .iter()
            .find(|(a, _)| *a == agent)
            .map(|(_, v)| *v)
            .unwrap_or(&["Working"]);
        let mut verb = m
            .get("verb")
            .or_else(|| m.get("current_verb"))
            .and_then(|v| v.as_str())
            .map(|s| s.to_string())
            .unwrap_or_else(|| verbs[((tick / 8) as usize) % verbs.len()].to_string());
        let elapsed = m.get("elapsed_s").and_then(|v| v.as_f64()).or_else(|| {
            m.get("started_at")
                .and_then(|v| v.as_f64())
                .map(|started| (now - started).max(0.0))
        });
        if let Some(tool) = m.get("tool").and_then(|v| v.as_str()) {
            verb = tool.to_string();
            if let Some(detail) = m.get("tool_detail").and_then(|v| v.as_str()) {
                verb.push_str(&format!(" {}", truncate_chars(detail, 40)));
            }
        } else if m
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_lowercase()
            == "awaiting_approval"
        {
            verb = "waiting on your approval".into();
        }
        let mut bits = vec![format!("{}…", sanitize(&verb))];
        if let Some(e) = elapsed {
            bits.push(format!("{}s", e as i64));
        }
        if let Some(tokens) = m.get("tokens").or_else(|| m.get("tokens_out")) {
            if tokens.truthy() {
                bits.push(format!("{} tok", tokens.display()));
            }
        }
        parts.push(format!(
            "{} {}",
            paint(
                &format!("{} {name}", spin[(tick as usize) % spin.len()]),
                colour
            ),
            paint(&bits.join(" · "), "#8a7f72")
        ));
    }
    let mut line = format!(
        "{}  {}",
        parts.join("   "),
        paint("Esc to interrupt", "#8a7f72")
    );
    for m in &busy {
        let thinking = m.get("thinking").and_then(|v| v.as_str()).unwrap_or("");
        let tail: String = sanitize(thinking)
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        let tail = if tail.chars().count() > 140 {
            tail.chars().skip(tail.chars().count() - 140).collect()
        } else {
            tail
        };
        if !tail.is_empty() {
            let agent = m.get("agent").and_then(|v| v.as_str()).unwrap_or("?");
            let (glyph, colour, _, _) = identity(agent);
            line.push_str(&format!(
                "\n{} {ITALIC}{}{RESET}",
                paint(glyph, colour),
                paint(&tail, "#8a7f72")
            ));
        }
    }
    if queued > 0 {
        line.push_str(&paint(&format!("  {queued} queued"), "#e07b39"));
    }
    line
}

pub fn status_line(detail: &Value, queued: usize, compact: bool) -> String {
    if detail.as_obj().map(|o| o.is_empty()).unwrap_or(true) {
        return String::new();
    }
    let room = detail.get("room").cloned().unwrap_or(Value::Null);
    let budget = detail.get("budget").cloned().unwrap_or(Value::Null);
    let members = detail
        .get("members")
        .and_then(|v| v.as_arr())
        .cloned()
        .unwrap_or_default();
    let mut presence: Vec<String> = Vec::new();
    let mut glyphs: Vec<String> = Vec::new();
    for agent in ["hermes", "claude", "codex"] {
        let (glyph, colour, name, _) = identity(agent);
        let m = members.iter().find(|x| {
            x.get("agent")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_lowercase()
                == agent
        });
        let st = m
            .and_then(|x| x.get("status"))
            .and_then(|v| v.as_str())
            .unwrap_or("idle")
            .to_lowercase();
        let dot = if BUSY.contains(&st.as_str()) {
            colour
        } else {
            "#8a7f72"
        };
        glyphs.push(paint(glyph, dot));
        presence.push(format!(
            "{} {name} {}",
            paint(glyph, dot),
            paint(&st, "#8a7f72")
        ));
    }
    let steps = budget.get("steps").and_then(|v| v.as_f64());
    let soft = budget
        .get("soft_steps")
        .and_then(|v| v.as_f64())
        .unwrap_or(12.0);
    let hard = budget
        .get("hard_steps")
        .and_then(|v| v.as_f64())
        .unwrap_or(20.0);
    let title = room.get("title").and_then(|v| v.as_str()).unwrap_or("room");
    if compact {
        let mut bits = vec![paint_bold(&sanitize(title), "#e8e3da"), glyphs.join(" ")];
        if let Some(steps) = steps {
            bits.push(paint(
                &format!("steps {}/{}", steps as i64, hard as i64),
                "#8a7f72",
            ));
        }
        if queued > 0 {
            bits.push(paint(&format!("{queued} queued"), "#e07b39"));
        }
        return bits.join("  │  ");
    }
    let mut bits = vec![
        paint_bold(&sanitize(title), "#e8e3da"),
        presence.join(" · "),
    ];
    if let Some(cwd) = room.get("cwd").and_then(|v| v.as_str()) {
        if !cwd.is_empty() {
            bits.push(paint(&sanitize(cwd), "#8a7f72"));
        }
    }
    if let Some(steps) = steps {
        let warn = if steps >= hard {
            "#c75146"
        } else if steps >= soft {
            "#e07b39"
        } else {
            "#8a7f72"
        };
        bits.push(paint(
            &format!(
                "steps {}/{} soft · {} hard",
                steps as i64, soft as i64, hard as i64
            ),
            warn,
        ));
    }
    if let Some(tokens) = budget.get("tokens") {
        if tokens.truthy() {
            bits.push(paint(&format!("{} tok", tokens.display()), "#8a7f72"));
        }
    }
    if queued > 0 {
        bits.push(paint(&format!("{queued} queued"), "#e07b39"));
    }
    bits.join("  │  ")
}

pub fn completions(text: &str) -> Vec<(String, String)> {
    // @mention at end: @(\w*)$
    if let Some(at) = text.rfind('@') {
        let tail = &text[at + 1..];
        if tail.chars().all(|c| c.is_alphanumeric() || c == '_') {
            return MENTIONS
                .iter()
                .filter(|a| a[1..].starts_with(&tail.to_lowercase()))
                .map(|a| {
                    let role = identity(&a[1..]).3;
                    (
                        a.to_string(),
                        if role.is_empty() {
                            "everyone".into()
                        } else {
                            role.into()
                        },
                    )
                })
                .collect();
        }
    }
    if text.starts_with('/') && !text.contains(' ') {
        return SLASH
            .iter()
            .filter(|(c, _)| c.starts_with(&text.to_lowercase()))
            .map(|(c, d)| (c.to_string(), d.to_string()))
            .collect();
    }
    Vec::new()
}

pub fn header_line(
    detail: &Value,
    overview: &Value,
    rooms: &[Value],
    room_id: Option<&str>,
) -> String {
    let room = detail.get("room").cloned().unwrap_or(Value::Null);
    let mut title = room
        .get("title")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    if title.is_none() && !rooms.is_empty() {
        let found = rooms
            .iter()
            .find(|r| r.get("id").map(|v| v.display()).as_deref() == room_id)
            .or_else(|| rooms.first());
        title = found
            .and_then(|r| r.get("title"))
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
    }
    let rp = overview
        .get("runtime_provider")
        .cloned()
        .unwrap_or(Value::Null);
    let cfg = overview.get("config").cloned().unwrap_or(Value::Null);
    let model = rp
        .get("model")
        .and_then(|v| v.as_str())
        .or_else(|| cfg.get("default_model").and_then(|v| v.as_str()));
    let provider = rp
        .get("provider")
        .and_then(|v| v.as_str())
        .or_else(|| cfg.get("provider").and_then(|v| v.as_str()));
    let cwd = room.get("cwd").and_then(|v| v.as_str());
    let mut line1 = format!(
        "{} {}",
        paint("✳", "#c97a52"),
        paint_bold("Atlas Room", "#e8e3da")
    );
    if let Some(title) = title {
        line1.push_str(&paint(&format!("  {}", sanitize(&title)), "#8a7f72"));
    }
    let bits: Vec<String> = [model, provider, cwd]
        .iter()
        .filter_map(|x| *x)
        .filter(|x| !x.is_empty())
        .map(|x| sanitize(x))
        .collect();
    let line2 = if bits.is_empty() {
        paint(
            "◆ Hermes orchestrates · ✳ Claude writes · ⬡ Codex reviews",
            "#8a7f72",
        )
    } else {
        paint(&bits.join(" · "), "#8a7f72")
    };
    format!("{line1}\n{line2}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::parse;
    use crate::term::strip_ansi;

    fn msg(json: &str) -> Value {
        parse(json).unwrap()
    }

    #[test]
    fn room_render_blend() {
        let m = render_message(
            &msg(r#"{"author":"claude","kind":"text","body":"done [not markup]","ts":1700000000}"#),
            false,
        );
        let plain = strip_ansi(&m);
        assert!(plain.contains('✳') && plain.contains("Claude") && plain.contains("coder"));
        assert!(plain.contains("[not markup]"));
        // escape injection stripped
        let evil = render_message(
            &msg("{\"author\":\"claude\",\"body\":\"hi\\u001b[2Jbye\"}"),
            false,
        );
        assert!(!strip_ansi(&evil).contains("[2J") || !evil.contains("\x1b[2J"));

        let tool = render_message(
            &msg(
                r#"{"author":"codex","kind":"tool_group","body":"Read","meta":{"tool":"Read","args":{"file_path":"app.py"}}}"#,
            ),
            false,
        );
        assert!(strip_ansi(&tool).contains("⏺") && strip_ansi(&tool).contains("app.py"));

        let write = render_message(
            &msg(
                r#"{"author":"claude","kind":"tool_group","body":"Write","meta":{"tool":"Write","args":{"file_path":"/root/test.txt","content":"hello world secret"}}}"#,
            ),
            false,
        );
        assert!(strip_ansi(&write).contains("Write") && !write.contains("secret"));

        let edit = render_message(
            &msg(
                r#"{"author":"claude","kind":"tool_group","body":"Edit","meta":{"tool":"Edit","args":{"file_path":"x.py","old_string":"a = 1","new_string":"a = 2"}}}"#,
            ),
            false,
        );
        assert!(strip_ansi(&edit).contains("Update"));
        assert!(strip_ansi(&edit).contains("- a = 1") && strip_ansi(&edit).contains("+ a = 2"));

        let chat = render_message(
            &msg(
                r#"{"author":"hermes","kind":"text","body":"Sent.\n- **Claude** (`t_0123456789abcdef0123`): write it\nNo result yet — dispatch confirmation."}"#,
            ),
            false,
        );
        let plain = strip_ansi(&chat);
        assert!(
            !plain.contains("**")
                && !plain.contains("t_0123")
                && !plain.contains("dispatch confirmation")
        );

        let spin = spinner_line(
            &[msg(
                r#"{"agent":"claude","status":"thinking","started_at":0,"thinking":"checking the file first"}"#,
            )],
            1,
            10.0,
            0,
        );
        assert!(strip_ansi(&spin).contains("checking the file"));

        let diff = render_message(
            &msg(
                r#"{"author":"claude","kind":"result","body":"Verdict: PASS\ndiff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new"}"#,
            ),
            false,
        );
        assert!(strip_ansi(&diff).contains("✓ PASS") && !strip_ansi(&diff).contains("diff --git"));

        let plan = render_message(
            &msg(r#"{"author":"hermes","kind":"plan","body":"[x] plan it\nwrite code"}"#),
            false,
        );
        assert!(strip_ansi(&plan).contains('☑') && strip_ansi(&plan).contains('☐'));

        let members = vec![msg(
            r#"{"agent":"claude","status":"working","elapsed_s":42,"tokens":900}"#,
        )];
        let line = spinner_line(&members, 3, 100.0, 0);
        assert!(
            strip_ansi(&line).contains("Claude")
                && strip_ansi(&line).contains("42s")
                && strip_ansi(&line).contains("Esc")
        );
        assert_eq!(spinner_line(&[], 0, 0.0, 0), "");

        let detail = msg(
            r#"{"room":{"title":"r","cwd":"/tmp"},"members":[{"agent":"claude","status":"working","elapsed_s":42}],"budget":{"steps":13,"soft_steps":12,"hard_steps":20,"tokens":5000}}"#,
        );
        let st = strip_ansi(&status_line(&detail, 2, false));
        assert!(st.contains("steps 13/12") && st.contains("2 queued"));

        assert_eq!(completions("@cl")[0].0, "@claude");
        assert_eq!(completions("/st")[0].0, "/stop");
        assert!(completions("hello").is_empty());

        let board = render_board(&msg(
            r#"{"board":{"in_progress":[{"title":"fix it","to_agent":"claude"}]}}"#,
        ));
        assert!(strip_ansi(&board).contains('◐') && strip_ansi(&board).contains("Claude"));
    }

    #[test]
    fn dedupe_duplicate_agent_bubble() {
        let msgs: Vec<Value> = [
            r#"{"author":"hermes","content":"Hello Dominic","ts":1000}"#,
            r#"{"author":"hermes","content":"Hello Dominic","ts":1005}"#,
            r#"{"author":"hermes","content":"Hello Dominic","ts":5000}"#,
            r#"{"author":"claude","content":"Hello Dominic","ts":1006}"#,
        ]
        .iter()
        .map(|j| parse(j).unwrap())
        .collect();
        assert_eq!(dedupe_messages(&msgs).len(), 3);
        let summary = board_summary(&msg(
            r#"{"board":{"pending":[{"title":"x"}],"completed":[]}}"#,
        ));
        assert!(summary.contains("pending 1"));
    }
}
