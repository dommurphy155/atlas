//! atlas-tui — Rust terminal dashboard (phase 6, rust/README.md).
//!
//! Replaces the Python/Textual TUI entry (`atlas tui`) where parity
//! holds: same panes/grouping/theme, arrows+Enter+tap navigation,
//! native harness launch (suspend, exec claude/codex/hermes, return),
//! full-screen Multi-Chat room. Data still comes from the Python
//! service layer via tui/bridge.py (LocalBackend in-process semantics
//! or AtlasClient HTTP for ATLAS_TUI_URL) — the room/chat SQLite state
//! and sanitised launch env are reused exactly, never reimplemented.
//!
//! Exit code 42 = "fall back to the Python TUI" (not a tty, bridge
//! unavailable/died before auth). `atlas tui` honours it; a missing
//! binary never reaches here at all (Python entry checks first).

mod app;
mod json;
mod room;
mod term;

use app::{App, Effect};
use json::Value;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::time::{Duration, Instant};

const FALLBACK: i32 = 42;

struct BridgeRequest {
    tag: String,
    method: String,
    args: Value,
}

struct Bridge {
    tx: Sender<BridgeRequest>,
    rx: Receiver<(String, Result<Value, String>)>,
}

fn repo_root() -> PathBuf {
    if let Ok(root) = std::env::var("ATLAS_REPO_ROOT") {
        if !root.is_empty() {
            return PathBuf::from(root);
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        // rust/bin/atlas-tui -> repo; rust/target/release/atlas-tui -> repo
        let mut dir = exe.parent().map(|p| p.to_path_buf());
        for _ in 0..4 {
            if let Some(d) = &dir {
                if d.join("tui").join("bridge.py").is_file() {
                    return d.clone();
                }
                dir = d.parent().map(|p| p.to_path_buf());
            }
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn bridge_command(repo: &PathBuf) -> Vec<String> {
    if let Ok(cmd) = std::env::var("ATLAS_TUI_BRIDGE_CMD") {
        if !cmd.trim().is_empty() {
            // test/override hook: whitespace-split argv (no shell)
            return cmd.split_whitespace().map(|s| s.to_string()).collect();
        }
    }
    let python = std::env::var("ATLAS_PYTHON").unwrap_or_else(|_| {
        let venv = repo.join(".venv").join("bin").join("python");
        if venv.is_file() {
            venv.to_string_lossy().into_owned()
        } else {
            "python3".into()
        }
    });
    vec![python, "-m".into(), "tui.bridge".into()]
}

fn spawn_bridge() -> Result<Bridge, String> {
    let repo = repo_root();
    let argv = bridge_command(&repo);
    let mut child: Child = Command::new(&argv[0])
        .args(&argv[1..])
        .current_dir(&repo)
        .env("PYTHONPATH", &repo)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("bridge spawn failed: {e}"))?;
    let mut stdin = child.stdin.take().ok_or("bridge stdin")?;
    let stdout = child.stdout.take().ok_or("bridge stdout")?;
    if let Some(stderr) = child.stderr.take() {
        std::thread::spawn(move || {
            // drain so a chatty backend cannot block on a full pipe;
            // keep the tail for ATLAS_TUI_DEBUG
            let mut reader = BufReader::new(stderr);
            let mut line = String::new();
            loop {
                line.clear();
                match reader.read_line(&mut line) {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        if std::env::var_os("ATLAS_TUI_DEBUG").is_some() {
                            eprint!("[bridge] {line}");
                        }
                    }
                }
            }
        });
    }
    let (req_tx, req_rx) = channel::<BridgeRequest>();
    let (res_tx, res_rx) = channel::<(String, Result<Value, String>)>();
    std::thread::spawn(move || {
        let mut reader = BufReader::new(stdout);
        let mut id: u64 = 0;
        while let Ok(req) = req_rx.recv() {
            id += 1;
            let payload = json::obj(vec![
                ("id", Value::Num(id as f64, id.to_string())),
                ("method", json::s(&req.method)),
                ("args", req.args),
            ]);
            let result = (|| -> Result<Value, String> {
                stdin
                    .write_all(payload.to_json().as_bytes())
                    .and_then(|_| stdin.write_all(b"\n"))
                    .and_then(|_| stdin.flush())
                    .map_err(|e| format!("bridge write: {e}"))?;
                let mut line = String::new();
                let n = reader
                    .read_line(&mut line)
                    .map_err(|e| format!("bridge read: {e}"))?;
                if n == 0 {
                    return Err("bridge closed".into());
                }
                let v = json::parse(line.trim()).map_err(|e| format!("bridge bad json: {e}"))?;
                if let Some(err) = v.get("error").and_then(|e| e.as_str()) {
                    return Err(err.to_string());
                }
                Ok(v.get("result").cloned().unwrap_or(Value::Null))
            })();
            let dead = result
                .as_ref()
                .err()
                .map(|e| e.starts_with("bridge "))
                .unwrap_or(false);
            if res_tx.send((req.tag, result)).is_err() || dead {
                break;
            }
        }
        let _ = child.kill();
    });
    Ok(Bridge {
        tx: req_tx,
        rx: res_rx,
    })
}

fn run_tui() -> i32 {
    if !term::stdin_is_tty() {
        eprintln!("atlas-tui: not a terminal — Python TUI fallback");
        return FALLBACK;
    }
    if std::env::var("TERM").map(|t| t == "dumb").unwrap_or(false) {
        eprintln!("atlas-tui: TERM=dumb — Python TUI fallback");
        return FALLBACK;
    }
    let bridge = match spawn_bridge() {
        Ok(b) => b,
        Err(e) => {
            eprintln!("atlas-tui: {e} — Python TUI fallback");
            return FALLBACK;
        }
    };
    let mut app = App::default();
    let send = |bridge: &Bridge, effects: Vec<Effect>| -> bool {
        for effect in effects {
            match effect {
                Effect::Quit => return true,
                Effect::Call { tag, method, args } => {
                    let _ = bridge.tx.send(BridgeRequest { tag, method, args });
                }
            }
        }
        false
    };
    let _ = bridge.tx.send(BridgeRequest {
        tag: "auth".into(),
        method: "auth_probe".into(),
        args: json::obj(vec![]),
    });

    let mut raw = match term::RawTerm::enter() {
        Ok(r) => r,
        Err(e) => {
            eprintln!("atlas-tui: raw mode failed ({e}) — Python TUI fallback");
            return FALLBACK;
        }
    };
    let mut screen = term::Screen::new();
    let mut parser = term::KeyParser::new();
    let mut last_size = term::winsize();
    let mut last_refresh = Instant::now();
    let mut last_tick = Instant::now();
    let mut esc_since: Option<Instant> = None;
    let mut dirty = true;
    let mut hits: Vec<app::Hit> = Vec::new();
    let mut authed = false;

    loop {
        // bridge responses
        loop {
            match bridge.rx.try_recv() {
                Ok((tag, result)) => {
                    dirty = true;
                    if tag == "auth" {
                        if let Err(e) = &result {
                            if e.starts_with("bridge ") {
                                raw.suspend();
                                eprintln!("atlas-tui: {e} — Python TUI fallback");
                                return FALLBACK;
                            }
                        }
                        authed = true;
                    }
                    if tag == "launch_spec" {
                        match result {
                            Ok(spec) => {
                                let harness = app::HARNESSES[app.harness];
                                let label = app::HARNESS_LABEL[app.harness];
                                raw.suspend();
                                let outcome = launch_native(&spec);
                                let _ = raw.resume();
                                screen.invalidate();
                                match outcome {
                                    Ok(()) => app.on_launched(
                                        true,
                                        format!(
                                            "Back from {label} — New/Resume to go again, Esc for sidebar."
                                        ),
                                    ),
                                    Err(msg) => {
                                        let argv0 = spec
                                            .get("argv")
                                            .and_then(|a| a.as_arr())
                                            .and_then(|a| a.first())
                                            .and_then(|v| v.as_str())
                                            .unwrap_or(harness);
                                        app.on_launched(
                                            false,
                                            if msg == "notfound" {
                                                format!("{argv0} not found — run: atlas setup {harness}")
                                            } else {
                                                format!("Launch failed: {msg}")
                                            },
                                        );
                                    }
                                }
                            }
                            Err(e) => {
                                let effects = app.on_response(&tag, Err(e));
                                if send(&bridge, effects) {
                                    raw.suspend();
                                    return 0;
                                }
                            }
                        }
                        continue;
                    }
                    let effects = app.on_response(&tag, result);
                    if send(&bridge, effects) {
                        raw.suspend();
                        return 0;
                    }
                }
                Err(std::sync::mpsc::TryRecvError::Empty) => break,
                Err(std::sync::mpsc::TryRecvError::Disconnected) => {
                    raw.suspend();
                    if !authed {
                        eprintln!("atlas-tui: bridge died — Python TUI fallback");
                        return FALLBACK;
                    }
                    eprintln!("atlas-tui: bridge died");
                    return 1;
                }
            }
        }

        // timers: 5s refresh, 250ms room tick (spinner + 2s room load)
        if last_refresh.elapsed() >= Duration::from_secs(5) {
            last_refresh = Instant::now();
            let effects = app.refresh_effects();
            if send(&bridge, effects) {
                raw.suspend();
                return 0;
            }
        }
        if last_tick.elapsed() >= Duration::from_millis(250) {
            last_tick = Instant::now();
            let effects = app.tick();
            if app.pane == "room" {
                dirty = true; // spinner
            }
            if send(&bridge, effects) {
                raw.suspend();
                return 0;
            }
        }

        // resize
        let size = term::winsize();
        if size != last_size {
            last_size = size;
            screen.invalidate();
            dirty = true;
        }

        if dirty {
            let frame = app.frame(size.0, size.1);
            hits = frame.hits;
            screen.flush(&frame.lines, frame.cursor);
            dirty = false;
        }

        // input (50ms poll keeps timers/spinner honest, idle = no output)
        if term::poll_stdin(50) {
            let mut buf = [0u8; 4096];
            match std::io::stdin().lock().read(&mut buf) {
                Ok(0) => {
                    raw.suspend();
                    return 0;
                }
                Ok(n) => {
                    esc_since = None;
                    for key in parser.feed(&buf[..n]) {
                        dirty = true;
                        let effects = match key {
                            term::Key::Mouse {
                                x,
                                y,
                                button,
                                press,
                            } => app.handle_mouse(x, y, button, press, &hits),
                            other => app.handle_key(other),
                        };
                        if send(&bridge, effects) {
                            raw.suspend();
                            return 0;
                        }
                    }
                    if parser.pending_esc() {
                        esc_since = Some(Instant::now());
                    }
                }
                Err(_) => {
                    raw.suspend();
                    return 0;
                }
            }
        } else if let Some(since) = esc_since {
            if since.elapsed() >= Duration::from_millis(30) {
                esc_since = None;
                for key in parser.flush_esc() {
                    dirty = true;
                    let effects = app.handle_key(key);
                    if send(&bridge, effects) {
                        raw.suspend();
                        return 0;
                    }
                }
            }
        }
    }
}

/// Suspend is done by the caller; run the native harness inheriting the
/// terminal, with the bridge-provided argv/cwd/sanitised env exactly.
fn launch_native(spec: &Value) -> Result<(), String> {
    let argv: Vec<String> = spec
        .get("argv")
        .and_then(|a| a.as_arr())
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default();
    if argv.is_empty() {
        return Err("empty launch argv".into());
    }
    let cwd = spec.get("cwd").and_then(|v| v.as_str()).unwrap_or(".");
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..]).current_dir(cwd);
    if let Some(env) = spec.get("env").and_then(|v| v.as_obj()) {
        cmd.env_clear();
        for (k, v) in env {
            if let Some(v) = v.as_str() {
                cmd.env(k, v);
            }
        }
    }
    match cmd.status() {
        Ok(_) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Err("notfound".into()),
        Err(e) => Err(e.to_string()),
    }
}

