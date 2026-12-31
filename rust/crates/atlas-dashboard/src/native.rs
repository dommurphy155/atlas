// Lane C (native ops): native replacements for Python subprocess
// delegation that used to shell into the Python service layer.
//
// This module owns the process-supervision engine that mirrors
// atlas/bin/runtime_pkg (mode selection + systemd-user / systemd /
// tmux / nohup / manual start-stop-status) so proxy and local
// llama-server lifecycle no longer spawn a Python helper. It also
// owns the verified local-catalogue update (catalogue_update.py
// parity: HTTPS-only, sha256 sidecar mandatory, full schema gate,
// fail-closed) and small shared helpers (shell quoting, pid identity,
// bounded command runs, loopback HTTP) the other native lanes use.
//
// Deliberately NOT here: launchd (macOS) and Windows scheduled-task
// backends. The Rust dashboard binary is Linux-first today; on those
// hosts mode selection falls through to tmux/nohup/manual exactly as
// the candidate list allows, and that gap is reported, not hidden.
use crate::{envs, now, Cfg};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

// ---------------------------------------------------------------------------
// Small shared helpers
// ---------------------------------------------------------------------------

pub(crate) fn which(exe: &str) -> Option<PathBuf> {
    if exe.contains('/') {
        let p = PathBuf::from(exe);
        return if is_exec(&p) { Some(p) } else { None };
    }
    for dir in envs("PATH", "").split(':') {
        if dir.is_empty() {
            continue;
        }
        let cand = Path::new(dir).join(exe);
        if is_exec(&cand) {
            return Some(cand);
        }
    }
    None
}
pub(crate) fn is_exec(p: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(p)
        .map(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}
pub(crate) fn home_dir() -> String {
    envs("HOME", "/root")
}
pub(crate) fn is_root() -> bool {
    std::fs::read_to_string("/proc/self/status")
        .map(|t| {
            t.lines()
                .find(|l| l.starts_with("Uid:"))
                .map(|l| l.split_whitespace().nth(1) == Some("0"))
                .unwrap_or(false)
        })
        .unwrap_or(false)
}
/// POSIX shlex.quote parity (Python runtime_pkg.base.shlex_quote).
pub(crate) fn shlex_quote(s: &str) -> String {
    if !s.is_empty()
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c))
    {
        return s.to_string();
    }
    format!("'{}'", s.replace('\'', "'\"'\"'"))
}

pub(crate) struct CmdOut {
    pub(crate) rc: i32,
    pub(crate) out: Vec<u8>,
    pub(crate) err: Vec<u8>,
}
/// Bounded argv run (no shell), stdin from `stdin_data` when given.
pub(crate) fn run_cmd(
    argv: &[String],
    cwd: Option<&Path>,
    timeout_s: u64,
    cap: usize,
    extra_env: &[(&str, &str)],
    stdin_data: Option<&[u8]>,
) -> Result<CmdOut, String> {
    if argv.is_empty() {
        return Err("empty command".into());
    }
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .stdin(if stdin_data.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(d) = cwd {
        cmd.current_dir(d);
    }
    for (k, v) in extra_env {
        cmd.env(k, v);
    }
    let mut child = cmd.spawn().map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            format!("{} is not installed on this machine", argv[0])
        } else {
            format!("could not run {}: {e}", argv[0])
        }
    })?;
    if let Some(data) = stdin_data {
        if let Some(mut stdin) = child.stdin.take() {
            let data = data.to_vec();
            std::thread::spawn(move || {
                let _ = stdin.write_all(&data);
            });
        }
    }
    let drain = |pipe: Option<std::process::ChildStdout>, cap: usize| {
        std::thread::spawn(move || {
            let mut buf = Vec::new();
            if let Some(mut p) = pipe {
                let mut chunk = [0u8; 65536];
                loop {
                    match p.read(&mut chunk) {
                        Ok(0) | Err(_) => break,
                        Ok(n) => {
                            let room = cap.saturating_sub(buf.len());
                            if room > 0 {
                                buf.extend_from_slice(&chunk[..n.min(room)]);
                            }
                        }
                    }
                }
            }
            buf
        })
    };
    let t_out = drain(child.stdout.take(), cap);
    let err_pipe = child.stderr.take();
    let t_err = std::thread::spawn(move || {
        let mut buf = Vec::new();
        if let Some(mut p) = err_pipe {
            let mut chunk = [0u8; 65536];
            loop {
                match p.read(&mut chunk) {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        let room = 262_144usize.saturating_sub(buf.len());
                        if room > 0 {
                            buf.extend_from_slice(&chunk[..n.min(room)]);
                        }
                    }
                }
            }
        }
        buf
    });
    let deadline = Instant::now() + Duration::from_secs(timeout_s.max(1));
    let rc = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status.code().unwrap_or(1),
            Ok(None) => {
                if Instant::now() > deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!("{} timed out after {timeout_s}s", argv[0]));
                }
                std::thread::sleep(Duration::from_millis(15));
            }
            Err(e) => return Err(format!("could not wait for {}: {e}", argv[0])),
        }
    };
    Ok(CmdOut {
        rc,
        out: t_out.join().unwrap_or_default(),
        err: t_err.join().unwrap_or_default(),
    })
}

/// Loopback/plain HTTP request via curl when the URL is https, direct
/// TcpStream for http loopback. Returns (status, headers-lower, body).
/// curl is the TLS stack already used by phase2 catalogue fetch; this
/// keeps secrets out of argv by passing headers on stdin config when
/// `secret_headers` is non-empty.
pub(crate) fn http_request(
    method: &str,
    url: &str,
    headers: &[(String, String)],
    body: Option<&[u8]>,
    timeout_s: u64,
    cap: usize,
) -> Result<(u16, Vec<(String, String)>, Vec<u8>), String> {
    // Write body to a temp file so curl can send it without argv leaks.
    let tmp = if body.is_some() {
        static SEQ: std::sync::atomic::AtomicU64 =
            std::sync::atomic::AtomicU64::new(0);
        let p = std::env::temp_dir().join(format!(
            "atlas-native-{}-{}-{}.bin",
            std::process::id(),
            now(),
            SEQ.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
        ));
        std::fs::write(&p, body.unwrap()).map_err(|e| e.to_string())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(&p, std::fs::Permissions::from_mode(0o600));
        }
        Some(p)
    } else {
        None
    };
    let mut config = String::new();
    config.push_str("silent\nshow-error\n");
    config.push_str(&format!("max-time = {}\n", timeout_s.max(1)));
    config.push_str(&format!("request = \"{}\"\n", method));
    config.push_str("dump-header = \"-\"\n");
    // Never route loopback through a proxy; remote catalogue fetch in
    // Python honours env proxy, so only pin no-proxy for loopback.
    if url.contains("://127.0.0.1") || url.contains("://localhost") || url.contains("://[::1]") {
        config.push_str("noproxy = \"*\"\n");
    }
    for (k, v) in headers {
        let esc = v.replace('\\', "\\\\").replace('"', "\\\"");
        config.push_str(&format!("header = \"{}: {}\"\n", k, esc));
    }
    if let Some(p) = &tmp {
        config.push_str(&format!(
            "data-binary = \"@{}\"\n",
            p.to_string_lossy().replace('\\', "\\\\").replace('"', "\\\"")
        ));
    }
    config.push_str(&format!(
        "url = \"{}\"\n",
        url.replace('\\', "\\\\").replace('"', "\\\"")
    ));
    let argv = vec!["curl".to_string(), "-K".to_string(), "-".to_string()];
    let res = run_cmd(
        &argv,
        None,
        timeout_s + 10,
        cap + 262_144,
        &[],
        Some(config.as_bytes()),
    );
    if let Some(p) = &tmp {
        let _ = std::fs::remove_file(p);
    }
    let out = res?;
    if out.rc != 0 && out.out.is_empty() {
        return Err(format!(
            "curl exit {}: {}",
            out.rc,
            String::from_utf8_lossy(&out.err)
                .trim()
                .chars()
                .take(200)
                .collect::<String>()
        ));
    }
    // dump-header writes header block(s) then body on stdout. Take the
    // last header block (redirects / 100-continue).
    let raw = &out.out;
    let mut pos = 0usize;
    let mut status = 0u16;
    let mut hdrs: Vec<(String, String)> = Vec::new();
    loop {
        let Some(end) = find_subslice(&raw[pos..], b"\r\n\r\n") else {
            break;
        };
        let block = String::from_utf8_lossy(&raw[pos..pos + end]).into_owned();
        let mut lines = block.lines();
        let first = lines.next().unwrap_or("");
        if !first.starts_with("HTTP/") {
            break;
        }
        status = first
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse().ok())
            .unwrap_or(0);
        hdrs = lines
            .filter_map(|l| l.split_once(':'))
            .map(|(k, v)| (k.trim().to_lowercase(), v.trim().to_string()))
            .collect();
        pos += end + 4;
        if status != 100 && !(300..400).contains(&status) {
            break;
        }
        // Redirect without -L: body follows; stop here.
        break;
    }
    if status == 0 {
        return Err("no HTTP response".into());
    }
    let mut body_bytes = raw[pos..].to_vec();
    body_bytes.truncate(cap);
    Ok((status, hdrs, body_bytes))
}
pub(crate) fn find_subslice(hay: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || hay.len() < needle.len() {
        return None;
    }
    hay.windows(needle.len()).position(|w| w == needle)
}
pub(crate) fn header_get<'a>(hdrs: &'a [(String, String)], name: &str) -> Option<&'a str> {
    hdrs.iter()
        .find(|(k, _)| k == name)
        .map(|(_, v)| v.as_str())
}

