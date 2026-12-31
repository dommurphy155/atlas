//! atlas-proxy-sse — shadow analyzer protocol over stdin/stdout.
//!
//!   HEALTH\n                      -> OK atlas-proxy-sse 0.1\n
//!   ANALYZE <n_chunks>\n          -> FRAME ... lines, SUMMARY ...,
//!     then per chunk:               OUTPUT <base64 of all input bytes>,
//!     <len>\n<len raw bytes>        END
//!
//! OUTPUT exists only so the Python client can prove byte identity.
//! The client never serves it; Python bytes are always served in
//! shadow mode. Input is capped; anything over the cap is an error
//! and the client falls back to Python.

use std::io::{self, BufRead, Read, Write};

use atlas_proxy_sse::{analyze_chunks, base64_encode};

const MAX_TOTAL_BYTES: usize = 16 * 1024 * 1024;
const MAX_CHUNKS: usize = 1_000_000;

fn b64(data: &[u8]) -> String {
    if data.is_empty() {
        "-".to_string()
    } else {
        base64_encode(data)
    }
}

fn opt(value: Option<i64>) -> String {
    value
        .map(|v| v.to_string())
        .unwrap_or_else(|| "-".to_string())
}

fn run() -> Result<(), String> {
    let stdin = io::stdin();
    let mut reader = io::BufReader::new(stdin.lock());
    let mut header = String::new();
    reader
        .read_line(&mut header)
        .map_err(|e| format!("read header: {e}"))?;
    let header = header.trim_end_matches(['\r', '\n']);
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());
    if header == "HEALTH" {
        writeln!(out, "OK atlas-proxy-sse 0.1").map_err(|e| e.to_string())?;
        out.flush().map_err(|e| e.to_string())?;
        return Ok(());
    }
    let n_chunks: usize = header
        .strip_prefix("ANALYZE ")
        .and_then(|rest| rest.trim().parse().ok())
        .ok_or_else(|| "expected HEALTH or ANALYZE <n_chunks>".to_string())?;
    if n_chunks > MAX_CHUNKS {
        return Err("too many chunks".to_string());
    }
    let mut chunks: Vec<Vec<u8>> = Vec::with_capacity(n_chunks);
    let mut total = 0usize;
    for _ in 0..n_chunks {
        let mut len_line = String::new();
        reader
            .read_line(&mut len_line)
            .map_err(|e| format!("read chunk length: {e}"))?;
        let len: usize = len_line
            .trim()
            .parse()
            .map_err(|_| "bad chunk length".to_string())?;
        total = total.checked_add(len).ok_or("input too large")?;
        if total > MAX_TOTAL_BYTES {
            return Err("input too large".to_string());
        }
        let mut chunk = vec![0u8; len];
        reader
            .read_exact(&mut chunk)
            .map_err(|e| format!("read chunk: {e}"))?;
        chunks.push(chunk);
    }
    let analysis = analyze_chunks(&chunks);
    for (index, frame) in analysis.frames.iter().enumerate() {
        writeln!(
            out,
            "FRAME {} {} {} {} {} {} {} {} {} {} {} {} {} {} {} {}",
            index,
            frame.route,
            u8::from(frame.partial),
            b64(frame.error_kind.as_bytes()),
            frame.error_status,
            u8::from(frame.content),
            u8::from(frame.done),
            u8::from(frame.message_stop),
            u8::from(frame.malformed),
            frame.estimated_tokens,
            opt(frame.usage.0),
            opt(frame.usage.1),
            opt(frame.usage.2),
            b64(frame.provider.as_bytes()),
            b64(frame.model.as_bytes()),
            b64(frame.finish_reason.as_bytes()),
        )
        .map_err(|e| e.to_string())?;
        writeln!(out, "BYTES {} {}", index, b64(&frame.bytes)).map_err(|e| e.to_string())?;
    }
    let usage = analysis.last_usage();
    writeln!(
        out,
        "SUMMARY frames={} content={} errors={} done={} estimated_tokens={} prompt={} completion={} total={} input_len={}",
        analysis.frames.len(),
        analysis.content_frames(),
        analysis.error_frames(),
        analysis.done_frames(),
        analysis.estimated_tokens(),
        opt(usage.0),
        opt(usage.1),
        opt(usage.2),
        analysis.input.len(),
    )
    .map_err(|e| e.to_string())?;
    writeln!(out, "OUTPUT {}", b64(&analysis.input)).map_err(|e| e.to_string())?;
    writeln!(out, "END").map_err(|e| e.to_string())?;
    out.flush().map_err(|e| e.to_string())?;
    Ok(())
}

fn main() {
    if let Err(message) = run() {
        eprintln!("ERR {message}");
        std::process::exit(1);
    }
}