fn bench() -> i32 {
    // Startup is measured externally (process spawn); here: frame render
    // cost per pane at 140x42 + narrow room, and diff bytes (minimal
    // output). Median of 200 renders after warm-up.
    let mut app = App::demo();
    let mut report = Vec::new();
    for pane in app::PANE_ORDER {
        app.go(pane);
        let (w, h) = if pane == "room" { (80, 40) } else { (140, 42) };
        for _ in 0..20 {
            let _ = app.frame(w, h);
        }
        let mut times: Vec<f64> = Vec::new();
        let mut screen = term::Screen::new();
        let mut full_bytes = 0usize;
        let mut idle_bytes = 0usize;
        for i in 0..200 {
            let t = Instant::now();
            let frame = app.frame(w, h);
            let bytes = screen.diff(&frame.lines, frame.cursor);
            times.push(t.elapsed().as_secs_f64() * 1000.0);
            if i == 0 {
                full_bytes = bytes.len();
            }
            if i == 1 {
                idle_bytes = bytes.len();
            }
        }
        times.sort_by(|a, b| a.partial_cmp(b).unwrap());
        let median = times[times.len() / 2];
        let p95 = times[(times.len() as f64 * 0.95) as usize];
        report.push(format!(
            "{pane:<11} {w}x{h} render median {median:.3} ms p95 {p95:.3} ms  full-frame {full_bytes} B  idle-redraw {idle_bytes} B"
        ));
    }
    println!("atlas-tui bench (render+diff, demo data incl. 80 room messages)");
    for line in report {
        println!("{line}");
    }
    0
}

