// Phase 6: frontend WASM kernel candidates, measured only (PLAN.md).
// routes() stays empty: nothing here is served, shipped to the browser, or
// wired into React. The kernels below are pure std, no dependencies, so the
// same source could compile to wasm32-unknown-unknown if a kernel ever
// clears the ship rule (beats JS by 5ms+ on a realistic payload, under
// 50KB brotli, lazy loaded, JS fallback). Verdicts and numbers:
// docs/rust-dashboard/PHASE6-WASM.md. Do not add routes here.
use crate::*;
pub(crate) fn routes() -> Router<App> { Router::new() }

// BENCH-KERNELS-BEGIN
// Pure-std kernels benched natively against Node JS equivalents because no
// wasm32 target is installed on the VPS (see PHASE6-WASM.md). Each returns
// counts/checksums so bench harnesses can verify equivalent work and the
// optimiser cannot delete the computation.

fn fnv(mut h: u64, bytes: &[u8]) -> u64 {
    for &b in bytes { h ^= b as u64; h = h.wrapping_mul(0x100000001b3); }
    h
}

/// Markdown scan mirroring dashboard/web/src/pages/chat/Markdown.tsx block
/// classification (fence/heading/table/quote/list/paragraph) plus inline
/// marker counting (**bold**, `code`, ~~strike~~, *em*, [label](url)).
/// Emits an escaped HTML-ish string length + checksum instead of React
/// nodes: a WASM kernel would still have to hand markup/text back across
/// the boundary for DOM insertion, so this is the most favourable shape.
pub(crate) fn markdown_kernel(src: &str) -> (usize, usize, u64) {
    let mut out = String::with_capacity(src.len() + src.len() / 4);
    let mut blocks = 0usize;
    let mut in_fence = false;
    for line in src.lines() {
        let t = line.trim_start();
        if t.starts_with("```") || t.starts_with("~~~") {
            in_fence = !in_fence;
            blocks += 1;
            out.push_str(if in_fence { "<pre><code>" } else { "</code></pre>" });
            continue;
        }
        if in_fence { escape_into(&mut out, line); out.push('\n'); continue; }
        if t.is_empty() { continue; }
        blocks += 1;
        if t.starts_with('#') {
            out.push_str("<div>");
            inline_into(&mut out, t.trim_start_matches('#').trim_start());
            out.push_str("</div>");
        } else if t.starts_with('>') {
            out.push_str("<blockquote>");
            inline_into(&mut out, t.trim_start_matches('>').trim_start());
            out.push_str("</blockquote>");
        } else if t.starts_with("- ") || t.starts_with("* ") || t.starts_with("+ ") {
            out.push_str("<li>");
            inline_into(&mut out, &t[2..]);
            out.push_str("</li>");
        } else if t.contains('|') {
            out.push_str("<tr>");
            for cell in t.split('|') {
                out.push_str("<td>");
                inline_into(&mut out, cell.trim());
                out.push_str("</td>");
            }
            out.push_str("</tr>");
        } else {
            out.push_str("<p>");
            inline_into(&mut out, line);
            out.push_str("</p>");
        }
    }
    if in_fence { out.push_str("</code></pre>"); }
    (out.len(), blocks, fnv(0xcbf29ce484222325, out.as_bytes()))
}

fn escape_into(out: &mut String, s: &str) {
    for c in s.chars() {
        match c {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            _ => out.push(c),
        }
    }
}

fn inline_into(out: &mut String, s: &str) {
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() {
        let (open, close, adv): (&str, &str, usize) = if s[i..].starts_with("**") {
            ("<strong>", "</strong>", 2)
        } else if s[i..].starts_with("~~") {
            ("<s>", "</s>", 2)
        } else if b[i] == b'`' {
            ("<code>", "</code>", 1)
        } else if b[i] == b'*' || b[i] == b'_' {
            ("<em>", "</em>", 1)
        } else {
            // Copy one UTF-8 char, escaped.
            let ch_len = s[i..].chars().next().map(|c| c.len_utf8()).unwrap_or(1);
            escape_into(out, &s[i..i + ch_len]);
            i += ch_len;
            continue;
        };
        // Find the closing marker; unclosed markers degrade to literal text,
        // matching Markdown.tsx behaviour.
        let marker = &s[i..i + adv];
        match s[i + adv..].find(marker) {
            Some(rel) if rel > 0 => {
                out.push_str(open);
                escape_into(out, &s[i + adv..i + adv + rel]);
                out.push_str(close);
                i += adv + rel + adv;
            }
            _ => { escape_into(out, marker); i += adv; }
        }
    }
}