// ---------------------------------------------------------------------------
// Runtime supervision (runtime_pkg parity, Linux backends)
// ---------------------------------------------------------------------------

#[derive(Clone)]
pub(crate) struct ServiceSpec {
    pub(crate) name: String,
    pub(crate) argv: Vec<String>,
    pub(crate) cwd: PathBuf,
    pub(crate) env: Vec<(String, String)>,
    pub(crate) pid_file: Option<PathBuf>,
    pub(crate) log_file: Option<PathBuf>,
    pub(crate) session_name: String,
    pub(crate) unit_name: String,
    pub(crate) identity_markers: Vec<String>,
    pub(crate) choice_file: Option<PathBuf>,
    pub(crate) manual_hint: String,
    /// .env file + key whose value is injected at start (proxy LISTEN_PORT).
    pub(crate) env_file_port: Option<(PathBuf, String)>,
}
impl ServiceSpec {
    fn resolved_env(&self) -> Vec<(String, String)> {
        let mut env = self.env.clone();
        if let Some((file, key)) = &self.env_file_port {
            if let Some(port) = env_file_port(file, key) {
                env.retain(|(k, _)| k != key);
                env.push((key.clone(), port.to_string()));
            }
        }
        env
    }
}
pub(crate) fn env_file_port(file: &Path, key: &str) -> Option<u16> {
    let text = std::fs::read_to_string(file).ok()?;
    for ln in text.lines() {
        let s = ln.trim();
        if let Some(rest) = s.strip_prefix(&format!("{key}=")) {
            let v = rest.trim();
            if let Ok(n) = v.parse::<u16>() {
                if n >= 1 {
                    return Some(n);
                }
            }
        }
    }
    None
}

pub(crate) struct RuntimeEnv {
    pub(crate) has_systemctl: bool,
    pub(crate) systemd_pid1: bool,
    pub(crate) has_user_systemd: bool,
    pub(crate) has_loginctl: bool,
    pub(crate) tmux_bin: Option<PathBuf>,
    pub(crate) has_nohup: bool,
    pub(crate) is_root: bool,
}
impl RuntimeEnv {
    fn systemd_user_usable(&self) -> bool {
        if !self.has_systemctl || !self.has_user_systemd {
            return false;
        }
        let xdg = {
            let v = envs("XDG_RUNTIME_DIR", "");
            if v.is_empty() {
                format!("/run/user/{}", uid())
            } else {
                v
            }
        };
        if self.is_root {
            Path::new(&xdg).is_dir() && self.has_loginctl
        } else {
            !xdg.is_empty() && Path::new(&xdg).is_dir()
        }
    }
}
fn uid() -> u32 {
    std::fs::read_to_string("/proc/self/status")
        .ok()
        .and_then(|t| {
            t.lines()
                .find(|l| l.starts_with("Uid:"))
                .and_then(|l| l.split_whitespace().nth(1).map(|s| s.to_string()))
        })
        .and_then(|s| s.parse().ok())
        .unwrap_or(0)
}
pub(crate) fn detect_env() -> RuntimeEnv {
    let root = is_root();
    let has_systemctl = which("systemctl").is_some();
    let systemd_pid1 = std::fs::read_to_string("/proc/1/comm")
        .map(|s| s.trim() == "systemd")
        .unwrap_or(false);
    let has_loginctl = which("loginctl").is_some();
    let mut has_user_systemd = false;
    if has_systemctl && !root {
        let xdg = {
            let v = envs("XDG_RUNTIME_DIR", "");
            if v.is_empty() {
                format!("/run/user/{}", uid())
            } else {
                v
            }
        };
        if Path::new(&xdg).is_dir() {
            if let Ok(out) = run_cmd(
                &[
                    "systemctl".into(),
                    "--user".into(),
                    "is-active".into(),
                    "atlas-proxy.service".into(),
                ],
                None,
                2,
                65536,
                &[],
                None,
            ) {
                if !String::from_utf8_lossy(&out.err).contains("Failed to connect") {
                    has_user_systemd = true;
                }
            }
        }
    }
    let tmux_bin = ["tmux", "psmux", "tmuxw", "lumux", "qscn", "wmux"]
        .iter()
        .find_map(|b| which(b));
    RuntimeEnv {
        has_systemctl,
        systemd_pid1,
        has_user_systemd,
        has_loginctl,
        tmux_bin,
        has_nohup: which("nohup").is_some(),
        is_root: root,
    }
}
fn system_systemd_allowed() -> bool {
    matches!(
        envs("ATLAS_ALLOW_SYSTEM_SYSTEMD", "").to_lowercase().as_str(),
        "1" | "true" | "yes" | "on"
    )
}
fn system_unit_installed(unit: &str) -> bool {
    let name = Path::new(unit)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| unit.to_string());
    if !Path::new("/etc/systemd/system").join(&name).is_file() {
        return false;
    }
    run_cmd(
        &["systemctl".into(), "cat".into(), name],
        None,
        5,
        262_144,
        &[],
        None,
    )
    .map(|o| o.rc == 0)
    .unwrap_or(false)
}
fn mode_usable(mode: &str, env: &RuntimeEnv, unit: &str) -> bool {
    match mode {
        "systemd" => {
            system_systemd_allowed()
                && env.has_systemctl
                && env.systemd_pid1
                && system_unit_installed(unit)
        }
        "systemd-user" => env.systemd_user_usable(),
        "tmux" => env.tmux_bin.is_some(),
        "nohup" => env.has_nohup,
        "manual" => true,
        _ => false,
    }
}
/// get_runtime parity: persisted choice if usable, else candidate order
/// systemd-user -> tmux -> nohup -> manual.
pub(crate) fn select_mode(spec: &ServiceSpec, env: &RuntimeEnv) -> String {
    if let Some(choice) = &spec.choice_file {
        if let Ok(text) = std::fs::read_to_string(choice) {
            if let Ok(v) = serde_json::from_str::<Value>(&text) {
                let mode = v["mode"].as_str().unwrap_or("");
                if mode_usable(mode, env, &spec.unit_name) {
                    return mode.to_string();
                }
            }
        }
    }
    for mode in ["systemd-user", "tmux", "nohup"] {
        if mode_usable(mode, env, &spec.unit_name) {
            return mode.to_string();
        }
    }
    "manual".into()
}
pub(crate) fn mode_label(mode: &str, env: &RuntimeEnv) -> String {
    match mode {
        "systemd" => "systemd".into(),
        "systemd-user" => "systemd --user".into(),
        "tmux" => format!(
            "tmux ({})",
            env.tmux_bin
                .as_ref()
                .and_then(|p| p.file_name())
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|| "tmux".into())
        ),
        "nohup" => "nohup (user process)".into(),
        _ => "manual (foreground)".into(),
    }
}
pub(crate) fn mode_session(mode: &str, spec: &ServiceSpec) -> String {
    match mode {
        "systemd" | "systemd-user" => spec.unit_name.clone(),
        "tmux" => spec.session_name.clone(),
        _ => spec.name.clone(),
    }
}