fn dump_frame(args: &[String]) -> i32 {
    let w: usize = args.get(1).and_then(|v| v.parse().ok()).unwrap_or(140);
    let h: usize = args.get(2).and_then(|v| v.parse().ok()).unwrap_or(42);
    let pane = args.get(3).map(|s| s.as_str()).unwrap_or("overview");
    let mut app = App::demo();
    app.go(pane);
    let frame = app.frame(w, h);
    for line in &frame.lines {
        println!("{}", term::strip_ansi(line).trim_end());
    }
    0
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match args.first().map(|s| s.as_str()) {
        Some("health") | Some("--health") | Some("--version") | Some("-V") => {
            println!("OK atlas-tui 0.1");
            0
        }
        Some("--bench") | Some("bench") => bench(),
        Some("--dump-frame") => dump_frame(&args),
        Some("--help") | Some("-h") => {
            println!(
                "atlas-tui — Atlas terminal dashboard (Rust)\n\
                 usage: atlas-tui [--bench|--dump-frame W H [pane]|health]\n\
                 env: ATLAS_REPO_ROOT, ATLAS_PYTHON, ATLAS_TUI_URL (remote),\n\
                      ATLAS_TUI_USERNAME/PASSWORD, ATLAS_TUI_BRIDGE_CMD (override)\n\
                 exit 42 = fall back to the Python TUI"
            );
            0
        }
        Some(other) => {
            eprintln!("atlas-tui: unknown argument {other} (try --help)");
            2
        }
        None => run_tui(),
    };
    std::process::exit(code);
}