/// Line diff, same contract as dashboard/web/src/pages/chat/diff.ts
/// lineDiff: LCS, sides over 600 lines fall back to del-all/add-all.
/// Returns (ctx, del, add, checksum of emitted lines in order).
/// Flat DP table (one allocation) vs the JS array-of-arrays.
pub(crate) fn diff_kernel(old: &str, new: &str) -> (usize, usize, usize, u64) {
    let a: Vec<&str> = split_lines(old);
    let b: Vec<&str> = split_lines(new);
    let mut h = 0xcbf29ce484222325u64;
    if a.len() > 600 || b.len() > 600 {
        for l in &a { h = fnv(h, b"-"); h = fnv(h, l.as_bytes()); }
        for l in &b { h = fnv(h, b"+"); h = fnv(h, l.as_bytes()); }
        return (0, a.len(), b.len(), h);
    }
    let (n, m) = (a.len(), b.len());
    let mut dp = vec![0u32; (n + 1) * (m + 1)];
    for i in (0..n).rev() {
        for j in (0..m).rev() {
            dp[i * (m + 1) + j] = if a[i] == b[j] {
                dp[(i + 1) * (m + 1) + j + 1] + 1
            } else {
                dp[(i + 1) * (m + 1) + j].max(dp[i * (m + 1) + j + 1])
            };
        }
    }
    let (mut ctx, mut del, mut add) = (0usize, 0usize, 0usize);
    let (mut i, mut j) = (0usize, 0usize);
    while i < n && j < m {
        if a[i] == b[j] {
            ctx += 1; h = fnv(h, b" "); h = fnv(h, a[i].as_bytes()); i += 1; j += 1;
        } else if dp[(i + 1) * (m + 1) + j] >= dp[i * (m + 1) + j + 1] {
            del += 1; h = fnv(h, b"-"); h = fnv(h, a[i].as_bytes()); i += 1;
        } else {
            add += 1; h = fnv(h, b"+"); h = fnv(h, b[j].as_bytes()); j += 1;
        }
    }
    while i < n { del += 1; h = fnv(h, b"-"); h = fnv(h, a[i].as_bytes()); i += 1; }
    while j < m { add += 1; h = fnv(h, b"+"); h = fnv(h, b[j].as_bytes()); j += 1; }
    (ctx, del, add, h)
}

fn split_lines(s: &str) -> Vec<&str> {
    if s.is_empty() { return Vec::new(); }
    let mut v: Vec<&str> = s.split('\n').collect();
    if v.last() == Some(&"") { v.pop(); }
    v
}

/// Client search: ASCII case-insensitive substring over a pre-joined index
/// (items separated by '\n'), returning matching item indexes. Mirrors the
/// toLowerCase().includes() filters in SessionSidebar/ModelDropdown.
/// A WASM version only makes sense with the index uploaded once and kept
/// resident; copying every title across the boundary per keystroke would
/// cost more than the scan saves. Non-ASCII falls back to JS in a real
/// integration (titles can contain unicode; JS toLowerCase is unicode).
pub(crate) fn search_kernel(index: &str, query: &str) -> (usize, u64) {
    if query.is_empty() { return (0, 0); }
    let q = query.as_bytes();
    let mut hits = 0usize;
    let mut h = 0xcbf29ce484222325u64;
    for (idx, item) in index.split('\n').enumerate() {
        if contains_ascii_ci(item.as_bytes(), q) {
            hits += 1;
            h = fnv(h, &(idx as u64).to_le_bytes());
        }
    }
    (hits, h)
}

fn contains_ascii_ci(hay: &[u8], needle: &[u8]) -> bool {
    if needle.len() > hay.len() { return false; }
    hay.windows(needle.len()).any(|w| w.eq_ignore_ascii_case(needle))
}

/// WebSocket frame pre-scan: extract "type" and "seq" and validate brace /
/// string balance without materialising an object. This is deliberately
/// NOT a JSON parser: the UI needs the full parsed frame (text, tool
/// output, approvals), so JSON.parse in JS still has to run. Benched to
/// show even a favourable partial scan does not clear the ship rule.
pub(crate) fn frame_kernel(frame: &str) -> (usize, i64, u64) {
    let b = frame.as_bytes();
    let mut depth = 0i64;
    let mut in_str = false;
    let mut esc = false;
    let mut h = 0xcbf29ce484222325u64;
    for &c in b {
        h ^= c as u64; h = h.wrapping_mul(0x100000001b3);
        if in_str {
            if esc { esc = false; }
            else if c == b'\\' { esc = true; }
            else if c == b'"' { in_str = false; }
        } else {
            match c {
                b'"' => in_str = true,
                b'{' | b'[' => depth += 1,
                b'}' | b']' => depth -= 1,
                _ => {}
            }
        }
    }
    let ty_len = extract_str_field(frame, "\"type\":\"").map(|s| s.len()).unwrap_or(0);
    let seq = extract_int_field(frame, "\"seq\":").unwrap_or(-1);
    (ty_len, if depth == 0 && !in_str { seq } else { -2 }, h)
}

fn extract_str_field<'a>(s: &'a str, key: &str) -> Option<&'a str> {
    let start = s.find(key)? + key.len();
    let end = s[start..].find('"')? + start;
    Some(&s[start..end])
}

fn extract_int_field(s: &str, key: &str) -> Option<i64> {
    let start = s.find(key)? + key.len();
    let digits: String = s[start..].chars().take_while(|c| c.is_ascii_digit() || *c == '-').collect();
    digits.parse().ok()
}
// BENCH-KERNELS-END

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn kernels_sane() {
        let (len, blocks, _) = markdown_kernel("# Hi\n\nSome **bold** and `code`.\n\n- one\n- two\n");
        assert!(len > 0 && blocks >= 4);
        assert_eq!(diff_kernel("a\nb\nc\n", "a\nx\nc\n").0, 2);
        assert_eq!(search_kernel("Atlas chat\nnemotron test\nOther", "NEMOTRON").0, 1);
        assert_eq!(frame_kernel(r#"{"type":"reply","seq":42,"text":"hi"}"#).1, 42);
    }
}