// pid identity (runtime_pkg.base._argv_matches_markers / pid_is_ours)
pub(crate) fn argv_matches_markers(argv: &[String], markers: &[String]) -> bool {
    if argv.is_empty() {
        return false;
    }
    let exe = Path::new(&argv[0])
        .file_name()
        .map(|s| s.to_string_lossy().to_lowercase())
        .unwrap_or_default();
    for m in markers {
        let ml = m.to_lowercase();
        if ["python", "python3", "node", "bash", "sh", "zsh", "cmd"].contains(&ml.as_str()) {
            continue;
        }
        if exe == ml || exe == format!("{ml}.exe") {
            return true;
        }
    }
    if !exe.contains("python") {
        return false;
    }
    let mut wanted: Vec<String> = Vec::new();
    for m in markers {
        wanted.push(m.clone());
        if !m.ends_with(".main") {
            wanted.push(format!("{m}.main"));
        }
    }
    for (i, tok) in argv.iter().enumerate().skip(1) {
        let low = tok.to_lowercase();
        if wanted.iter().any(|w| w.to_lowercase() == low) {
            return true;
        }
        if tok == "-m"
            && argv
                .get(i + 1)
                .map(|n| wanted.iter().any(|w| w.eq_ignore_ascii_case(n)))
                .unwrap_or(false)
        {
            return true;
        }
        if low.ends_with("/main.py") || low.ends_with("\\main.py") {
            for m in markers {
                let root = m.strip_suffix(".main").unwrap_or(m);
                if low.contains(&root.replace('.', "/"))
                    || low.contains(&root.replace('.', "\\"))
                {
                    return true;
                }
            }
        }
    }
    false
}
/// None = unknowable, Some(bool) = provable.
fn pid_identity_state(pid: i64, markers: &[String]) -> Option<bool> {
    if pid <= 0 {
        return Some(false);
    }
    let cmdline = PathBuf::from(format!("/proc/{pid}/cmdline"));
    match std::fs::read(&cmdline) {
        Ok(bytes) => {
            let argv: Vec<String> = bytes
                .split(|b| *b == 0)
                .filter(|p| !p.is_empty())
                .map(|p| String::from_utf8_lossy(p).into_owned())
                .collect();
            if argv.is_empty() {
                return None;
            }
            Some(argv_matches_markers(&argv, markers))
        }
        Err(_) => {
            if cmdline.exists() {
                None
            } else {
                // No procfs entry: fall back to ps shape.
                match run_cmd(
                    &[
                        "ps".into(),
                        "-o".into(),
                        "command=".into(),
                        "-p".into(),
                        pid.to_string(),
                    ],
                    None,
                    5,
                    65536,
                    &[],
                    None,
                ) {
                    Ok(out) if out.rc == 0 => {
                        let text = String::from_utf8_lossy(&out.out).trim().to_string();
                        if text.is_empty() {
                            Some(false)
                        } else {
                            let argv: Vec<String> =
                                text.split_whitespace().map(|s| s.to_string()).collect();
                            Some(argv_matches_markers(&argv, markers))
                        }
                    }
                    _ => None,
                }
            }
        }
    }
}
pub(crate) fn pid_is_ours(pid: i64, markers: &[String], allow_unverifiable: bool) -> bool {
    if pid <= 0 {
        return false;
    }
    // kill(pid, 0) via /proc presence + signal probe.
    let alive = Path::new(&format!("/proc/{pid}")).exists()
        || run_cmd(
            &["kill".into(), "-0".into(), pid.to_string()],
            None,
            2,
            4096,
            &[],
            None,
        )
        .map(|o| o.rc == 0)
        .unwrap_or(false);
    if !alive {
        return false;
    }
    match pid_identity_state(pid, markers) {
        None => allow_unverifiable,
        Some(v) => v,
    }
}
fn signal_pid(pid: i64, sig: &str) -> bool {
    run_cmd(
        &["kill".into(), format!("-{sig}"), pid.to_string()],
        None,
        2,
        4096,
        &[],
        None,
    )
    .map(|o| o.rc == 0)
    .unwrap_or(false)
}

fn systemctl(mode: &str, args: &[&str]) -> Option<CmdOut> {
    let mut argv: Vec<String> = vec!["systemctl".into()];
    if mode == "systemd-user" {
        argv.push("--user".into());
    }
    argv.extend(args.iter().map(|s| s.to_string()));
    run_cmd(&argv, None, 10, 262_144, &[], None).ok()
}
fn tmux_run(env: &RuntimeEnv, args: &[&str]) -> Option<CmdOut> {
    let bin = env.tmux_bin.as_ref()?.to_string_lossy().into_owned();
    let mut argv = vec![bin];
    argv.extend(args.iter().map(|s| s.to_string()));
    run_cmd(&argv, None, 5, 262_144, &[], None).ok()
}
fn nohup_pid(spec: &ServiceSpec) -> Option<i64> {
    let p = spec.pid_file.as_ref()?;
    std::fs::read_to_string(p).ok()?.trim().parse().ok()
}

pub(crate) fn runtime_status(spec: &ServiceSpec) -> (bool, String, String, String) {
    let env = detect_env();
    let mode = select_mode(spec, &env);
    let (running, msg) = status_in_mode(spec, &env, &mode);
    (
        running,
        msg,
        mode_label(&mode, &env),
        mode_session(&mode, spec),
    )
}
fn status_in_mode(spec: &ServiceSpec, env: &RuntimeEnv, mode: &str) -> (bool, String) {
    match mode {
        "systemd" | "systemd-user" => match systemctl(mode, &["is-active", &spec.unit_name]) {
            None => (
                false,
                if mode == "systemd-user" {
                    "systemctl --user unavailable".into()
                } else {
                    "systemctl unavailable".into()
                },
            ),
            Some(out) => {
                let text = String::from_utf8_lossy(&out.out).trim().to_string();
                (text == "active", text)
            }
        },
        "tmux" => match tmux_run(env, &["has-session", "-t", &spec.session_name]) {
            None => (
                false,
                format!(
                    "{} unavailable",
                    env.tmux_bin
                        .as_ref()
                        .map(|p| p.to_string_lossy().into_owned())
                        .unwrap_or_else(|| "tmux".into())
                ),
            ),
            Some(out) => (
                out.rc == 0,
                if out.rc == 0 {
                    format!("running in tmux '{}'", spec.session_name)
                } else {
                    "stopped".into()
                },
            ),
        },
        "nohup" => {
            let Some(pid) = nohup_pid(spec) else {
                return (false, "not running".into());
            };
            if !pid_is_ours(pid, &spec.identity_markers, true) {
                if let Some(p) = &spec.pid_file {
                    let _ = std::fs::remove_file(p);
                }
                return (false, "not running".into());
            }
            (true, format!("running (pid={pid})"))
        }
        _ => (
            false,
            "manual mode — no supervisor tracks the process".into(),
        ),
    }
}
fn start_in_mode(spec: &ServiceSpec, env: &RuntimeEnv, mode: &str) -> (bool, String) {
    match mode {
        "systemd" | "systemd-user" => {
            if mode == "systemd" && !system_systemd_allowed() {
                return (
                    false,
                    "system systemd not authorised: set ATLAS_ALLOW_SYSTEM_SYSTEMD=1".into(),
                );
            }
            match systemctl(mode, &["start", &spec.unit_name]) {
                Some(out) if out.rc == 0 => (true, format!("started {}", spec.unit_name)),
                Some(out) => (
                    false,
                    String::from_utf8_lossy(&out.err).trim().to_string(),
                ),
                None => (
                    false,
                    if mode == "systemd-user" {
                        "systemctl --user unavailable".into()
                    } else {
                        "systemctl not available".into()
                    },
                ),
            }
        }
        "tmux" => {
            if status_in_mode(spec, env, mode).0 {
                return (
                    true,
                    format!("already running in tmux session '{}'", spec.session_name),
                );
            }
            let log = spec
                .log_file
                .clone()
                .unwrap_or_else(|| spec.cwd.join("run.log"));
            if let Some(parent) = log.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            let mut env_pairs = spec.resolved_env();
            if !env_pairs.iter().any(|(k, _)| k == "FORCE_COLOR") {
                env_pairs.push(("FORCE_COLOR".into(), "1".into()));
            }
            if !env_pairs.iter().any(|(k, _)| k == "TERM") {
                env_pairs.push(("TERM".into(), "xterm-256color".into()));
            }
            let prefix: String = env_pairs
                .iter()
                .map(|(k, v)| format!("{k}={} ", shlex_quote(v)))
                .collect();
            let argv = spec
                .argv
                .iter()
                .map(|a| shlex_quote(a))
                .collect::<Vec<_>>()
                .join(" ");
            let cmd = format!(
                "{prefix}{argv} 2>&1 | tee -a {}",
                shlex_quote(&log.to_string_lossy())
            );
            match tmux_run(
                env,
                &[
                    "new-session",
                    "-d",
                    "-s",
                    &spec.session_name,
                    "-c",
                    &spec.cwd.to_string_lossy(),
                    "bash",
                    "-lc",
                    &cmd,
                ],
            ) {
                Some(out) if out.rc == 0 => (true, "started (tmux)".into()),
                Some(out) => (
                    false,
                    String::from_utf8_lossy(&out.err).trim().to_string(),
                ),
                None => (
                    false,
                    format!(
                        "{} failed",
                        env.tmux_bin
                            .as_ref()
                            .map(|p| p.to_string_lossy().into_owned())
                            .unwrap_or_else(|| "tmux".into())
                    ),
                ),
            }
        }
        "nohup" => {
            if status_in_mode(spec, env, mode).0 {
                return (
                    true,
                    format!("already running (pid={})", nohup_pid(spec).unwrap_or(0)),
                );
            }
            let log = spec
                .log_file
                .clone()
                .unwrap_or_else(|| spec.cwd.join("run.log"));
            if let Some(parent) = log.parent() {
                let _ = std::fs::create_dir_all(parent);
            }
            let fh = match std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(&log)
            {
                Ok(f) => f,
                Err(e) => return (false, e.to_string()),
            };
            let fh2 = match fh.try_clone() {
                Ok(f) => f,
                Err(e) => return (false, e.to_string()),
            };
            let mut cmd = Command::new(&spec.argv[0]);
            cmd.args(&spec.argv[1..])
                .current_dir(&spec.cwd)
                .stdin(Stdio::null())
                .stdout(fh)
                .stderr(fh2);
            for (k, v) in spec.resolved_env() {
                cmd.env(k, v);
            }
            #[cfg(unix)]
            {
                use std::os::unix::process::CommandExt;
                cmd.process_group(0);
            }
            match cmd.spawn() {
                Ok(child) => {
                    let pid = child.id();
                    if let Some(pf) = &spec.pid_file {
                        if let Some(parent) = pf.parent() {
                            let _ = std::fs::create_dir_all(parent);
                        }
                        let _ = std::fs::write(pf, pid.to_string());
                    }
                    // Detach: dropping Child does not kill it.
                    std::mem::forget(child);
                    (
                        true,
                        format!("started (pid={pid}, log={})", log.display()),
                    )
                }
                Err(e) => (false, e.to_string()),
            }
        }
        _ => (
            false,
            format!(
                "No persistent supervisor available on this system.\n{}",
                if spec.manual_hint.is_empty() {
                    format!(
                        "Run it manually:  cd {} && {}",
                        spec.cwd.display(),
                        spec.argv.join(" ")
                    )
                } else {
                    spec.manual_hint.clone()
                }
            ),
        ),
    }
}
fn stop_in_mode(spec: &ServiceSpec, env: &RuntimeEnv, mode: &str) -> (bool, String) {
    match mode {
        "systemd" | "systemd-user" => {
            if mode == "systemd" && !system_systemd_allowed() {
                return (
                    false,
                    "system systemd not authorised: set ATLAS_ALLOW_SYSTEM_SYSTEMD=1".into(),
                );
            }
            match systemctl(mode, &["stop", &spec.unit_name]) {
                Some(out) if out.rc == 0 => (true, format!("stopped {}", spec.unit_name)),
                Some(out) => (
                    false,
                    String::from_utf8_lossy(&out.err).trim().to_string(),
                ),
                None => (
                    false,
                    if mode == "systemd-user" {
                        "systemctl --user unavailable".into()
                    } else {
                        "systemctl not available".into()
                    },
                ),
            }
        }
        "tmux" => {
            if !status_in_mode(spec, env, mode).0 {
                return (true, "not running".into());
            }
            match tmux_run(env, &["kill-session", "-t", &spec.session_name]) {
                Some(out) if out.rc == 0 => (true, "stopped (tmux)".into()),
                Some(out) => (
                    false,
                    String::from_utf8_lossy(&out.err).trim().to_string(),
                ),
                None => (
                    false,
                    format!(
                        "{} kill failed",
                        env.tmux_bin
                            .as_ref()
                            .map(|p| p.to_string_lossy().into_owned())
                            .unwrap_or_else(|| "tmux".into())
                    ),
                ),
            }
        }
        "nohup" => {
            let Some(pid) = nohup_pid(spec) else {
                if let Some(p) = &spec.pid_file {
                    let _ = std::fs::remove_file(p);
                }
                return (true, "not running".into());
            };
            if !pid_is_ours(pid, &spec.identity_markers, false) {
                if let Some(p) = &spec.pid_file {
                    let _ = std::fs::remove_file(p);
                }
                return (
                    true,
                    format!(
                        "pidfile pid {pid} is not a live Atlas process (stale/recycled) — cleared without signalling"
                    ),
                );
            }
            signal_pid(pid, "TERM");
            for _ in 0..20 {
                if !Path::new(&format!("/proc/{pid}")).exists() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(100));
            }
            if Path::new(&format!("/proc/{pid}")).exists() {
                signal_pid(pid, "KILL");
            }
            if let Some(p) = &spec.pid_file {
                let _ = std::fs::remove_file(p);
            }
            (true, format!("stopped (pid={pid})"))
        }
        _ => (
            false,
            "No persistent supervisor — manually Ctrl-C the running process.".into(),
        ),
    }
}
/// runtime_service.action parity: start|stop|restart, restart = stop,
/// 1s, start, combined message.
pub(crate) fn runtime_action(spec: &ServiceSpec, action: &str) -> Value {
    if !["start", "stop", "restart"].contains(&action) {
        return json!({"ok": false, "message": format!("action not allowed: {action}")});
    }
    let env = detect_env();
    let mode = select_mode(spec, &env);
    let (ok, msg) = match action {
        "start" => start_in_mode(spec, &env, &mode),
        "stop" => stop_in_mode(spec, &env, &mode),
        _ => {
            let (ok1, m1) = stop_in_mode(spec, &env, &mode);
            std::thread::sleep(Duration::from_secs(1));
            let (ok2, m2) = start_in_mode(spec, &env, &mode);
            (ok1 && ok2, format!("{m1}; {m2}"))
        }
    };
    json!({"ok": ok, "message": msg})
}
/// install_runtime parity for the local llama service: try candidates,
/// health-check, persist choice. Returns (mode, ok, message).
pub(crate) fn install_service(
    spec: &ServiceSpec,
    health_url: Option<&str>,
) -> (String, bool, String) {
    let env = detect_env();
    let mut last = "no runtime candidates available".to_string();
    for mode in ["systemd-user", "tmux", "nohup"] {
        if !mode_usable(mode, &env, &spec.unit_name) {
            continue;
        }
        // systemd-user needs the unit written+enabled (install step).
        let (ok, msg) = if mode == "systemd-user" {
            install_systemd_user_unit(spec)
        } else {
            start_in_mode(spec, &env, mode)
        };
        if !ok {
            last = format!("{mode}: {msg}");
            continue;
        }
        if let Some(url) = health_url {
            let (healthy, hmsg) = check_health(url, 6.0);
            if !healthy {
                let _ = stop_in_mode(spec, &env, mode);
                last = format!("{mode}: {hmsg}");
                continue;
            }
            save_choice(spec, mode, &env);
            return (mode.into(), true, hmsg);
        }
        save_choice(spec, mode, &env);
        return (mode.into(), true, msg);
    }
    save_choice(spec, "manual", &env);
    (
        "manual".into(),
        true,
        format!("no runtime worked ({last}); persisted manual mode"),
    )
}
fn save_choice(spec: &ServiceSpec, mode: &str, env: &RuntimeEnv) {
    let Some(choice) = &spec.choice_file else {
        return;
    };
    if let Some(parent) = choice.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    let payload = json!({
        "mode": mode,
        "env": {"os": "linux", "is_root": env.is_root,
                "has_systemctl": env.has_systemctl,
                "systemd_pid1": env.systemd_pid1,
                "has_user_systemd": env.has_user_systemd,
                "has_loginctl": env.has_loginctl,
                "tmux_bin": env.tmux_bin.as_ref().map(|p| p.to_string_lossy().into_owned()),
                "has_nohup": env.has_nohup},
        "info": {"mode": mode, "label": mode_label(mode, env),
                 "session": mode_session(mode, spec), "pid": Value::Null, "extra": {}},
        "installed_at": now(),
    });
    let _ = std::fs::write(
        choice,
        serde_json::to_string_pretty(&payload).unwrap_or_default(),
    );
}
fn systemd_quote(v: &str) -> String {
    // runtime_pkg.systemd._systemd_quote
    if !v.is_empty()
        && v.chars()
            .all(|c| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c))
    {
        return v.to_string();
    }
    format!("\"{}\"", v.replace('\\', "\\\\").replace('"', "\\\""))
}
fn install_systemd_user_unit(spec: &ServiceSpec) -> (bool, String) {
    let unit_dir = PathBuf::from(home_dir()).join(".config/systemd/user");
    let unit_name = Path::new(&spec.unit_name)
        .file_name()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|| spec.unit_name.clone());
    let unit_path = unit_dir.join(&unit_name);
    let mut env_lines = String::new();
    for (k, v) in &spec.env {
        env_lines.push_str(&format!("Environment={}={}\n", k, systemd_quote(v)));
    }
    let exec_start = spec
        .argv
        .iter()
        .map(|a| systemd_quote(a))
        .collect::<Vec<_>>()
        .join(" ");
    let out_target = spec
        .log_file
        .as_ref()
        .map(|p| format!("append:{}", p.display()))
        .unwrap_or_else(|| "journal".into());
    let unit = format!(
        "[Unit]\nDescription={}\nAfter=network-online.target\n\n[Service]\nType=simple\nWorkingDirectory={}\nExecStart={}\nRestart=on-failure\nRestartSec=5\nStandardOutput={}\nStandardError={}\n{}\n[Install]\nWantedBy=default.target\n",
        spec.name,
        systemd_quote(&spec.cwd.to_string_lossy()),
        exec_start,
        out_target,
        out_target,
        env_lines
    );
    if std::fs::create_dir_all(&unit_dir).is_err() {
        return (false, "could not create systemd user unit dir".into());
    }
    if let Some(log) = &spec.log_file {
        if let Some(parent) = log.parent() {
            let _ = std::fs::create_dir_all(parent);
        }
    }
    if let Err(e) = std::fs::write(&unit_path, unit) {
        return (false, e.to_string());
    }
    for args in [
        vec!["daemon-reload"],
        vec!["enable", unit_name.as_str()],
        vec!["start", unit_name.as_str()],
    ] {
        match systemctl("systemd-user", &args) {
            Some(out) if out.rc == 0 => {}
            Some(out) => {
                return (
                    false,
                    String::from_utf8_lossy(&out.err).trim().to_string(),
                )
            }
            None => return (false, format!("systemctl --user {} failed", args[0])),
        }
    }
    (true, format!("installed and started {unit_name}"))
}
pub(crate) fn check_health(url: &str, timeout_s: f64) -> (bool, String) {
    let deadline = Instant::now() + Duration::from_secs_f64(timeout_s);
    let mut last = String::new();
    while Instant::now() < deadline {
        match http_request("GET", url, &[], None, 1, 65536) {
            Ok((status, _, _)) if (200..300).contains(&status) => {
                return (true, format!("health check passed ({url})"));
            }
            Ok((status, _, _)) => last = format!("status {status}"),
            Err(e) => last = e,
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    (
        false,
        format!(
            "health check failed: {} ({url})",
            if last.is_empty() { "no response" } else { &last }
        ),
    )
}

/// Proxy spec (proxy_service_spec parity).
pub(crate) fn proxy_spec(cfg: &Cfg, root: &Path, data: &Path, env_file: &Path) -> ServiceSpec {
    let venv_py = {
        let p = root.join(".venv/bin/python");
        if p.exists() {
            p
        } else {
            PathBuf::from("python3")
        }
    };
    let _ = cfg;
    ServiceSpec {
        name: "atlas-proxy".into(),
        argv: vec![venv_py.to_string_lossy().into_owned(), "-m".into(), "proxy.main".into()],
        cwd: root.to_path_buf(),
        env: vec![],
        pid_file: Some(data.join("run.pid")),
        log_file: Some(data.join("run.log")),
        session_name: "atlas".into(),
        unit_name: "atlas-proxy.service".into(),
        identity_markers: vec!["proxy.main".into()],
        choice_file: Some(data.join("runtime.json")),
        manual_hint: "Run the proxy manually:  cd <repo> && .venv/bin/python -m proxy.main".into(),
        env_file_port: Some((env_file.to_path_buf(), "LISTEN_PORT".into())),
    }
}

// ---------------------------------------------------------------------------
// Verified local catalogue update (catalogue_update.py parity)
// ---------------------------------------------------------------------------

fn parse_iso_days(v: &Value) -> Option<i64> {
    // Accept YYYY-MM-DD[THH:MM:SS[.fff][Z|+HH:MM]]; return epoch days.
    let s = v.as_str()?.trim();
    if s.len() < 10 {
        return None;
    }
    let (y, m, d) = (
        s.get(0..4)?.parse::<i64>().ok()?,
        s.get(5..7)?.parse::<i64>().ok()?,
        s.get(8..10)?.parse::<i64>().ok()?,
    );
    if s.as_bytes().get(4) != Some(&b'-') || s.as_bytes().get(7) != Some(&b'-') {
        return None;
    }
    if !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return None;
    }
    if s.len() > 10 {
        let rest = &s[10..];
        if !(rest.starts_with('T') || rest.starts_with(' ')) {
            return None;
        }
        // HH:MM required when a time part is present.
        let t = &rest[1..];
        if t.len() < 5 || t.as_bytes().get(2) != Some(&b':') {
            return None;
        }
        let hh: i64 = t.get(0..2)?.parse().ok()?;
        let mm: i64 = t.get(3..5)?.parse().ok()?;
        if hh > 23 || mm > 59 {
            return None;
        }
    }
    Some(days_from_civil(y, m, d))
}
pub(crate) fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}
fn is_pos_int(v: &Value) -> bool {
    v.as_i64().map(|n| n > 0).unwrap_or(false)
}
const ENTRY_FIELDS: &[&str] = &[
    "id", "display_name", "family", "params_total", "params_active",
    "architecture", "context", "licence", "min_runtime", "tool_calling",
    "coding_tier", "quants", "sources", "verified_at", "verification",
    "deprecated", "successor",
];
/// Full catalogue validation (catalogue.validate_catalogue +
/// catalogue_update.validate_catalogue(full=True) merged). Returns
/// error strings; empty = valid. Fail-closed: anything unrecognised
/// that steers downloads is an error, never a pass.
pub(crate) fn validate_local_catalogue(obj: &Value) -> Vec<String> {
    let mut errors: Vec<String> = Vec::new();
    let Some(map) = obj.as_object() else {
        return vec!["catalogue is not a JSON object".into()];
    };
    if map.get("schema_version").and_then(|v| v.as_i64()) != Some(1) {
        errors.push(format!(
            "unsupported schema_version {:?}",
            map.get("schema_version")
        ));
    }
    match map.get("catalogue_version") {
        None | Some(Value::Null) => errors.push("missing catalogue_version".into()),
        Some(Value::String(s)) if s.is_empty() => {
            errors.push("missing catalogue_version".into())
        }
        _ => {}
    }
    if parse_iso_days(map.get("generated_at").unwrap_or(&Value::Null)).is_none() {
        errors.push("missing/unparseable generated_at".into());
    }
    let entries = map
        .get("entries")
        .or_else(|| map.get("models"))
        .and_then(|v| v.as_array());
    let Some(entries) = entries else {
        errors.push("entries must be a non-empty list".into());
        return errors;
    };
    if entries.is_empty() {
        errors.push("entries must be a non-empty list".into());
        return errors;
    }
    if let (Some(models), Some(ents)) = (
        map.get("models").and_then(|v| v.as_array()),
        map.get("entries").and_then(|v| v.as_array()),
    ) {
        let ids = |a: &[Value]| {
            a.iter()
                .map(|e| e["id"].as_str().unwrap_or("").to_string())
                .collect::<Vec<_>>()
        };
        if ids(models) != ids(ents) {
            errors.push("models alias does not match entries".into());
        }
    }
    let mut seen: Vec<String> = Vec::new();
    for entry in entries {
        let Some(e) = entry.as_object() else {
            errors.push("entry is not an object".into());
            continue;
        };
        let eid = e
            .get("id")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("<missing id>")
            .to_string();
        for field in ENTRY_FIELDS {
            if !e.contains_key(*field) {
                errors.push(format!("{eid}: missing field {field}"));
            }
        }
        match e.get("id").and_then(|v| v.as_str()) {
            Some(id) if !id.is_empty() => {
                if seen.contains(&id.to_string()) {
                    errors.push(format!("{eid}: duplicate id"));
                } else {
                    seen.push(id.to_string());
                }
            }
            _ => errors.push(format!("{eid}: id must be a non-empty string")),
        }
        for field in ["display_name", "family"] {
            if e.get(field)
                .and_then(|v| v.as_str())
                .map(|s| s.is_empty())
                .unwrap_or(true)
            {
                errors.push(format!("{eid}: {field} must be a non-empty string"));
            }
        }
        let total = e.get("params_total").cloned().unwrap_or(Value::Null);
        let active = e.get("params_active").cloned().unwrap_or(Value::Null);
        if !is_pos_int(&total) {
            errors.push(format!("{eid}: params_total must be a positive int"));
        }
        if !is_pos_int(&active) {
            errors.push(format!("{eid}: params_active must be a positive int"));
        }
        if is_pos_int(&total)
            && is_pos_int(&active)
            && active.as_i64().unwrap() > total.as_i64().unwrap()
        {
            errors.push(format!("{eid}: params_active exceeds params_total"));
        }
        match e.get("architecture").and_then(|v| v.as_object()) {
            None => errors.push(format!("{eid}: architecture must be an object")),
            Some(arch) => {
                for field in ["layers", "kv_heads", "head_dim", "kv_layers"] {
                    if !is_pos_int(arch.get(field).unwrap_or(&Value::Null)) {
                        errors.push(format!(
                            "{eid}: architecture.{field} must be a positive int"
                        ));
                    }
                }
                let attn = arch.get("attn_type").and_then(|v| v.as_str()).unwrap_or("");
                if !["full", "swa", "hybrid", "mla"].contains(&attn) {
                    // Python ATTN_TYPES is the authority; unknown types
                    // are refused rather than guessed at.
                    errors.push(format!("{eid}: architecture.attn_type {attn:?} invalid"));
                }
                let swa = arch.get("swa_window").cloned().unwrap_or(Value::Null);
                if !swa.is_null() && !is_pos_int(&swa) {
                    errors.push(format!(
                        "{eid}: architecture.swa_window must be null or positive int"
                    ));
                }
                if attn == "swa" && swa.is_null() {
                    errors.push(format!("{eid}: swa attention requires swa_window"));
                }
            }
        }
        match e.get("context").and_then(|v| v.as_object()) {
            Some(ctx)
                if is_pos_int(ctx.get("native").unwrap_or(&Value::Null))
                    && is_pos_int(ctx.get("recommended").unwrap_or(&Value::Null)) =>
            {
                if ctx["recommended"].as_i64().unwrap() > ctx["native"].as_i64().unwrap() {
                    errors.push(format!("{eid}: context.recommended exceeds native"));
                }
            }
            _ => errors.push(format!(
                "{eid}: context.native/recommended must be positive ints"
            )),
        }
        match e.get("licence").and_then(|v| v.as_object()) {
            None => errors.push(format!("{eid}: licence must be an object")),
            Some(lic) => {
                if lic
                    .get("name")
                    .and_then(|v| v.as_str())
                    .map(|s| s.is_empty())
                    .unwrap_or(true)
                {
                    errors.push(format!("{eid}: licence.name missing"));
                }
                if !lic
                    .get("url")
                    .and_then(|v| v.as_str())
                    .map(|s| s.starts_with("https://"))
                    .unwrap_or(false)
                {
                    errors.push(format!("{eid}: licence.url must be an https URL"));
                }
                if !lic.get("gated").map(|v| v.is_boolean()).unwrap_or(false) {
                    errors.push(format!("{eid}: licence.gated must be a bool"));
                }
                let threshold = lic.get("commercial_threshold").cloned().unwrap_or(Value::Null);
                if !threshold.is_null() {
                    let ok = threshold
                        .as_object()
                        .map(|t| {
                            t.get("metric").and_then(|v| v.as_str())
                                == Some("annual_revenue_usd")
                                && is_pos_int(t.get("limit").unwrap_or(&Value::Null))
                                && t.get("warning_text")
                                    .and_then(|v| v.as_str())
                                    .map(|s| !s.is_empty())
                                    .unwrap_or(false)
                        })
                        .unwrap_or(false);
                    if !ok {
                        errors.push(format!(
                            "{eid}: commercial_threshold needs metric=annual_revenue_usd, positive limit and warning_text"
                        ));
                    }
                }
                let lfm = lic
                    .get("name")
                    .and_then(|v| v.as_str())
                    .map(|s| s.to_lowercase().contains("lfm"))
                    .unwrap_or(false)
                    || e.get("family")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_lowercase().starts_with("lfm"))
                        .unwrap_or(false);
                if lfm
                    && !threshold
                        .get("warning_text")
                        .and_then(|v| v.as_str())
                        .map(|s| !s.is_empty())
                        .unwrap_or(false)
                {
                    errors.push(format!(
                        "{eid}: LFM licence requires commercial_threshold with warning_text"
                    ));
                }
            }
        }
        let mr = e.get("min_runtime").cloned().unwrap_or(Value::Null);
        if !mr.is_null()
            && !mr
                .as_object()
                .map(|o| is_pos_int(o.get("llama_cpp_build").unwrap_or(&Value::Null)))
                .unwrap_or(false)
        {
            errors.push(format!(
                "{eid}: min_runtime must be null or {{llama_cpp_build: positive int}}"
            ));
        }
        let tool = e.get("tool_calling").cloned().unwrap_or(Value::Null);
        if !["native", "template", "weak", "none"]
            .contains(&tool["level"].as_str().unwrap_or(""))
        {
            errors.push(format!("{eid}: tool_calling.level invalid"));
        } else if !["verified", "measured", "estimated", "card_claim", "unverified"]
            .contains(&tool["verification"].as_str().unwrap_or(""))
        {
            errors.push(format!("{eid}: tool_calling.verification invalid"));
        }
        if !["excellent", "high", "good", "medium", "low"]
            .contains(&e.get("coding_tier").and_then(|v| v.as_str()).unwrap_or(""))
        {
            errors.push(format!("{eid}: coding_tier invalid"));
        }
        let verification = e.get("verification").cloned().unwrap_or(Value::Null);
        match verification.as_object() {
            Some(v) if !v.is_empty() => {
                for (field, label) in v {
                    if !["verified", "measured", "estimated", "card_claim", "unverified"]
                        .contains(&label.as_str().unwrap_or(""))
                    {
                        errors.push(format!("{eid}: verification.{field} label invalid"));
                    }
                }
            }
            _ => errors.push(format!("{eid}: verification must be a non-empty object")),
        }
        let verified_at = e.get("verified_at").cloned().unwrap_or(Value::Null);
        if !verified_at.is_null() && parse_iso_days(&verified_at).is_none() {
            errors.push(format!("{eid}: verified_at unparseable"));
        }
        if verification["files"].as_str() == Some("verified")
            && parse_iso_days(&verified_at).is_none()
        {
            errors.push(format!("{eid}: verified files require verified_at"));
        }
        match e.get("sources").and_then(|v| v.as_array()) {
            Some(src)
                if !src.is_empty()
                    && src.iter().all(|s| {
                        s.as_str().map(|x| x.starts_with("https://")).unwrap_or(false)
                    }) => {}
            _ => errors.push(format!("{eid}: sources must be non-empty https URLs")),
        }
        if !e.get("deprecated").map(|v| v.is_boolean()).unwrap_or(false) {
            errors.push(format!("{eid}: deprecated must be a bool"));
        }
        if let Some(succ) = e.get("successor").and_then(|v| v.as_str()) {
            if succ == eid {
                errors.push(format!("{eid}: successor must not be itself"));
            }
        }
        // Quant files: sha256+size+revision mandatory (no unverified bytes).
        match e.get("quants").and_then(|v| v.as_array()) {
            Some(quants) if !quants.is_empty() => {
            let mut seen_quants: Vec<String> = Vec::new();
            for q in quants {
                let qname = q["name"].as_str().unwrap_or("").to_string();
                if qname.is_empty() {
                    errors.push(format!("{eid}: quant missing name"));
                    continue;
                }
                if seen_quants.contains(&qname) {
                    errors.push(format!("{eid}: duplicate quant {qname}"));
                }
                seen_quants.push(qname.clone());
                if q["files"].as_array().map(|a| a.is_empty()).unwrap_or(true) {
                    errors.push(format!("{eid}/{qname}: files must be non-empty"));
                }
                let mut files: Vec<Value> = q["files"].as_array().cloned().unwrap_or_default();
                if q["mmproj"].is_object() {
                    files.push(q["mmproj"].clone());
                }
                for f in &files {
                    let hex_ok = |v: &Value, n: usize| {
                        v.as_str()
                            .map(|s| {
                                s.len() == n
                                    && s.chars().all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
                            })
                            .unwrap_or(false)
                    };
                    let ok = f.is_object()
                        && hex_ok(&f["sha256"], 64)
                        && f["size_bytes"].as_i64().map(|n| n > 0).unwrap_or(false)
                        && hex_ok(&f["revision"], 40)
                        && f["repo"].as_str().map(|s| !s.is_empty()).unwrap_or(false)
                        && f["filename"].as_str().map(|s| !s.is_empty()).unwrap_or(false);
                    if !ok {
                        errors.push(format!(
                            "{eid}: quant file without sha256/size_bytes/revision refused"
                        ));
                    }
                }
            }
            }
            _ => errors.push(format!("{eid}: quants must be a non-empty list")),
        }
    }
    errors
}
fn url_allowed(url: &str) -> bool {
    if let Some(rest) = url.strip_prefix("https://") {
        return !rest.split('/').next().unwrap_or("").is_empty();
    }
    if let Some(rest) = url.strip_prefix("http://") {
        let host = rest
            .split('/')
            .next()
            .unwrap_or("")
            .rsplit('@')
            .next()
            .unwrap_or("");
        let host = host
            .strip_prefix('[')
            .and_then(|h| h.split(']').next())
            .unwrap_or_else(|| host.split(':').next().unwrap_or(""));
        return ["127.0.0.1", "localhost", "::1"].contains(&host);
    }
    false
}
fn version_key(v: &Value) -> Vec<(i64, String)> {
    let s = match v {
        Value::String(s) => s.clone(),
        other => other.to_string(),
    };
    s.replace('-', ".")
        .split('.')
        .map(|p| {
            if !p.is_empty() && p.chars().all(|c| c.is_ascii_digit()) {
                (p.parse::<i64>().unwrap_or(0), String::new())
            } else {
                (0, p.to_string())
            }
        })
        .collect()
}
fn catalogue_result(
    catalogue: Option<&Value>,
    source: &str,
    status: &str,
    error: Option<&str>,
    etag: Option<&str>,
    extra_warnings: &[String],
) -> Value {
    let generated = catalogue
        .and_then(|c| parse_iso_days(&c["generated_at"]));
    let (stale, age_days, warning) = match generated {
        None => (
            true,
            Value::Null,
            Some("catalogue generated_at unknown; treat as stale".to_string()),
        ),
        Some(days) => {
            let age = now() / 86400 - days;
            (
                age > 90,
                json!(age),
                if age > 90 {
                    Some(format!(
                        "catalogue is {age} days old (>90); model families churn quarterly, refresh advised"
                    ))
                } else {
                    None
                },
            )
        }
    };
    let mut warnings: Vec<String> = Vec::new();
    if let Some(w) = warning {
        warnings.push(w);
    }
    warnings.extend(extra_warnings.iter().cloned());
    json!({
        "source": source, "status": status,
        "catalogue_version": catalogue.map(|c| c["catalogue_version"].clone()).unwrap_or(Value::Null),
        "generated_at": catalogue.map(|c| c["generated_at"].clone()).unwrap_or(Value::Null),
        "stale": stale, "age_days": age_days, "warnings": warnings,
        "etag": etag, "error": error,
    })
}
/// fetch_catalogue_update parity (force=true as the dashboard calls it).
/// `shipped` is the shipped catalogue.json path. View excludes the
/// catalogue body, matching local_discovery_service.catalogue_update.
pub(crate) fn catalogue_update_native(url: &str, data: &Path, shipped_path: &Path) -> Value {
    let cache_root = data.join("local_data");
    let cache_file = cache_root.join("catalogue_cache.json");
    let meta_file = cache_root.join("catalogue_cache_meta.json");
    let shipped: Option<Value> = std::fs::read_to_string(shipped_path)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| validate_local_catalogue(v).is_empty());
    let cached: Option<Value> = std::fs::read_to_string(&cache_file)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .filter(|v| validate_local_catalogue(v).is_empty());
    let meta: Value = std::fs::read_to_string(&meta_file)
        .ok()
        .and_then(|t| serde_json::from_str::<Value>(&t).ok())
        .unwrap_or(json!({}));
    let fallback = |status: &str, error: &str| -> Value {
        if status == "network_error" {
            if let Some(c) = &cached {
                return catalogue_result(
                    Some(c),
                    "cache",
                    status,
                    Some(error),
                    meta["etag"].as_str(),
                    &[],
                );
            }
        }
        if let Some(s) = &shipped {
            return catalogue_result(Some(s), "shipped", status, Some(error), None, &[]);
        }
        catalogue_result(None, "none", "unavailable", Some(error), None, &[])
    };
    if !url_allowed(url) {
        return fallback(
            "rejected_schema",
            &format!("catalogue URL must be HTTPS (loopback HTTP only): {url}"),
        );
    }
    let checksum_url = format!("{url}.sha256");
    if !url_allowed(&checksum_url) {
        return fallback(
            "rejected_checksum",
            &format!("checksum URL must be HTTPS (loopback HTTP only): {checksum_url}"),
        );
    }
    let mut headers = vec![
        ("Accept".to_string(), "application/json".to_string()),
        ("User-Agent".to_string(), "atlas-catalogue".to_string()),
    ];
    if cached.is_some() {
        if let Some(etag) = meta["etag"].as_str() {
            headers.push(("If-None-Match".to_string(), etag.to_string()));
        }
    }
    let (status, resp_headers, raw) =
        match http_request("GET", url, &headers, None, 20, 16 * 1024 * 1024 + 1) {
            Ok(v) => v,
            Err(e) => return fallback("network_error", &e),
        };
    if raw.len() > 16 * 1024 * 1024 {
        return fallback("rejected_schema", "remote catalogue exceeds 16MiB cap");
    }
    if status == 304 && cached.is_some() {
        let mut m = meta.clone();
        m["fetched_at_epoch"] = json!(now());
        let _ = write_json_atomic(&meta_file, &m);
        return catalogue_result(
            cached.as_ref(),
            "cache",
            "not_modified",
            None,
            meta["etag"].as_str(),
            &[],
        );
    }
    if status != 200 {
        return fallback("network_error", &format!("catalogue fetch HTTP {status}"));
    }
    let (c_status, _, c_raw) = match http_request(
        "GET",
        &checksum_url,
        &[
            ("Accept".to_string(), "text/plain".to_string()),
            ("User-Agent".to_string(), "atlas-catalogue".to_string()),
        ],
        None,
        20,
        65536,
    ) {
        Ok(v) => v,
        Err(e) => {
            return fallback(
                "rejected_checksum",
                &format!("checksum sidecar unreachable: {e}"),
            )
        }
    };
    if c_status != 200 {
        return fallback(
            "rejected_checksum",
            &format!("checksum sidecar HTTP {c_status}; refusing unverified catalogue"),
        );
    }
    let expected = String::from_utf8_lossy(&c_raw)
        .split_whitespace()
        .next()
        .unwrap_or("")
        .to_lowercase();
    let actual = hex(&Sha256::digest(&raw));
    if expected.len() != 64 || expected != actual {
        return fallback(
            "rejected_checksum",
            "sha256 mismatch: remote catalogue discarded (fail-closed)",
        );
    }
    let remote: Value = match serde_json::from_slice(&raw) {
        Ok(v) => v,
        Err(e) => {
            return fallback(
                "rejected_schema",
                &format!("remote catalogue not JSON: {e}"),
            )
        }
    };
    let errors = validate_local_catalogue(&remote);
    if !errors.is_empty() {
        return fallback(
            "rejected_schema",
            &format!(
                "remote catalogue invalid: {}",
                errors[..errors.len().min(5)].join("; ")
            ),
        );
    }
    if let Some(s) = &shipped {
        if version_key(&remote["catalogue_version"]) < version_key(&s["catalogue_version"]) {
            return catalogue_result(
                Some(s),
                "shipped",
                "kept_shipped_newer",
                None,
                None,
                &["remote catalogue older than shipped; keeping shipped".to_string()],
            );
        }
    }
    let etag = header_get(&resp_headers, "etag").map(|s| s.to_string());
    let _ = std::fs::create_dir_all(&cache_root);
    let tmp = cache_root.join("catalogue_cache.json.tmp");
    if std::fs::write(&tmp, &raw).is_ok() {
        let _ = std::fs::rename(&tmp, &cache_file);
    }
    let stamp = {
        let t = now();
        let days = t.div_euclid(86400);
        let secs = t.rem_euclid(86400);
        let (y, m, d) = civil_from_days(days);
        format!(
            "{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}Z",
            secs / 3600,
            (secs % 3600) / 60,
            secs % 60
        )
    };
    let _ = write_json_atomic(
        &meta_file,
        &json!({"etag": etag, "fetched_at_epoch": now(), "fetched_at": stamp,
                "sha256": actual, "url": url,
                "catalogue_version": remote["catalogue_version"]}),
    );
    catalogue_result(Some(&remote), "remote", "updated", None, etag.as_deref(), &[])
}
pub(crate) fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719468;
    let era = if z >= 0 { z } else { z - 146096 } / 146097;
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}
pub(crate) fn write_json_atomic(path: &Path, v: &Value) -> std::io::Result<()> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let tmp = path.with_extension("json.tmp");
    std::fs::write(
        &tmp,
        format!("{}\n", serde_json::to_string_pretty(v).unwrap_or_default()),
    )?;
    std::fs::rename(&tmp, path)
}
pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn shlex_quote_parity() {
        assert_eq!(shlex_quote("abc-1.2/x"), "abc-1.2/x");
        assert_eq!(shlex_quote("a b"), "'a b'");
        assert_eq!(shlex_quote("a'b"), "'a'\"'\"'b'");
        assert_eq!(shlex_quote(""), "''");
    }
    #[test]
    fn pid_identity_markers() {
        let markers = vec!["proxy.main".to_string()];
        assert!(argv_matches_markers(
            &["/x/.venv/bin/python".into(), "-m".into(), "proxy.main".into()],
            &markers
        ));
        assert!(!argv_matches_markers(
            &["/x/.venv/bin/python".into(), "-m".into(), "myproxy.main".into()],
            &markers
        ));
        assert!(!argv_matches_markers(
            &["/bin/bash".into(), "-c".into(), "proxy.main".into()],
            &markers
        ));
        let llama = vec!["llama-server".to_string()];
        assert!(argv_matches_markers(
            &["/opt/llama-server".into(), "--port".into(), "1".into()],
            &llama
        ));
    }
    #[test]
    fn catalogue_url_gate() {
        assert!(url_allowed("https://example.com/cat.json"));
        assert!(url_allowed("http://127.0.0.1:9/cat.json"));
        assert!(!url_allowed("http://example.com/cat.json"));
        assert!(!url_allowed("file:///etc/passwd"));
    }
    #[test]
    fn catalogue_validation_fail_closed() {
        let bad = json!({"schema_version": 1, "catalogue_version": "2",
            "generated_at": "2026-01-01", "models": [{"id": "x"}]});
        assert!(!validate_local_catalogue(&bad).is_empty());
        let unverified = json!({"schema_version": 1, "catalogue_version": "2",
            "generated_at": "2026-01-01", "entries": [{
                "id": "m", "display_name": "M", "family": "f",
                "params_total": 10, "params_active": 10,
                "architecture": {"layers": 1, "kv_heads": 1, "head_dim": 1,
                                 "kv_layers": 1, "attn_type": "full"},
                "context": {"native": 100, "recommended": 50},
                "licence": {"name": "MIT", "url": "https://x", "gated": false},
                "quants": [{"name": "Q4", "files": [{"repo": "r", "filename": "f.gguf", "sha256": "", "size_bytes": 1,
                                        "revision": "r"}]}]}]});
        assert!(validate_local_catalogue(&unverified)
            .iter()
            .any(|e| e.contains("sha256")));
    }
    #[test]
    fn manual_runtime_messages() {
        let spec = ServiceSpec {
            name: "x".into(),
            argv: vec!["/bin/true".into()],
            cwd: PathBuf::from("/tmp"),
            env: vec![],
            pid_file: None,
            log_file: None,
            session_name: "x".into(),
            unit_name: "x.service".into(),
            identity_markers: vec!["true".into()],
            choice_file: None,
            manual_hint: "run it".into(),
            env_file_port: None,
        };
        let env = detect_env();
        let (ok, msg) = start_in_mode(&spec, &env, "manual");
        assert!(!ok && msg.contains("run it"));
        assert_eq!(
            runtime_action(&spec, "bogus")["message"],
            "action not allowed: bogus"
        );
    }
}
