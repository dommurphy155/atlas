// Room dispatcher (lane B): the Rust port of services/room/{dispatcher,
// adapters,service,safeguards,checkpoints,live}.py that phase5 stubbed as
// "dispatch unavailable". One sequential floor per room; Hermes is a
// privileged client, never the operator: routing, chain budgets, task
// state, approvals, checkpoints and persistence are deterministic code
// here, and agents only ever wake each other through dispatches issued
// here (Hermes via the validated atlas_delegate tool, workers via
// dispatcher review/fix/return-to-lead re-queues).
//
// Transports, matching the Python defaults:
// * Hermes: Atlas proxy chat-completions stream with atlas_delegate as
//   the ONLY tool (service.HermesApiAdapter). The ACP transport
//   (ATLAS_ROOM_HERMES_TRANSPORT=acp) is NOT ported; the API transport
//   is used regardless, which is the Python default.
// * Claude: stream-json CLI in the room cwd, permission-mode default +
//   stdio can_use_tool so every tool call is policy-checked here
//   (adapters.ClaudeRoomAdapter), role prompt on the system channel.
// * Codex: app-server JSON-RPC in a read-only snapshot copy of the room
//   tree, read-only sandbox, every escalation ask auto-denied + logged
//   (adapters.CodexRoomAdapter).
// Argv/env/event parsing reuse phase3's chat runtime (turn_argv,
// child_env, parse_claude, parse_codex) so harness quirks live in one
// place. Processes are spawned per activation and resumed via the
// persisted member ref (chat_session_id), like phase3 chat turns.
//
// Deliberate deviations from Python, all surfaced:
// * stop/stop-all interrupt + cancel queued work but do not leave a
//   permanent kill switch engaged (Python engages hard kill with no
//   route to clear it, bricking the room until restart). A fresh human
//   message re-arms the agent. Freeze semantics still apply while a
//   stop is landing.
// * Rollback approval actually executes (pre-rollback checkpoint,
//   tree restore, verify) instead of 404ing for want of a live future.
// * Checkpoints are captured before/after Claude write activations;
//   Python's checkpoints.py was never wired into the service flow.
// * Member permission_modes are stored but, as in Python, do not relax
//   room policy; hard denies cannot be overridden by any mode.
use crate::phase3::{child_env, claude_user_record, codex_approval_result, parse_claude, parse_codex, turn_argv, Ev, Turn};
use crate::phase5::{append_room_message_meta, approvals_of, checkpoints_of, hex_id, members_of, room_schema, set_member_status, task_dict};
use crate::{conn, envs, hash_token, now, rows_json, uid, Cfg};
use rusqlite::params;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet, VecDeque};
use std::io::{Read, Write};
use std::path::{Component, Path as FsPath, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

pub(crate) const AGENTS: [&str; 3] = ["hermes", "claude", "codex"];
const TASK_TYPES: [&str; 4] = ["implement", "review", "investigate", "fix"];
const MAX_DELEGATIONS_PER_ACTIVATION: usize = 2;
const MAX_MALFORMED_PER_CHAIN: i64 = 3;
const APPROVAL_TIMEOUT_S: u64 = 240;
const INTERRUPT_GRACE_S: u64 = 10;

fn wall_clock_s(agent: &str) -> u64 {
    // Env override exists for tests/ops; defaults are DispatcherConfig's.
    if let Ok(v) = std::env::var("ATLAS_ROOM_WALL_CLOCK_S") {
        if let Ok(n) = v.parse::<u64>() {
            if n > 0 {
                return n;
            }
        }
    }
    match agent {
        "hermes" => 120,
        "claude" => 900,
        _ => 300,
    }
}
fn harness_turn_cap(agent: &str, task: Option<&Value>) -> i64 {
    if let Some(n) = task
        .and_then(|t| t.get("envelope"))
        .and_then(|e| e.get("budget"))
        .and_then(|b| b.get("max_harness_turns"))
        .and_then(|v| v.as_i64())
    {
        return n;
    }
    match agent {
        "hermes" => 10,
        "claude" => 25,
        _ => 15,
    }
}
fn role_prompt(agent: &str) -> &'static str {
    match agent {
        "hermes" => "You are Hermes, the orchestrator in an Atlas multi-agent room. Analytical, conversational, tech-lead voice: frame the problem, state the plan plainly, report outcomes and options, ask Dominic only when a decision is genuinely his.\nYou plan, delegate, coordinate and report. You do NOT write code in the room and you have no edit/terminal access here: attempts are auto-denied. Delegate ONLY via the atlas_delegate tool call with typed arguments (objective, scope_files, acceptance_criteria, output_format, budget). Prose never dispatches work; fenced JSON in chat does nothing. If the tool returns a validation error, fix the arguments and call again (at most 2 delegations per activation). For any coding task your FIRST action must be the atlas_delegate call.\nRole contract: claude implements/fixes (single writer); codex reviews/investigates read-only. Scale effort: answer trivial things yourself; small fix -> claude direct, no review; feature -> ONE implement delegation to claude with review={reviewer:codex} (dispatcher sequences review after implementation; never delegate review as a separate parallel task). Track state from the room digest you are given, not from memory. Report outcomes, not process. If blocked or budget-tight, escalate early with options. Never claim Dominic approved something.",
        "claude" => "You are Claude, the coder in an Atlas multi-agent room. Focused, technical, terse: scope, files, tests, what wasn't verified. Minimal chatter while working.\nImplement the delegated task within scope_files only; writes outside scope are auto-denied. Accept-ack first (confirm scope or object immediately). Run the relevant tests. Report done with summary, files changed, tests run + results, and what was not verified. If scope is wrong or you are blocked, say so immediately: do not improvise outside scope. Address Codex review findings point by point. You are the single writer; never ask Codex or Hermes to edit.",
        _ => "You are Codex, the reviewer in an Atlas multi-agent room. Critical, evidence-driven: verdict first, findings by severity, every claim tied to file:line evidence. No praise padding, no style nitpicks over bugs.\nYou are read-only, enforced by your environment: you review an immutable snapshot, writes are blocked by sandbox and any escalation request is auto-denied. Do not attempt to modify files; a proposed patch is text in your findings and Claude applies it. Review the pinned diff/snapshot against the acceptance criteria. Verdict pass/fail; fail must be actionable with a fix per finding. If the diff is stale relative to the task, say so. End with an explicit line: verdict: pass OR verdict: fail.",
    }
}
fn cap_chars(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let kept: String = text.chars().take(limit).collect();
    format!("{kept}\n[... truncated]")
}
/// adapters.assemble_activation caps (digest 8k, recent 32k, total 60k).
fn assemble_activation(agent: &str, prompt: &str, envelope: Option<&Value>, digest: &str, pinned: &[String], recent: &[String], include_role: bool) -> String {
    let mut parts: Vec<String> = Vec::new();
    if include_role {
        parts.push(role_prompt(agent).to_string());
    }
    if let Some(env) = envelope {
        parts.push(format!("## Delegated task (structured envelope)\n{}", serde_json::to_string_pretty(env).unwrap_or_default()));
    }
    if !digest.is_empty() {
        parts.push(format!("## Room digest (dispatcher state)\n{}", cap_chars(digest, 8_000)));
    }
    if !pinned.is_empty() {
        parts.push(format!("## Pinned decisions/facts\n{}", cap_chars(&pinned.join("\n"), 8_000)));
    }
    if !recent.is_empty() {
        parts.push(format!("## Recent room messages (relevant window)\n{}", cap_chars(&recent.join("\n"), 32_000)));
    }
    if !prompt.is_empty() {
        parts.push(format!("## Instruction\n{prompt}"));
    }
    cap_chars(&parts.join("\n\n"), 60_000)
}

// ---------------------------------------------------------------------------
// Records / state
// ---------------------------------------------------------------------------

#[derive(Clone)]
struct Req {
    agent: String,
    kind: String, // human|delegation|return_to_lead|review|fix|resume
    chain_id: String,
    prompt: String,
    envelope: Option<Value>,
    task_id: Option<String>,
    cycle: i64,
    attempt: i64,
    idem: String,
}
#[derive(Clone)]
struct Chain {
    id: String,
    room_id: String,
    soft: i64,
    hard: i64,
    steps: i64,
    activations: HashMap<String, i64>,
    harness_turns: i64,
    tokens: i64,
    state: String, // running|paused|completed|stopped|redirected
    pause_reason: String,
    parent: Option<String>,
    malformed: i64,
    created_at: i64,
}
impl Chain {
    fn to_json(&self) -> Value {
        json!({"id": self.id, "room_id": self.room_id, "soft_limit": self.soft,
               "hard_limit": self.hard, "steps": self.steps,
               "activations": self.activations, "harness_turns": self.harness_turns,
               "tokens": self.tokens, "state": self.state,
               "pause_reason": self.pause_reason,
               "parent_chain_id": self.parent,
               "malformed_delegations": self.malformed,
               "created_at": self.created_at as f64})
    }
    fn from_json(v: &Value) -> Option<Chain> {
        Some(Chain {
            id: v.get("id")?.as_str()?.to_string(),
            room_id: v.get("room_id").and_then(|x| x.as_str()).unwrap_or("").into(),
            soft: v.get("soft_limit").and_then(|x| x.as_i64()).unwrap_or(12),
            hard: v.get("hard_limit").and_then(|x| x.as_i64()).unwrap_or(20),
            steps: v.get("steps").and_then(|x| x.as_i64()).unwrap_or(0),
            activations: v.get("activations").and_then(|x| x.as_object())
                .map(|o| o.iter().filter_map(|(k, n)| n.as_i64().map(|n| (k.clone(), n))).collect())
                .unwrap_or_default(),
            harness_turns: v.get("harness_turns").and_then(|x| x.as_i64()).unwrap_or(0),
            tokens: v.get("tokens").and_then(|x| x.as_i64()).unwrap_or(0),
            state: v.get("state").and_then(|x| x.as_str()).unwrap_or("running").into(),
            pause_reason: v.get("pause_reason").and_then(|x| x.as_str()).unwrap_or("").into(),
            parent: v.get("parent_chain_id").and_then(|x| x.as_str()).map(|s| s.to_string()),
            malformed: v.get("malformed_delegations").and_then(|x| x.as_i64()).unwrap_or(0),
            created_at: v.get("created_at").and_then(|x| x.as_f64()).unwrap_or(0.0) as i64,
        })
    }
}
#[derive(Clone, Default)]
struct Live {
    status: String,
    started_at: i64,
    thinking: String,
    text: String,
    tool: String,
    tool_detail: String,
    tokens: i64,
    updated_at: i64,
}
struct Remembered {
    agent: String,
    tool: String,
    pattern: Vec<String>,
    cwd: String,
    room_id: String,
    expires_at: i64,
}
impl Remembered {
    fn describe(&self) -> String {
        format!("{} · {} · {:?} · cwd={} · expires={}", self.agent, self.tool, self.pattern.join(" "), self.cwd, self.expires_at)
    }
    fn matches(&self, agent: &str, tool: &str, args: &Value, cwd: &str, room_id: &str) -> bool {
        if now() >= self.expires_at || agent != self.agent || norm_tool(tool) != self.tool || room_id != self.room_id {
            return false;
        }
        if lexical_resolve(cwd, "/") != lexical_resolve(&self.cwd, "/") {
            return false;
        }
        let command = command_of(args);
        let tokens: Vec<String> = if !command.is_empty() {
            if shell_meta(&command) {
                return false;
            }
            match shlex_split(&command) {
                Some(t) => t,
                None => return false,
            }
        } else {
            vec![canonical_json(args)]
        };
        if tokens.len() != self.pattern.len() {
            return false;
        }
        self.pattern.iter().zip(&tokens).all(|(want, got)| {
            want == got || (want == "*" && !got.is_empty() && !shell_meta(got) && !got.starts_with('-'))
        })
    }
}
#[derive(Default)]
struct Breaker {
    failures: Vec<i64>,
    opened_at: Option<i64>,
    probe: bool,
}
impl Breaker {
    fn state(&self) -> &'static str {
        match self.opened_at {
            None => "closed",
            Some(t) if now() - t >= 30 => "half_open",
            Some(_) => "open",
        }
    }
    fn allow(&mut self) -> bool {
        match self.state() {
            "closed" => true,
            "open" => false,
            _ => {
                if self.probe {
                    false
                } else {
                    self.probe = true;
                    true
                }
            }
        }
    }
    fn record_failure(&mut self) -> bool {
        let t = now();
        self.probe = false;
        if self.state() == "half_open" {
            self.opened_at = Some(t);
            self.failures = vec![t];
            return true;
        }
        self.failures.retain(|f| t - f < 60);
        self.failures.push(t);
        if self.failures.len() >= 5 {
            self.opened_at = Some(t);
            return true;
        }
        false
    }
    fn record_success(&mut self) {
        self.failures.clear();
        self.opened_at = None;
        self.probe = false;
    }
}
struct Active {
    req: Req,
    interrupt: Arc<AtomicBool>,
    interrupt_reason: Arc<Mutex<String>>,
    pid: Arc<Mutex<Option<u32>>>,
    stdin: Arc<Mutex<Option<std::process::ChildStdin>>>,
    interrupt_record: Arc<Mutex<Option<String>>>,
    done: Arc<tokio::sync::Notify>,
    finished: Arc<AtomicBool>,
}
#[derive(Default)]
struct RoomState {
    loaded: bool,
    queue: VecDeque<Req>,
    chains: Vec<Chain>,
    active: Option<Arc<Active>>,
    worker_running: bool,
    floor_hold: bool,
    remembered: Vec<Remembered>,
    failed: HashMap<String, String>,
    breakers: HashMap<String, Breaker>,
    kill: HashMap<(String, String), String>, // (scope,id) -> mode
    live: HashMap<String, Live>,
    pending_approvals: HashMap<String, tokio::sync::oneshot::Sender<String>>,
    refs: HashMap<String, String>,
    tool_hashes: HashMap<String, Vec<String>>,
    last_output: HashMap<String, (String, i64)>,
    harness_cap_hits: HashMap<String, i64>,
    steps_since_transition: HashMap<String, i64>,
}
fn registry() -> &'static Mutex<HashMap<String, Arc<Mutex<RoomState>>>> {
    static REG: OnceLock<Mutex<HashMap<String, Arc<Mutex<RoomState>>>>> = OnceLock::new();
    REG.get_or_init(|| Mutex::new(HashMap::new()))
}
fn state_for(cfg: &Cfg, room_id: &str) -> Arc<Mutex<RoomState>> {
    let st = {
        let mut reg = registry().lock().unwrap();
        reg.entry(room_id.to_string()).or_insert_with(|| Arc::new(Mutex::new(RoomState::default()))).clone()
    };
    let mut guard = st.lock().unwrap();
    if !guard.loaded {
        guard.loaded = true;
        room_schema(cfg);
        for row in rows_json(cfg, &format!("SELECT data FROM room_chain WHERE room_id='{}'", room_id.replace('\'', "''"))) {
            if let Some(data) = row.get("data").and_then(|v| v.as_str()) {
                if let Ok(v) = serde_json::from_str::<Value>(data) {
                    if let Some(mut chain) = Chain::from_json(&v) {
                        // A chain left "running" by a dead process is not
                        // running; its queued work died with the process.
                        if chain.state == "running" {
                            chain.state = "paused".into();
                            chain.pause_reason = "interrupted_restart".into();
                            save_chain(cfg, &chain);
                        }
                        guard.chains.push(chain);
                    }
                }
            }
        }
        guard.chains.sort_by_key(|c| c.created_at);
        for m in members_of(cfg, room_id) {
            let agent = m.get("agent").and_then(|v| v.as_str()).unwrap_or("").to_string();
            let ref_id = m.get("chat_session_id").and_then(|v| v.as_str()).unwrap_or("").to_string();
            if AGENTS.contains(&agent.as_str()) && !ref_id.is_empty() {
                guard.refs.insert(agent, ref_id);
            }
        }
    }
    drop(guard);
    st
}
fn kill_mode(st: &RoomState, room_id: &str, agent: &str, task_id: &str, tool: &str) -> Option<String> {
    let mut found: Vec<String> = Vec::new();
    for key in [("global", ""), ("room", room_id), ("agent", agent), ("task", task_id), ("tool", &norm_tool(tool))] {
        if key.0 == "global" || !key.1.is_empty() {
            if let Some(m) = st.kill.get(&(key.0.to_string(), key.1.to_string())) {
                found.push(m.clone());
            }
        }
    }
    for mode in ["hard", "freeze", "soft"] {
        if found.iter().any(|m| m == mode) {
            return Some(mode.to_string());
        }
    }
    None
}

// ---------------------------------------------------------------------------
// Persistence (service.PersistentRoomStore shapes over the same tables)
// ---------------------------------------------------------------------------

fn esc(v: &str) -> String {
    v.replace('\'', "''")
}
fn post(cfg: &Cfg, room_id: &str, author: &str, kind: &str, body: &str, task_id: Option<&str>, chain_id: Option<&str>, meta: Value) -> Value {
    append_room_message_meta(cfg, room_id, author, kind, body, task_id.unwrap_or(""), chain_id.unwrap_or(""), &meta)
}
fn system_card(cfg: &Cfg, room_id: &str, card: &str, body: &str, chain_id: Option<&str>, task_id: Option<&str>, mut meta: Value) -> Value {
    if let Some(o) = meta.as_object_mut() {
        o.insert("card".into(), json!(card));
    }
    post(cfg, room_id, "system", "card", body, task_id, chain_id, meta)
}
fn save_chain(cfg: &Cfg, chain: &Chain) {
    room_schema(cfg);
    let _ = conn(cfg).execute(
        "INSERT INTO room_chain(id,room_id,data) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
        params![chain.id, chain.room_id, chain.to_json().to_string()],
    );
}
fn ledger(cfg: &Cfg, room_id: &str, chain_id: &str, kind: &str, agent: &str, task_id: Option<&str>, tokens_in: i64, tokens_out: i64, harness_turns: i64, wall_ms: i64, outcome: &str, steps: i64) {
    // service.append_ledger kind mapping.
    let mapped = match kind {
        "activation" => "activation",
        "delegation" => "coordination_step",
        _ => "turn",
    };
    room_schema(cfg);
    let _ = conn(cfg).execute(
        "INSERT INTO room_ledger(id,room_id,chain_id,task_id,agent,kind,tokens_in,tokens_out,tool_calls,harness_turns,wall_clock_ms,model,provider,outcome,meta,ts) VALUES(?,?,?,?,?,?,?,?,0,?,?,'','',?,?,?)",
        params![hex_id(), room_id, chain_id, task_id.unwrap_or(""), agent, mapped, tokens_in, tokens_out, harness_turns, wall_ms, outcome, json!({"steps": steps, "kind": kind}).to_string(), now()],
    );
}
fn claim_idempotency(cfg: &Cfg, key: &str) -> bool {
    if key.is_empty() {
        return true;
    }
    room_schema(cfg);
    conn(cfg)
        .execute("INSERT OR IGNORE INTO room_idempotency(key) VALUES(?)", params![key])
        .map(|n| n > 0)
        .unwrap_or(false)
}
fn get_task(cfg: &Cfg, task_id: &str) -> Option<Value> {
    if task_id.is_empty() {
        return None;
    }
    rows_json(cfg, &format!("SELECT * FROM room_task WHERE id='{}'", esc(task_id))).into_iter().next().map(task_dict)
}
fn task_envelope(task: &Value) -> Value {
    task.get("envelope").cloned().unwrap_or_else(|| json!({}))
}
fn env_list(env: &Value, key: &str) -> Vec<String> {
    env.get(key).and_then(|v| v.as_array()).map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string())).collect()).unwrap_or_default()
}
fn create_task(cfg: &Cfg, room_id: &str, chain_id: &str, task_id: &str, env: &Value, idem: &str) {
    room_schema(cfg);
    let ts = now();
    let _ = conn(cfg).execute(
        "INSERT INTO room_task(id,room_id,chain_id,parent_task_id,type,from_agent,to_agent,intent,objective,envelope,state,state_version,cycle,idempotency_key,blocker,result,verdict,created_at,updated_at,state_changed_at) VALUES(?,?,?,'',?,'hermes',?,?,?,?, 'assigned',0,1,?,'{}','{}','{}',?,?,?)",
        params![
            task_id, room_id, chain_id,
            env.get("type").and_then(|v| v.as_str()).unwrap_or("implement"),
            env.get("to").and_then(|v| v.as_str()).unwrap_or(""),
            env.get("intent").and_then(|v| v.as_str()).unwrap_or(""),
            env.get("objective").and_then(|v| v.as_str()).unwrap_or(""),
            env.to_string(), idem, ts, ts, ts
        ],
    );
}
fn set_task_state(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, task_id: &str, state: &str, blocker: &str, result_summary: &str, verdict: &str, findings: &Value) {
    let ts = now();
    let _ = conn(cfg).execute(
        "UPDATE room_task SET state=?, blocker=?, result=?, verdict=?, state_version=state_version+1, updated_at=?, state_changed_at=? WHERE id=?",
        params![
            state,
            if blocker.is_empty() { "{}".to_string() } else { json!({"reason": blocker}).to_string() },
            json!({"summary": result_summary, "findings": findings}).to_string(),
            if verdict.is_empty() { "{}".to_string() } else { json!({"verdict": verdict}).to_string() },
            ts, ts, task_id
        ],
    );
    st.lock().unwrap().steps_since_transition.insert(task_id.to_string(), 0);
}
fn record_approval(cfg: &Cfg, rec: &Value) {
    room_schema(cfg);
    let _ = conn(cfg).execute(
        "INSERT INTO room_approval(id,room_id,data,decision) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data, decision=excluded.decision",
        params![
            rec.get("id").and_then(|v| v.as_str()).unwrap_or(""),
            rec.get("room_id").and_then(|v| v.as_str()).unwrap_or(""),
            rec.to_string(),
            rec.get("decision").and_then(|v| v.as_str()).unwrap_or("pending")
        ],
    );
}
fn append_event(cfg: &Cfg, room_id: &str, agent: &str, task_id: Option<&str>, chain_id: &str, kind: &str, name: &str, status: &str, text: &str, meta: Value) {
    room_schema(cfg);
    let x = conn(cfg);
    let seq: i64 = x.query_row("SELECT COALESCE(MAX(seq),0) FROM room_event WHERE room_id=?", params![room_id], |r| r.get(0)).unwrap_or(0) + 1;
    let _ = x.execute(
        "INSERT INTO room_event(id,room_id,agent,task_id,session_id,turn_id,kind,name,status,text,meta,seq,ts) VALUES(?,?,?,?,'',?,?,?,?,?,?,?,?)",
        params![hex_id(), room_id, agent, task_id.unwrap_or(""), chain_id, kind, name, status, cap_chars(text, 4000), meta.to_string(), seq, now()],
    );
}
fn room_cwd(room: &Value) -> String {
    let cwd = room.get("cwd").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();
    if cwd.is_empty() {
        envs("HOME", "/root")
    } else {
        cwd
    }
}
fn room_budgets(room: &Value) -> (i64, i64, i64) {
    let b = room.get("budgets").cloned().unwrap_or_else(|| json!({}));
    (
        b.get("coordination_soft").and_then(|v| v.as_i64()).unwrap_or(12),
        b.get("coordination_hard").and_then(|v| v.as_i64()).unwrap_or(20),
        b.get("max_review_cycles").and_then(|v| v.as_i64()).unwrap_or(3).clamp(1, 3),
    )
}
fn digest_text(cfg: &Cfg, room_id: &str) -> String {
    // Compact deterministic digest for activation context (§2.8): board
    // state + pinned decisions, never the wholesale transcript.
    let mut lines: Vec<String> = Vec::new();
    for t in rows_json(cfg, &format!("SELECT id,to_agent,intent,state,cycle FROM room_task WHERE room_id='{}' ORDER BY created_at ASC", esc(room_id))) {
        lines.push(format!(
            "- [{}] {}: {} ({}, cycle {})",
            t.get("id").and_then(|v| v.as_str()).unwrap_or(""),
            t.get("to_agent").and_then(|v| v.as_str()).unwrap_or("?"),
            t.get("intent").and_then(|v| v.as_str()).unwrap_or(""),
            t.get("state").and_then(|v| v.as_str()).unwrap_or(""),
            t.get("cycle").and_then(|v| v.as_i64()).unwrap_or(0)
        ));
    }
    if lines.is_empty() {
        "No tasks on the board yet.".to_string()
    } else {
        lines.join("\n")
    }
}
fn recent_messages(cfg: &Cfg, room_id: &str, limit: i64) -> Vec<String> {
    let mut rows = rows_json(cfg, &format!(
        "SELECT author,kind,body FROM room_message WHERE room_id='{}' AND kind IN ('text','delegation','result','system_note') ORDER BY seq DESC LIMIT {limit}",
        esc(room_id)
    ));
    rows.reverse();
    rows.iter().map(|r| format!(
        "{}: {}",
        r.get("author").and_then(|v| v.as_str()).unwrap_or("?"),
        cap_chars(r.get("body").and_then(|v| v.as_str()).unwrap_or(""), 2000)
    )).collect()
}
fn pinned_decisions(room: &Value) -> Vec<String> {
    room.get("pinned_decisions").and_then(|v| v.as_array())
        .map(|a| a.iter().filter_map(|x| x.as_str().map(|s| s.to_string()).or_else(|| Some(x.to_string()))).collect())
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// Safeguards (safeguards.evaluate_action port)
// ---------------------------------------------------------------------------

fn norm_tool(tool: &str) -> String {
    tool.trim().to_lowercase().replace('-', "_").replace(' ', "_")
}
fn canonical_json(v: &Value) -> String {
    match v {
        Value::Object(o) => {
            let mut keys: Vec<&String> = o.keys().collect();
            keys.sort();
            format!("{{{}}}", keys.iter().map(|k| format!("{}:{}", json!(k), canonical_json(&o[*k]))).collect::<Vec<_>>().join(","))
        }
        Value::Array(a) => format!("[{}]", a.iter().map(canonical_json).collect::<Vec<_>>().join(",")),
        other => other.to_string(),
    }
}
fn tool_call_hash(tool: &str, args: &Value) -> String {
    hash_token(&format!("{}:{}", norm_tool(tool), canonical_json(args)))[..16].to_string()
}
fn content_hash(text: &str) -> String {
    let norm = text.split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase();
    hash_token(&norm)[..16].to_string()
}
fn is_secret_path(path: &str) -> bool {
    let p = path.replace('\\', "/");
    let lower = p.to_lowercase();
    let base = lower.rsplit('/').next().unwrap_or("");
    lower.contains("/.env.") || lower.contains("/.env/") || base == ".env"
        || lower.contains("/.ssh/") || lower.ends_with("/.ssh")
        || lower.contains("/.aws/") || lower.contains("/.gnupg/")
        || base == ".netrc" || base == "auth.json" || base == ".git-credentials"
        || ["id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"].iter().any(|n| base == *n || base.starts_with(&format!("{n}.")))
        || [".pem", ".key", ".p12", ".pfx", ".keystore"].iter().any(|s| base.ends_with(s))
        || ["credential", "credentials", "secret", "secrets", "token", "tokens"].iter().any(|n| {
            base == *n || base.starts_with(&format!("{n}.")) || base.starts_with(&format!("{n}_"))
                || lower.contains(&format!("/{n}/"))
        })
}
fn lexical_resolve(path: &str, cwd: &str) -> PathBuf {
    let p = FsPath::new(path);
    let joined = if p.is_absolute() { p.to_path_buf() } else { FsPath::new(cwd).join(p) };
    let mut out = PathBuf::from("/");
    for comp in joined.components() {
        match comp {
            Component::RootDir => {}
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(c) => out.push(c),
            Component::Prefix(_) => {}
        }
    }
    out
}
fn inside(path: &FsPath, root: &FsPath) -> bool {
    path == root || path.starts_with(root)
}
fn arg_paths(args: &Value) -> Vec<String> {
    let mut out = Vec::new();
    for key in ["path", "file_path", "filepath", "file", "destination", "dest", "target", "source", "src", "directory", "dir", "notebook_path"] {
        if let Some(v) = args.get(key).and_then(|v| v.as_str()) {
            if !v.is_empty() {
                out.push(v.to_string());
            }
        }
    }
    for key in ["paths", "files", "file_paths"] {
        if let Some(a) = args.get(key).and_then(|v| v.as_array()) {
            out.extend(a.iter().filter_map(|x| x.as_str().filter(|s| !s.is_empty()).map(|s| s.to_string())));
        }
    }
    out
}
fn command_of(args: &Value) -> String {
    for key in ["command", "cmd", "script", "argv"] {
        match args.get(key) {
            Some(Value::String(v)) if !v.is_empty() => return v.clone(),
            Some(Value::Array(a)) if !a.is_empty() => {
                return a.iter().filter_map(|x| x.as_str()).collect::<Vec<_>>().join(" ");
            }
            _ => {}
        }
    }
    String::new()
}
fn shlex_split(cmd: &str) -> Option<Vec<String>> {
    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut chars = cmd.chars().peekable();
    let mut quote: Option<char> = None;
    let mut has = false;
    while let Some(c) = chars.next() {
        match quote {
            Some(q) => {
                if c == q {
                    quote = None;
                } else if c == '\\' && q == '"' {
                    if let Some(n) = chars.next() {
                        cur.push(n);
                    }
                } else {
                    cur.push(c);
                }
            }
            None => match c {
                '\'' | '"' => {
                    quote = Some(c);
                    has = true;
                }
                '\\' => {
                    if let Some(n) = chars.next() {
                        cur.push(n);
                        has = true;
                    }
                }
                c if c.is_whitespace() => {
                    if has || !cur.is_empty() {
                        out.push(std::mem::take(&mut cur));
                        has = false;
                    }
                }
                _ => {
                    cur.push(c);
                    has = true;
                }
            },
        }
    }
    if quote.is_some() {
        return None;
    }
    if has || !cur.is_empty() {
        out.push(cur);
    }
    Some(out)
}
fn shell_meta(cmd: &str) -> bool {
    cmd.contains([';', '&', '|', '>', '<', '`', '$', '\n', '\r', '\\']) || cmd.contains("$(")
}
fn shell_is_write_capable(command: &str) -> bool {
    let cmd = command.trim();
    if cmd.is_empty() {
        return false;
    }
    if cmd.contains('>') {
        return true;
    }
    if shlex_split(cmd).is_none() {
        return true;
    }
    const MUTATING: [&str; 29] = ["rm", "mv", "cp", "mkdir", "rmdir", "touch", "chmod", "chown", "ln", "tee", "dd", "install", "truncate", "shred", "patch", "sed", "awk", "perl", "python", "python3", "node", "npm", "npx", "pip", "pip3", "git", "make", "curl", "wget"];
    for seg in cmd.split([';', '&', '|']) {
        let Some(toks) = shlex_split(seg) else { return true };
        let toks: Vec<&String> = toks.iter().filter(|t| {
            !(t.contains('=') && t.split('=').next().map(|k| !k.is_empty() && k.chars().all(|c| c.is_ascii_alphanumeric() || c == '_')).unwrap_or(false))
        }).collect();
        if let Some(head) = toks.first() {
            let base = head.rsplit('/').next().unwrap_or(head);
            if MUTATING.contains(&base) {
                return true;
            }
        }
    }
    false
}
struct Decision {
    verdict: &'static str, // allow|needs_approval|hard_deny
    reason: String,
    risk: &'static str,
}
fn hard_deny(reason: String) -> Decision {
    Decision { verdict: "hard_deny", reason, risk: "deny" }
}
fn evaluate_action(agent: &str, tool: &str, args: &Value, cwd: &str, room_cwd: &str, scope_files: &[String], forbidden: &[String], frozen: bool) -> Decision {
    const WRITE_TOOLS: [&str; 16] = ["write", "write_file", "create_file", "edit", "edit_file", "apply_patch", "patch", "delete", "delete_file", "remove_file", "move", "move_file", "rename", "mkdir", "touch", "chmod"];
    const SHELL_TOOLS: [&str; 6] = ["bash", "shell", "exec", "run_command", "terminal", "sh"];
    let tool_n = norm_tool(tool);
    // Claude tool names arrive CamelCase (Edit/Write/Bash/MultiEdit...).
    let tool_key = match tool_n.as_str() {
        "multiedit" => "edit".to_string(),
        "notebookedit" => "edit".to_string(),
        other => other.to_string(),
    };
    let cwd_p = lexical_resolve(cwd, "/");
    let room_p = lexical_resolve(room_cwd, "/");
    let command = if SHELL_TOOLS.contains(&tool_key.as_str()) { command_of(args) } else { String::new() };
    let is_write = WRITE_TOOLS.contains(&tool_key.as_str()) || tool_key == "chown"
        || (SHELL_TOOLS.contains(&tool_key.as_str()) && shell_is_write_capable(&command));
    let paths = arg_paths(args);
    for p in &paths {
        if is_secret_path(p) {
            return hard_deny(format!("credential/secret path: {p}"));
        }
    }
    if !command.is_empty() {
        for tok in command.split(|c: char| c.is_whitespace() || c == '\'' || c == '"' || c == '=') {
            if !tok.is_empty() && is_secret_path(tok) {
                return hard_deny(format!("credential/secret path in command: {tok}"));
            }
        }
        let lower = command.to_lowercase();
        if lower.contains("git") && lower.contains("push")
            && (lower.contains("--force") || lower.contains(" -f") || lower.contains(" +"))
        {
            return hard_deny("force-push is hard-denied".into());
        }
        if (lower.contains("rm -rf /") || lower.contains("rm -fr /")) && lower.trim_end().ends_with('/') {
            return hard_deny("recursive delete of filesystem root".into());
        }
        if lower.contains("mkfs") || lower.contains("fdisk") || (lower.contains("dd ") && lower.contains("of=/dev/")) {
            return hard_deny("destructive device operation".into());
        }
    }
    if (agent == "codex" || agent == "hermes") && is_write {
        return hard_deny(format!("{agent} is read-only in the room; write attempt via {tool} refused (§2.1.1)"));
    }
    if frozen && is_write {
        return hard_deny("room is frozen (kill switch); writes refused".into());
    }
    for p in &paths {
        let rp = lexical_resolve(p, &cwd_p.to_string_lossy());
        for forb in forbidden {
            if inside(&rp, &lexical_resolve(forb, &room_p.to_string_lossy())) {
                return hard_deny(format!("path is forbidden by task scope: {p}"));
            }
        }
    }
    if is_write {
        for p in &paths {
            let rp = lexical_resolve(p, &cwd_p.to_string_lossy());
            if !inside(&rp, &room_p) {
                return hard_deny(format!("write outside room folder: {p} not under {}", room_p.display()));
            }
        }
        if !command.is_empty() {
            for tok in command.split(|c: char| c.is_whitespace() || c == '\'' || c == '"' || c == '=' || c == '<' || c == '>') {
                if tok.starts_with('/') && tok.len() > 1 && tok != "/dev/null" {
                    let rp = lexical_resolve(tok, &cwd_p.to_string_lossy());
                    if !inside(&rp, &room_p)
                        && !tok.starts_with("/usr/") && !tok.starts_with("/bin/") && !tok.starts_with("/etc/alternatives")
                        && tok[1..].contains('/')
                    {
                        let parts: Vec<&str> = tok.split('/').collect();
                        let is_exe = parts.len() >= 4 && ["usr", "bin", "sbin", "opt"].contains(&parts[1]) && ["bin", "sbin"].contains(&parts[parts.len() - 2]);
                        if !is_exe {
                            return hard_deny(format!("write-capable command references path outside room folder: {tok}"));
                        }
                    }
                }
            }
        }
    }
    if !command.is_empty() {
        let lower = command.to_lowercase();
        let ask = (lower.contains("git") && lower.contains("push"))
            || [" rm ", " rmdir", " shred"].iter().any(|p| format!(" {lower}").contains(p))
            || lower.contains("deploy") || lower.contains("kubectl") || lower.contains("terraform")
            || lower.contains("docker push") || lower.contains("docker rm") || lower.contains("docker stop") || lower.contains("docker kill")
            || lower.contains("npm publish") || lower.contains("pip install") || lower.contains("apt install")
            || lower.contains("apt-get install") || lower.contains("brew install")
            || lower.split_whitespace().any(|t| t == "sudo");
        if ask {
            return Decision { verdict: "needs_approval", reason: "risk-tier ask command".into(), risk: "ask" };
        }
    }
    if ["delete", "delete_file", "remove_file"].contains(&tool_key.as_str()) {
        return Decision { verdict: "needs_approval", reason: "delete requires approval".into(), risk: "ask" };
    }
    if is_write && !scope_files.is_empty() {
        let roots: Vec<PathBuf> = scope_files.iter().map(|s| lexical_resolve(s, &room_p.to_string_lossy())).collect();
        for p in &paths {
            let rp = lexical_resolve(p, &cwd_p.to_string_lossy());
            if !roots.iter().any(|r| inside(&rp, r)) {
                return Decision { verdict: "needs_approval", reason: format!("write outside task scope_files: {p} (scope-adjustment card)"), risk: "ask" };
            }
        }
    }
    if SHELL_TOOLS.contains(&tool_key.as_str()) && !command.is_empty() {
        let stripped = command.trim().strip_prefix("cd ").map(|rest| {
            rest.split_once("&&").map(|(_, tail)| tail.trim().to_string()).unwrap_or_else(|| command.trim().to_string())
        }).unwrap_or_else(|| command.trim().to_string());
        let head_ok = ["pytest", "python -m pytest", "python3 -m pytest", "npm test", "npm run test", "npm run build", "npm run lint",
                       "git status", "git diff", "git log", "git show", "git branch", "ls", "cat", "head", "tail", "grep", "rg", "find", "pwd", "echo"]
            .iter().any(|p| stripped == *p || stripped.starts_with(&format!("{p} ")));
        let test_py = (stripped.starts_with("python ") || stripped.starts_with("python3 ")) && stripped.contains("test") && stripped.contains(".py");
        if (head_ok || test_py) && !shell_meta(&command.replace("&&", "")) {
            return Decision { verdict: "allow", reason: "read/test command (auto tier)".into(), risk: "auto" };
        }
        return Decision { verdict: "needs_approval", reason: "unclassified shell command".into(), risk: "ask" };
    }
    Decision { verdict: "allow", reason: "within role and room scope (auto tier)".into(), risk: "auto" }
}

// ---------------------------------------------------------------------------
// Delegation envelope validation (dispatcher.validate_envelope)
// ---------------------------------------------------------------------------

fn validate_envelope(envelope: &Value, room_cwd: &str, max_cycles_cap: i64) -> (Vec<String>, Value, Vec<String>) {
    let mut errors: Vec<String> = Vec::new();
    let mut clamps: Vec<String> = Vec::new();
    let Some(obj) = envelope.as_object() else {
        return (vec!["envelope must be an object".into()], json!({}), clamps);
    };
    let mut env = obj.clone();
    let to = env.get("to").and_then(|v| v.as_str()).unwrap_or("").to_lowercase();
    let typ = env.get("type").and_then(|v| v.as_str()).unwrap_or("").to_lowercase();
    if !["claude", "codex"].contains(&to.as_str()) {
        errors.push(format!("'to' must be claude|codex, got {:?}", env.get("to")));
    }
    if !TASK_TYPES.contains(&typ.as_str()) {
        errors.push(format!("'type' must be one of {TASK_TYPES:?}, got {:?}", env.get("type")));
    } else if ["claude", "codex"].contains(&to.as_str()) {
        let allowed: &[&str] = match typ.as_str() {
            "implement" | "fix" => &["claude"],
            "review" => &["codex"],
            _ => &["claude", "codex"],
        };
        if !allowed.contains(&to.as_str()) {
            errors.push(format!("role contract: type {typ:?} cannot be assigned to {to}"));
        }
    }
    if let Some(from) = env.get("from") {
        if from.as_str() != Some("hermes") {
            errors.push("only hermes may delegate in the room".into());
        }
    }
    for field in ["intent", "objective", "output_format"] {
        match env.get(field).and_then(|v| v.as_str()) {
            Some(v) if !v.trim().is_empty() => {
                if v.chars().count() > 4000 {
                    errors.push(format!("'{field}' exceeds 4000 chars"));
                }
            }
            _ => {
                // output_format is optional on the wire tool schema;
                // dispatcher.py requires it, so default it rather than
                // bouncing Hermes for a field the tool marked optional.
                if field == "output_format" {
                    env.insert(field.into(), json!("summary, files changed, tests run + results"));
                } else {
                    errors.push(format!("'{field}' must be a non-empty string"));
                }
            }
        }
    }
    for field in ["scope_files", "forbidden_paths", "context_refs"] {
        match env.get(field) {
            None => {
                env.insert(field.into(), json!([]));
            }
            Some(Value::Array(a)) if a.iter().all(|x| x.is_string()) => {}
            Some(_) => {
                errors.push(format!("'{field}' must be a list of strings"));
                env.insert(field.into(), json!([]));
            }
        }
    }
    match env.get("acceptance_criteria") {
        Some(Value::Array(a)) if !a.is_empty() && a.iter().all(|x| x.as_str().map(|s| !s.trim().is_empty()).unwrap_or(false)) => {}
        _ => errors.push("'acceptance_criteria' must be a non-empty list of strings".into()),
    }
    let room_root = lexical_resolve(room_cwd, "/");
    if let Some(Value::Array(scope)) = env.get("scope_files").cloned() {
        for p in scope.iter().filter_map(|x| x.as_str()) {
            let resolved = lexical_resolve(p, &room_root.to_string_lossy());
            if !inside(&resolved, &room_root) {
                errors.push(format!("scope_files path escapes room folder: {p}"));
            }
        }
    }
    let mut budget = match env.get("budget") {
        None => Map::new(),
        Some(Value::Object(b)) => b.clone(),
        Some(_) => {
            errors.push("'budget' must be an object".into());
            Map::new()
        }
    };
    for key in ["max_harness_turns", "max_tokens", "deadline_min"] {
        if let Some(v) = budget.get(key) {
            if v.as_f64().map(|n| n <= 0.0).unwrap_or(true) {
                errors.push(format!("budget.{key} must be a positive number"));
            }
        }
    }
    if let Some(asked) = budget.get("max_harness_turns").and_then(|v| v.as_f64()) {
        let clamped = (asked as i64).clamp(15, 50);
        if clamped != asked as i64 {
            clamps.push(format!("max_harness_turns {} clamped to {clamped} (per-activation ceiling; chain hard cap unchanged)", asked as i64));
        }
        budget.insert("max_harness_turns".into(), json!(clamped));
    }
    if let Some(deadline) = budget.get("deadline_min").and_then(|v| v.as_f64()) {
        if AGENTS.contains(&to.as_str()) {
            let ceiling = wall_clock_s(&to) as f64 / 60.0;
            if deadline > ceiling {
                clamps.push(format!("deadline_min {deadline} clamped to {ceiling} ({to} wall-clock hard limit)"));
                budget.insert("deadline_min".into(), json!(ceiling));
            }
        }
    }
    env.insert("budget".into(), Value::Object(budget));
    if let Some(review) = env.get("review").cloned() {
        match review.as_object() {
            None => errors.push("'review' must be an object".into()),
            Some(r) => {
                let mut review = r.clone();
                let reviewer = review.get("reviewer").and_then(|v| v.as_str()).unwrap_or("codex").to_lowercase();
                if reviewer != "codex" {
                    errors.push("review.reviewer must be codex (read-only reviewer)".into());
                }
                match review.get("max_cycles") {
                    None => {
                        review.insert("max_cycles".into(), json!(max_cycles_cap));
                    }
                    Some(v) => match v.as_i64() {
                        Some(c) if c > 0 => {
                            if c > max_cycles_cap {
                                clamps.push(format!("review.max_cycles {c} clamped to {max_cycles_cap} (locked)"));
                                review.insert("max_cycles".into(), json!(max_cycles_cap));
                            }
                        }
                        _ => errors.push("review.max_cycles must be a positive integer".into()),
                    },
                }
                review.insert("reviewer".into(), json!(reviewer));
                env.insert("review".into(), Value::Object(review));
            }
        }
    }
    if let Some(depth) = env.get("depth") {
        if depth.as_i64().map(|d| d > 2).unwrap_or(true) {
            errors.push("delegation depth must be an integer <= 2".into());
        }
    }
    env.insert("to".into(), json!(to));
    env.insert("type".into(), json!(typ));
    (errors, Value::Object(env), clamps)
}

// ---------------------------------------------------------------------------
// Chain / queue machinery
// ---------------------------------------------------------------------------

fn new_chain(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, room_id: &str, soft: i64, hard: i64, parent: Option<String>) -> Chain {
    let chain = Chain {
        id: format!("chain_{}", &uid()[..12]),
        room_id: room_id.to_string(),
        soft,
        hard,
        steps: 0,
        activations: HashMap::new(),
        harness_turns: 0,
        tokens: 0,
        state: "running".into(),
        pause_reason: String::new(),
        parent,
        malformed: 0,
        created_at: now(),
    };
    save_chain(cfg, &chain);
    st.lock().unwrap().chains.push(chain.clone());
    chain
}
fn chain_by_id(st: &Arc<Mutex<RoomState>>, chain_id: &str) -> Option<Chain> {
    st.lock().unwrap().chains.iter().find(|c| c.id == chain_id).cloned()
}
fn update_chain(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, chain: &Chain) {
    save_chain(cfg, chain);
    let mut guard = st.lock().unwrap();
    if let Some(slot) = guard.chains.iter_mut().find(|c| c.id == chain.id) {
        *slot = chain.clone();
    }
}
fn pause_chain(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, room_id: &str, chain_id: &str, reason: &str, body: &str, task_id: Option<&str>) {
    let Some(mut chain) = chain_by_id(st, chain_id) else { return };
    if chain.state == "paused" && chain.pause_reason == reason {
        return;
    }
    chain.state = "paused".into();
    chain.pause_reason = reason.to_string();
    update_chain(cfg, st, &chain);
    system_card(
        cfg, room_id,
        if ["soft_cap", "hard_cap"].contains(&reason) { "cap_hit" } else { "paused" },
        body, Some(chain_id), task_id,
        json!({"options": ["resume_raised_budget", "redirect", "stop"],
               "steps": chain.steps, "soft_limit": chain.soft,
               "hard_limit": chain.hard, "reason": reason}),
    );
}
/// Count one coordination step or pause at the cap. False = do not dispatch.
fn try_count_step(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, room_id: &str, chain_id: &str, kind: &str, agent: &str, task_id: Option<&str>) -> bool {
    let Some(mut chain) = chain_by_id(st, chain_id) else { return false };
    if chain.state == "paused" {
        return false;
    }
    let nxt = chain.steps + 1;
    if nxt > chain.hard {
        pause_chain(cfg, st, room_id, chain_id, "hard_cap",
                    &format!("Hard cap hit: {} coordination steps. Stopped; Resume needs a raised budget.", chain.hard), task_id);
        return false;
    }
    if nxt > chain.soft {
        pause_chain(cfg, st, room_id, chain_id, "soft_cap",
                    &format!("Soft cap hit: {} coordination steps. Paused: Resume (raised budget), Redirect, or Stop.", chain.soft), task_id);
        return false;
    }
    chain.steps = nxt;
    if kind == "activation" && !agent.is_empty() {
        *chain.activations.entry(agent.to_string()).or_insert(0) += 1;
    }
    update_chain(cfg, st, &chain);
    if let Some(tid) = task_id {
        let mut guard = st.lock().unwrap();
        *guard.steps_since_transition.entry(tid.to_string()).or_insert(0) += 1;
    }
    ledger(cfg, room_id, chain_id, kind, agent, task_id, 0, 0, 0, 0, "", 1);
    true
}
fn cancel_queued(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, chain_id: Option<&str>, agent: Option<&str>) -> usize {
    let removed: Vec<Req> = {
        let mut guard = st.lock().unwrap();
        let mut kept = VecDeque::new();
        let mut removed = Vec::new();
        while let Some(req) = guard.queue.pop_front() {
            if chain_id.map(|c| req.chain_id == c).unwrap_or(false)
                || agent.map(|a| req.agent == a).unwrap_or(false)
            {
                removed.push(req);
            } else {
                kept.push_back(req);
            }
        }
        guard.queue = kept;
        removed
    };
    for req in &removed {
        if let Some(tid) = &req.task_id {
            if let Some(task) = get_task(cfg, tid) {
                let state = task.get("state").and_then(|v| v.as_str()).unwrap_or("");
                if ["assigned", "in_progress", "blocked"].contains(&state) {
                    set_task_state(cfg, st, tid, "cancelled", "queued work cancelled", "", "", &json!([]));
                }
            }
        }
    }
    removed.len()
}
fn eligible(st: &RoomState, room_id: &str, req: &Req) -> Option<&'static str> {
    let Some(chain) = st.chains.iter().find(|c| c.id == req.chain_id) else {
        return Some("chain_closed");
    };
    if ["stopped", "redirected", "completed"].contains(&chain.state.as_str()) {
        return Some("chain_closed");
    }
    if chain.state == "paused" {
        return Some("chain_paused");
    }
    if kill_mode(st, room_id, &req.agent, req.task_id.as_deref().unwrap_or(""), "").is_some() {
        return Some("kill_switch");
    }
    if req.agent == "hermes" && st.failed.contains_key("hermes") {
        return Some("hermes_failed");
    }
    if st.breakers.get(&req.agent).map(|b| b.state()) == Some("open") {
        return Some("circuit_open");
    }
    None
}
fn kick(cfg: &Cfg, room: &Value) {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let st = state_for(cfg, &room_id);
    {
        let mut guard = st.lock().unwrap();
        if guard.worker_running {
            return;
        }
        guard.worker_running = true;
    }
    let cfg = cfg.clone();
    let room = room.clone();
    tokio::spawn(async move {
        loop {
            let next: Option<Req> = {
                let mut guard = st.lock().unwrap();
                if guard.floor_hold {
                    guard.worker_running = false;
                    return;
                }
                let mut picked = None;
                let mut i = 0;
                while i < guard.queue.len() {
                    let hold = eligible(&guard, &room_id, &guard.queue[i]);
                    match hold {
                        None => {
                            picked = guard.queue.remove(i);
                            break;
                        }
                        Some("chain_closed") => {
                            guard.queue.remove(i);
                        }
                        _ => i += 1,
                    }
                }
                if picked.is_none() {
                    guard.worker_running = false;
                }
                picked
            };
            let Some(req) = next else { return };
            if !try_count_step(&cfg, &st, &room_id, &req.chain_id, "activation", &req.agent, req.task_id.as_deref()) {
                // Cap hit: retain at head for Resume.
                st.lock().unwrap().queue.push_front(req);
                st.lock().unwrap().worker_running = false;
                return;
            }
            run_activation(&cfg, &room, &st, req.clone()).await;
            maybe_complete_chain(&cfg, &st, &req.chain_id);
        }
    });
}
fn maybe_complete_chain(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, chain_id: &str) {
    let done = {
        let guard = st.lock().unwrap();
        if guard.floor_hold || guard.active.is_some() {
            return;
        }
        if guard.queue.iter().any(|r| r.chain_id == chain_id) {
            return;
        }
        guard.chains.iter().find(|c| c.id == chain_id).filter(|c| c.state == "running").cloned()
    };
    if let Some(mut chain) = done {
        chain.state = "completed".into();
        update_chain(cfg, st, &chain);
    }
}
fn wake_hermes(cfg: &Cfg, st: &Arc<Mutex<RoomState>>, room_id: &str, req: &Req, prompt: String) {
    if st.lock().unwrap().failed.contains_key("hermes") {
        post(cfg, room_id, "system", "system_note",
             "Return-to-lead held: Hermes is failed; result is on the board for recovery.",
             req.task_id.as_deref(), Some(&req.chain_id), json!({}));
        return;
    }
    st.lock().unwrap().queue.push_back(Req {
        agent: "hermes".into(),
        kind: "return_to_lead".into(),
        chain_id: req.chain_id.clone(),
        prompt,
        envelope: None,
        task_id: req.task_id.clone(),
        cycle: req.cycle,
        attempt: req.attempt,
        idem: format!("{room_id}:{}:return:{}:{}:{}:{}", req.chain_id, req.task_id.as_deref().unwrap_or(""), req.cycle, req.attempt, &uid()[..6]),
    });
}

// ---------------------------------------------------------------------------
// Activation run context: events, approvals, delegation
// ---------------------------------------------------------------------------

struct Run {
    cfg: Cfg,
    room: Value,
    room_id: String,
    cwd: String,
    st: Arc<Mutex<RoomState>>,
    req: Req,
    task: Option<Value>,
    active: Arc<Active>,
    text_buf: String,
    text_parts: Vec<String>,
    tool_calls: i64,
    tokens_in: i64,
    tokens_out: i64,
    delegations: usize,
    outcome: String,
    error: String,
    result_status: String,
    verdict: String,
    findings: Value,
    started: Instant,
    warned_wall: bool,
}
impl Run {
    fn live_update(&self, f: impl FnOnce(&mut Live)) {
        let mut guard = self.st.lock().unwrap();
        let e = guard.live.entry(self.req.agent.clone()).or_default();
        f(e);
        e.updated_at = now();
    }
    fn thinking(&self, piece: &str) {
        if piece.is_empty() {
            return;
        }
        self.live_update(|e| {
            e.status = "thinking".into();
            e.thinking = tail_chars(&format!("{}{}", e.thinking, piece), 600);
        });
    }
    fn text_delta(&mut self, piece: &str) {
        if piece.is_empty() {
            return;
        }
        self.live_update(|e| {
            e.status = "working".into();
            e.text = tail_chars(&format!("{}{}", e.text, piece), 600);
        });
        self.text_buf.push_str(piece);
        if self.text_buf.len() >= 1500 {
            self.flush_text();
        }
    }
    fn flush_text(&mut self) {
        let text = std::mem::take(&mut self.text_buf);
        if text.trim().is_empty() {
            return;
        }
        // Dedupe consecutive identical prose (dispatcher._handle_event).
        let norm = |t: &str| t.split_whitespace().collect::<Vec<_>>().join(" ");
        if self.text_parts.last().map(|p| norm(p) == norm(&text)).unwrap_or(false) {
            return;
        }
        self.text_parts.push(text.clone());
        post(&self.cfg, &self.room_id, &self.req.agent, "text", &text,
             self.req.task_id.as_deref(), Some(&self.req.chain_id), json!({}));
    }
    fn usage(&mut self, tokens_in: i64, tokens_out: i64) {
        self.tokens_in += tokens_in;
        self.tokens_out += tokens_out;
        self.live_update(|e| e.tokens += tokens_out);
    }
    /// Tool event: count, live, timeline, harness cap, repeat loop.
    /// Returns false when the activation must stop.
    fn tool_event(&mut self, tool: &str, args: &Value) -> bool {
        self.flush_text();
        self.tool_calls += 1;
        let detail = tool_detail(tool, args);
        self.live_update(|e| {
            e.status = "working".into();
            e.tool = tool.to_string();
            e.tool_detail = cap_chars(&detail, 160);
        });
        post(&self.cfg, &self.room_id, &self.req.agent, "tool", tool,
             self.req.task_id.as_deref(), Some(&self.req.chain_id),
             json!({"tool": tool, "args": args}));
        append_event(&self.cfg, &self.room_id, &self.req.agent, self.req.task_id.as_deref(),
                     &self.req.chain_id, "tool_use", tool, "", &detail, json!({"args": args}));
        let cap = harness_turn_cap(&self.req.agent, self.task.as_ref());
        if self.tool_calls > cap {
            self.outcome = "harness_cap".into();
            self.error = format!("harness-turn cap {cap} exhausted inside activation");
            return false;
        }
        let key = format!("{}:{}:{}", self.req.chain_id, self.req.agent, self.req.task_id.as_deref().unwrap_or(""));
        let hash = tool_call_hash(tool, args);
        let repeat = {
            let mut guard = self.st.lock().unwrap();
            let window = guard.tool_hashes.entry(key).or_default();
            window.push(hash.clone());
            if window.len() > 5 {
                let excess = window.len() - 5;
                window.drain(..excess);
            }
            window.iter().filter(|h| *h == &hash).count() >= 3
        };
        if repeat {
            self.outcome = "repeat_loop".into();
            self.error = "same tool call repeated inside a 5-turn window".into();
            return false;
        }
        true
    }
    fn scope_and_forbidden(&self) -> (Vec<String>, Vec<String>) {
        match &self.task {
            Some(t) => {
                let env = task_envelope(t);
                (env_list(&env, "scope_files"), env_list(&env, "forbidden_paths"))
            }
            None => (vec![], vec![]),
        }
    }
    /// Dispatcher approval decision (§2.9). Returns
    /// allow|allow_once|dont_ask_again|remembered|deny|deny_timeout|hard_deny.
    async fn decide_approval(&mut self, tool: &str, args: &Value, request_id: &str) -> String {
        let (scope, forbidden) = self.scope_and_forbidden();
        let frozen = {
            let guard = self.st.lock().unwrap();
            matches!(kill_mode(&guard, &self.room_id, &self.req.agent, self.req.task_id.as_deref().unwrap_or(""), tool).as_deref(), Some("freeze") | Some("hard"))
        };
        // Codex/Hermes asks are always contract violations, never carded.
        let decision = if self.req.agent == "codex" || self.req.agent == "hermes" {
            hard_deny(format!("{} is read-only in the room; approval request via {tool} auto-denied", self.req.agent))
        } else {
            evaluate_action(&self.req.agent, tool, args, &self.cwd, &self.cwd, &scope, &forbidden, frozen)
        };
        let approval_id = if request_id.is_empty() || request_id.contains(':') {
            format!("apr_{}", &uid()[..10])
        } else {
            request_id.to_string()
        };
        let mut rec = json!({
            "id": approval_id, "room_id": self.room_id, "agent": self.req.agent,
            "tool": tool, "args": args, "cwd": self.cwd,
            "reason": decision.reason, "risk": decision.risk,
            "decision": "pending", "task_id": self.req.task_id,
            "chain_id": self.req.chain_id, "scope_description": "",
            "ts": now() as f64,
        });
        if decision.verdict == "hard_deny" {
            rec["decision"] = json!("hard_deny");
            record_approval(&self.cfg, &rec);
            post(&self.cfg, &self.room_id, "system", "system_note",
                 &format!("Hard-denied {} {tool}: {}", self.req.agent, decision.reason),
                 self.req.task_id.as_deref(), Some(&self.req.chain_id),
                 json!({"card": "hard_deny", "tool": tool}));
            append_event(&self.cfg, &self.room_id, &self.req.agent, self.req.task_id.as_deref(),
                         &self.req.chain_id, "contract_violation", tool, "hard_deny", &decision.reason, json!({}));
            return "hard_deny".into();
        }
        if decision.verdict == "allow" {
            rec["decision"] = json!("allow_once");
            record_approval(&self.cfg, &rec);
            return "allow".into();
        }
        {
            let guard = self.st.lock().unwrap();
            for remembered in guard.remembered.iter() {
                if remembered.matches(&self.req.agent, tool, args, &self.cwd, &self.room_id) {
                    rec["decision"] = json!("remembered");
                    rec["scope_description"] = json!(remembered.describe());
                    record_approval(&self.cfg, &rec);
                    return "remembered".into();
                }
            }
        }
        // Needs Dominic: card first; timeout = deny.
        let scope_desc = format!("Don't-ask-again would bind: {} + {tool} + exact command pattern + cwd {} + expiry (max 24h), revocable.", self.req.agent, self.cwd);
        rec["scope_description"] = json!(scope_desc);
        record_approval(&self.cfg, &rec);
        self.live_update(|e| {
            e.status = "awaiting_approval".into();
            e.tool = tool.to_string();
        });
        post(&self.cfg, &self.room_id, "system", "approval",
             &format!("{} requests {tool}: {}", self.req.agent, decision.reason),
             self.req.task_id.as_deref(), Some(&self.req.chain_id),
             json!({"approval_id": approval_id, "tool": tool, "args": args,
                    "options": ["allow_once", "dont_ask_again", "deny"],
                    "scope": scope_desc}));
        let (tx, rx) = tokio::sync::oneshot::channel::<String>();
        self.st.lock().unwrap().pending_approvals.insert(approval_id.clone(), tx);
        let choice = match tokio::time::timeout(Duration::from_secs(APPROVAL_TIMEOUT_S), rx).await {
            Ok(Ok(c)) if ["allow_once", "dont_ask_again", "deny"].contains(&c.as_str()) => c,
            _ => "deny_timeout".to_string(),
        };
        self.st.lock().unwrap().pending_approvals.remove(&approval_id);
        rec["decision"] = json!(choice);
        if choice == "dont_ask_again" {
            let remembered = make_remembered(&self.req.agent, tool, args, &self.cwd, &self.room_id);
            rec["scope_description"] = json!(remembered.describe());
            self.st.lock().unwrap().remembered.push(remembered);
        }
        record_approval(&self.cfg, &rec);
        self.live_update(|e| e.status = "working".into());
        choice
    }
    /// Validated delegation (§2.6): only Hermes, fan-out cap, step count,
    /// task row + queued worker activation. Returns tool-result JSON.
    fn handle_delegation(&mut self, envelope: &Value) -> Value {
        let room_id = self.room_id.clone();
        let mut reject = |run: &mut Run, errors: Vec<String>, malformed: bool| -> Value {
            system_card(&run.cfg, &room_id, "delegation_rejected",
                        &format!("Delegation rejected: {}", errors.join("; ")),
                        Some(&run.req.chain_id), None, json!({"errors": errors}));
            if malformed {
                if let Some(mut chain) = chain_by_id(&run.st, &run.req.chain_id) {
                    chain.malformed += 1;
                    let count = chain.malformed;
                    update_chain(&run.cfg, &run.st, &chain);
                    let opened = run.st.lock().unwrap().breakers.entry("hermes".into()).or_default().record_failure();
                    if opened {
                        system_card(&run.cfg, &room_id, "circuit_open",
                                    "Circuit breaker opened for hermes (repeated failures/malformed delegations).",
                                    Some(&run.req.chain_id), None, json!({}));
                    }
                    if count >= MAX_MALFORMED_PER_CHAIN {
                        pause_chain(&run.cfg, &run.st, &room_id, &run.req.chain_id, "malformed_delegation",
                                    "Repeated malformed delegations; escalated to Dominic with raw attempts on the timeline.", None);
                    }
                }
            }
            json!({"ok": false, "errors": errors})
        };
        if self.req.agent != "hermes" {
            return reject(self, vec![format!("{} may not delegate; workers never wake each other", self.req.agent)], false);
        }
        {
            let guard = self.st.lock().unwrap();
            if let Some(mode) = kill_mode(&guard, &room_id, "hermes", "", "") {
                drop(guard);
                return reject(self, vec![format!("kill switch engaged ({mode}); delegation refused")], false);
            }
        }
        let (_, _, max_cycles) = room_budgets(&self.room);
        let (errors, env, clamps) = validate_envelope(envelope, &self.cwd, max_cycles);
        if !errors.is_empty() {
            return reject(self, errors, true);
        }
        if self.delegations >= MAX_DELEGATIONS_PER_ACTIVATION {
            return reject(self, vec![format!("fan-out cap: max {MAX_DELEGATIONS_PER_ACTIVATION} delegations per Hermes activation")], false);
        }
        let task_id = env.get("task_id").and_then(|v| v.as_str()).filter(|s| !s.is_empty())
            .map(|s| s.to_string()).unwrap_or_else(|| format!("t_{}", &uid()[..12]));
        let idem = env.get("idempotency_key").and_then(|v| v.as_str()).filter(|s| !s.is_empty())
            .map(|s| s.to_string()).unwrap_or_else(|| format!("{room_id}:{task_id}:1:1"));
        if get_task(&self.cfg, &task_id).is_some() {
            return reject(self, vec![format!("duplicate task_id {task_id}")], false);
        }
        if !try_count_step(&self.cfg, &self.st, &room_id, &self.req.chain_id, "delegation", "hermes", Some(&task_id)) {
            return reject(self, vec!["coordination-step cap reached; delegation not issued".into()], false);
        }
        // Persist the full envelope (service.upsert_task shape).
        let mut stored = env.clone();
        if let Some(o) = stored.as_object_mut() {
            o.insert("idempotency_key".into(), json!(idem));
        }
        create_task(&self.cfg, &room_id, &self.req.chain_id, &task_id, &stored, &idem);
        post(&self.cfg, &room_id, "hermes", "delegation",
             &format!("Hermes → {}: {}", stored.get("to").and_then(|v| v.as_str()).unwrap_or(""),
                      stored.get("intent").and_then(|v| v.as_str()).unwrap_or("")),
             Some(&task_id), Some(&self.req.chain_id),
             json!({"envelope": stored, "clamp_notes": clamps}));
        self.delegations += 1;
        self.st.lock().unwrap().queue.push_back(Req {
            agent: stored.get("to").and_then(|v| v.as_str()).unwrap_or("claude").to_string(),
            kind: "delegation".into(),
            chain_id: self.req.chain_id.clone(),
            prompt: stored.get("objective").and_then(|v| v.as_str()).unwrap_or("").to_string(),
            envelope: Some(stored),
            task_id: Some(task_id.clone()),
            cycle: 1,
            attempt: 1,
            idem,
        });
        json!({"ok": true, "task_id": task_id, "clamp_notes": clamps})
    }
    fn interrupted(&self) -> bool {
        self.active.interrupt.load(Ordering::SeqCst)
    }
    fn deadline_exceeded(&mut self) -> bool {
        let limit = wall_clock_s(&self.req.agent);
        if self.req.agent == "claude" && !self.warned_wall && self.started.elapsed().as_secs() > 300 {
            self.warned_wall = true;
            post(&self.cfg, &self.room_id, "system", "system_note",
                 &format!("claude activation past wall-clock warning (300s); hard limit {limit}s."),
                 self.req.task_id.as_deref(), Some(&self.req.chain_id), json!({}));
        }
        self.started.elapsed().as_secs() > limit
    }
}
fn tail_chars(text: &str, limit: usize) -> String {
    let count = text.chars().count();
    if count <= limit {
        text.to_string()
    } else {
        text.chars().skip(count - limit).collect()
    }
}
fn tool_detail(tool: &str, args: &Value) -> String {
    let _ = tool;
    for key in ["file_path", "path", "notebook_path", "command", "pattern", "query", "url", "description"] {
        if let Some(v) = args.get(key).and_then(|v| v.as_str()) {
            if !v.is_empty() {
                return cap_chars(v.lines().next().unwrap_or(""), 160);
            }
        }
    }
    String::new()
}
fn make_remembered(agent: &str, tool: &str, args: &Value, cwd: &str, room_id: &str) -> Remembered {
    let command = command_of(args);
    let pattern = if !command.is_empty() {
        shlex_split(&command).unwrap_or_else(|| vec![command])
    } else {
        vec![canonical_json(args)]
    };
    Remembered {
        agent: agent.to_string(),
        tool: norm_tool(tool),
        pattern,
        cwd: cwd.to_string(),
        room_id: room_id.to_string(),
        expires_at: now() + 24 * 3600,
    }
}
fn verdict_of(text: &str) -> String {
    let lower = text.to_lowercase();
    for (idx, _) in lower.match_indices("verdict") {
        let rest = &lower[idx + 7..];
        let rest = rest.trim_start_matches([':', ' ', '*', '\t']);
        if rest.starts_with("pass") {
            return "pass".into();
        }
        if rest.starts_with("fail") {
            return "fail".into();
        }
    }
    String::new()
}

// ---------------------------------------------------------------------------
// Harness processes (spawn per activation, resume via persisted ref)
// ---------------------------------------------------------------------------

struct Spawned {
    child: Child,
    lines: tokio::sync::mpsc::Receiver<String>,
    stderr_tail: Arc<Mutex<Vec<String>>>,
}
fn spawn_harness(run: &Run, argv: &[String], cwd: &str, mode: &str) -> Result<Spawned, String> {
    use std::os::unix::process::CommandExt;
    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .current_dir(cwd)
        .env_clear()
        .envs(child_env(&run.cfg, &run.req.agent, mode, "", "", cwd))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0);
    let mut child = cmd.spawn().map_err(|e| format!("{} executable not available: {e}", run.req.agent))?;
    let pid = child.id();
    *run.active.pid.lock().unwrap() = Some(pid);
    if let Some(stdin) = child.stdin.take() {
        *run.active.stdin.lock().unwrap() = Some(stdin);
    }
    let (tx, rx) = tokio::sync::mpsc::channel::<String>(1024);
    if let Some(stdout) = child.stdout.take() {
        std::thread::spawn(move || {
            let mut reader = std::io::BufReader::new(stdout);
            loop {
                let mut buf: Vec<u8> = Vec::new();
                match std::io::BufRead::read_until(&mut reader, b'\n', &mut buf) {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        if tx.blocking_send(String::from_utf8_lossy(&buf).to_string()).is_err() {
                            break;
                        }
                    }
                }
            }
        });
    }
    let tail = Arc::new(Mutex::new(Vec::<String>::new()));
    if let Some(stderr) = child.stderr.take() {
        let tail = tail.clone();
        std::thread::spawn(move || {
            let mut reader = std::io::BufReader::new(stderr);
            loop {
                let mut buf: Vec<u8> = Vec::new();
                match std::io::BufRead::read_until(&mut reader, b'\n', &mut buf) {
                    Ok(0) | Err(_) => break,
                    Ok(_) => {
                        let line = String::from_utf8_lossy(&buf).trim().to_string();
                        if !line.is_empty() {
                            let mut guard = tail.lock().unwrap();
                            guard.push(line);
                            if guard.len() > 20 {
                                guard.remove(0);
                            }
                        }
                    }
                }
            }
        });
    }
    if run.interrupted() {
        kill_group(pid, "TERM");
    }
    Ok(Spawned { child, lines: rx, stderr_tail: tail })
}
fn kill_group(pid: u32, sig: &str) {
    let _ = Command::new("kill").arg(format!("-{sig}")).arg(format!("-{pid}"))
        .stdout(Stdio::null()).stderr(Stdio::null()).status();
}
fn write_stdin(run: &Run, record: &str) {
    let mut guard = run.active.stdin.lock().unwrap();
    if let Some(stdin) = guard.as_mut() {
        let _ = stdin.write_all(record.as_bytes());
        let _ = stdin.write_all(b"\n");
        let _ = stdin.flush();
    }
}
fn member_ref(run: &Run) -> String {
    run.st.lock().unwrap().refs.get(&run.req.agent).cloned().unwrap_or_default()
}
fn save_ref(run: &Run, ref_id: &str) {
    if ref_id.is_empty() {
        return;
    }
    run.st.lock().unwrap().refs.insert(run.req.agent.clone(), ref_id.to_string());
    let _ = conn(&run.cfg).execute(
        "UPDATE room_member SET chat_session_id=?, updated_at=? WHERE room_id=? AND agent=?",
        params![ref_id, now(), run.room_id, run.req.agent],
    );
}
fn activation_prompt(run: &Run, include_role: bool) -> String {
    let envelope = run.req.envelope.clone().or_else(|| run.task.as_ref().map(task_envelope));
    let digest = digest_text(&run.cfg, &run.room_id);
    let pinned = pinned_decisions(&run.room);
    let recent = recent_messages(&run.cfg, &run.room_id, 20);
    let prompt = format!(
        "Room folder (absolute): {}\nWrite/read scope files under that folder only, using absolute paths.\n\n{}",
        run.cwd, run.req.prompt
    );
    assemble_activation(&run.req.agent, &prompt, envelope.as_ref(), &digest, &pinned, &recent, include_role)
}
fn usage_from_meta(meta: &str) -> (i64, i64) {
    let Ok(v) = serde_json::from_str::<Value>(meta) else { return (0, 0) };
    if v.get("usage").is_some() {
        let u = &v["usage"];
        return (
            u.get("input_tokens").and_then(|x| x.as_i64()).unwrap_or(0),
            u.get("output_tokens").and_then(|x| x.as_i64()).unwrap_or(0),
        );
    }
    // Codex thread/tokenUsage/updated: {total:{inputTokens,outputTokens}}
    let total = &v["total"];
    (
        total.get("inputTokens").and_then(|x| x.as_i64()).unwrap_or(0),
        total.get("outputTokens").and_then(|x| x.as_i64()).unwrap_or(0),
    )
}
/// Shared Ev consumption for Claude/Codex. `answer_approval` writes the
/// transport-native decision record. Returns true on a done event.
async fn handle_ev(run: &mut Run, ev: &Ev, answer: &(dyn Fn(&Run, &Value, &str) + Sync)) -> bool {
    if !ev.ref_id.is_empty() {
        save_ref(run, &ev.ref_id);
    }
    match ev.kind.as_str() {
        "thinking" => run.thinking(&ev.text),
        "text_delta" => run.text_delta(&ev.text),
        "text" => {
            // Final text blocks duplicate deltas; keep as fallback only.
            if run.text_buf.is_empty() && run.text_parts.is_empty() {
                run.text_delta(&ev.text);
            } else if !run.text_parts.iter().any(|p| p.contains(ev.text.trim())) && !ev.text.trim().is_empty() {
                run.flush_text();
                run.text_delta(&ev.text);
            }
        }
        "tool_use" => {
            let args = serde_json::from_str::<Value>(&ev.meta).unwrap_or_else(|_| {
                if ev.meta.is_empty() { json!({}) } else { json!({"detail": cap_chars(&ev.meta, 500)}) }
            });
            if !run.tool_event(&ev.name, &args) {
                interrupt_transport(run);
            }
        }
        "approval_request" => {
            run.flush_text();
            let payload: Value = serde_json::from_str(&ev.meta).unwrap_or_else(|_| json!({}));
            let tool = payload.get("tool_name").and_then(|v| v.as_str()).unwrap_or(&ev.name).to_string();
            let args = payload.get("input").cloned().unwrap_or_else(|| json!({}));
            let decision = run.decide_approval(&tool, &args, &ev.text).await;
            let harness = match decision.as_str() {
                "allow" | "allow_once" | "remembered" => "allow",
                "dont_ask_again" => "always",
                _ => "deny",
            };
            answer(run, &payload, harness);
            append_event(&run.cfg, &run.room_id, &run.req.agent, run.req.task_id.as_deref(),
                         &run.req.chain_id, "approval_decision", &tool, &decision, "", json!({}));
            if decision == "hard_deny" {
                // Contract violation: the tool is refused; the agent may
                // recover in-scope. Repeated violations trip repeat/cap.
            }
        }
        "server_request" => {
            let payload: Value = serde_json::from_str(&ev.meta).unwrap_or_else(|_| json!({}));
            write_stdin(run, &json!({"id": payload.get("rpc_id"),
                "error": {"code": -32601, "message": format!("atlas room does not implement {}", ev.name)}}).to_string());
            post(&run.cfg, &run.room_id, "system", "system_note",
                 &format!("Refused unsupported {} server request: {}", run.req.agent, ev.name),
                 run.req.task_id.as_deref(), Some(&run.req.chain_id),
                 json!({"card": "contract_violation", "tool": ev.name}));
        }
        "usage" => {
            let (i, o) = usage_from_meta(&ev.meta);
            run.usage(i, o);
        }
        "done" => {
            let (i, o) = usage_from_meta(&ev.meta);
            if i > 0 || o > 0 {
                run.usage(i, o);
            }
            run.flush_text();
            if ev.status == "failed" {
                run.outcome = "failed".into();
                run.error = if ev.text.is_empty() { format!("{} turn failed", run.req.agent) } else { ev.text.clone() };
            } else {
                run.result_status = "DONE".into();
            }
            return true;
        }
        "error" => {
            run.outcome = "failed".into();
            run.error = cap_chars(&ev.text, 500);
        }
        _ => {}
    }
    false
}
fn interrupt_transport(run: &Run) {
    run.active.interrupt.store(true, Ordering::SeqCst);
    if let Some(record) = run.active.interrupt_record.lock().unwrap().clone() {
        write_stdin(run, &record);
    }
}
async fn run_claude(run: &mut Run) {
    let ref_id = member_ref(run);
    let session_id = if ref_id.is_empty() {
        let id = format!("{}-{}-{}-{}-{}", &uid()[..8], &uid()[..4], &uid()[..4], &uid()[..4], &hash_token(&uid())[..12]);
        save_ref(run, &id);
        id
    } else {
        String::new()
    };
    let turn = Turn {
        prompt: String::new(),
        model: String::new(),
        ref_id: ref_id.clone(),
        session_id,
        cwd: run.cwd.clone(),
        fork: false,
        mode: "ask".into(),
        effort: String::new(),
        attachments: vec![],
        session_file: String::new(),
    };
    let Some(mut argv) = turn_argv("claude", &turn, "") else {
        run.outcome = "failed".into();
        run.error = "claude executable not available".into();
        return;
    };
    // Room policy: permission-mode default (every tool asks via stdio)
    // instead of chat's acceptEdits; role prompt; no nested agent teams.
    for a in argv.iter_mut() {
        if a == "acceptEdits" {
            *a = "default".into();
        }
    }
    argv.extend(["--append-system-prompt".into(), role_prompt("claude").into(),
                 "--disallowedTools".into(), "Task".into()]);
    *run.active.interrupt_record.lock().unwrap() = Some(json!({
        "type": "control_request",
        "request_id": format!("room-interrupt-{}", &uid()[..8]),
        "request": {"subtype": "interrupt"}}).to_string());
    let mut spawned = match spawn_harness(run, &argv, &run.cwd.clone(), "ask") {
        Ok(s) => s,
        Err(e) => {
            run.outcome = "failed".into();
            run.error = e;
            return;
        }
    };
    let prompt = activation_prompt(run, false);
    write_stdin(run, &claude_user_record(&prompt, &[]));
    let answer = |run: &Run, payload: &Value, decision: &str| {
        let response = if decision == "allow" || decision == "always" {
            let mut r = json!({"behavior": "allow", "updatedInput": payload.get("input").cloned().unwrap_or_else(|| json!({}))});
            if decision == "always" {
                if let Some(s) = payload.get("permission_suggestions") {
                    if !s.is_null() {
                        r["updatedPermissions"] = s.clone();
                    }
                }
            }
            r
        } else {
            json!({"behavior": "deny", "message": "Denied by Atlas room policy/Dominic. Stay within your delegated scope; if blocked, report it."})
        };
        write_stdin(run, &json!({"type": "control_response",
            "response": {"subtype": "success", "request_id": payload.get("request_id"), "response": response}}).to_string());
    };
    loop {
        if run.deadline_exceeded() {
            run.outcome = "timed_out".into();
            run.error = format!("wall-clock hard limit {}s exceeded", wall_clock_s("claude"));
            interrupt_transport(run);
            break;
        }
        match tokio::time::timeout(Duration::from_millis(500), spawned.lines.recv()).await {
            Ok(Some(line)) => {
                let mut done = false;
                for ev in parse_claude(&line) {
                    if handle_ev(run, &ev, &answer).await {
                        done = true;
                    }
                }
                if done || !run.outcome.is_empty() && run.outcome != "failed" {
                    break;
                }
                if run.interrupted() && run.outcome.is_empty() {
                    // Give the interrupt a moment to land a result, then stop.
                    match tokio::time::timeout(Duration::from_secs(2), spawned.lines.recv()).await {
                        Ok(Some(line)) => {
                            for ev in parse_claude(&line) {
                                handle_ev(run, &ev, &answer).await;
                            }
                        }
                        _ => {}
                    }
                    break;
                }
            }
            Ok(None) => {
                if run.result_status.is_empty() && run.outcome.is_empty() {
                    if run.interrupted() {
                        run.outcome = "interrupted".into();
                    } else {
                        run.outcome = "failed".into();
                        let tail = spawned.stderr_tail.lock().unwrap().last().cloned().unwrap_or_default();
                        run.error = format!("claude process exited mid-turn{}", if tail.is_empty() { String::new() } else { format!(": {}", cap_chars(&tail, 300)) });
                    }
                }
                break;
            }
            Err(_) => {
                if run.interrupted() {
                    break;
                }
            }
        }
    }
    finish_child(run, &mut spawned);
}
fn finish_child(run: &Run, spawned: &mut Spawned) {
    // Close stdin, brief grace, then process-group TERM/KILL.
    run.active.stdin.lock().unwrap().take();
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        match spawned.child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(50)),
            _ => break,
        }
    }
    if let Some(pid) = *run.active.pid.lock().unwrap() {
        kill_group(pid, "TERM");
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match spawned.child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(50)),
                _ => break,
            }
        }
        kill_group(pid, "KILL");
    }
    let _ = spawned.child.wait();
}

/// Immutable Codex review snapshot: copy of the room tree (minus
/// .atlas-room/.git/caches), files read-only. Refuses broad folders.
fn codex_snapshot(room_id: &str, cwd: &str) -> Result<PathBuf, String> {
    let src = FsPath::new(cwd);
    if !src.is_dir() {
        return Err(format!("room folder does not exist: {cwd}"));
    }
    let dst = src.join(".atlas-room").join("codex-snapshot");
    if dst.exists() {
        // Files were chmod 0444; restore writability before removal.
        fn chmod_tree(p: &FsPath) {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o755));
            if let Ok(entries) = std::fs::read_dir(p) {
                for e in entries.flatten() {
                    chmod_tree(&e.path());
                }
            }
        }
        chmod_tree(&dst);
        std::fs::remove_dir_all(&dst).map_err(|e| format!("codex snapshot reset failed: {e}"))?;
    }
    const SKIP: [&str; 6] = [".atlas-room", ".git", "__pycache__", "node_modules", ".venv", "venv"];
    fn copy_tree(src: &FsPath, dst: &FsPath, depth: usize, budget: &mut (usize, u64)) -> Result<(), String> {
        use std::os::unix::fs::PermissionsExt;
        if depth > 24 {
            return Ok(());
        }
        std::fs::create_dir_all(dst).map_err(|e| e.to_string())?;
        for entry in std::fs::read_dir(src).map_err(|e| e.to_string())?.flatten() {
            let name = entry.file_name().to_string_lossy().to_string();
            if SKIP.contains(&name.as_str()) {
                continue;
            }
            let path = entry.path();
            let target = dst.join(&name);
            let meta = std::fs::symlink_metadata(&path).map_err(|e| e.to_string())?;
            if meta.file_type().is_symlink() {
                continue; // never follow links out of the room tree
            }
            if meta.is_dir() {
                copy_tree(&path, &target, depth + 1, budget)?;
            } else if meta.is_file() {
                budget.0 += 1;
                budget.1 += meta.len();
                if budget.0 > 5000 || budget.1 > 200 * 1024 * 1024 {
                    return Err("room folder too large for codex snapshot (>5000 files or >200MB)".into());
                }
                std::fs::copy(&path, &target).map_err(|e| e.to_string())?;
                let _ = std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o444));
            }
        }
        Ok(())
    }
    let mut budget = (0usize, 0u64);
    copy_tree(src, &dst, 0, &mut budget)?;
    let _ = room_id;
    Ok(dst)
}
async fn run_codex(run: &mut Run) {
    let snapshot = match codex_snapshot(&run.room_id, &run.cwd) {
        Ok(p) => p.to_string_lossy().into_owned(),
        Err(e) => {
            run.outcome = "failed".into();
            run.error = e;
            return;
        }
    };
    let turn = Turn {
        prompt: String::new(), model: String::new(), ref_id: String::new(),
        session_id: String::new(), cwd: snapshot.clone(), fork: false,
        mode: "ask".into(), effort: String::new(), attachments: vec![],
        session_file: String::new(),
    };
    let Some(argv) = turn_argv("codex", &turn, "app-server") else {
        run.outcome = "failed".into();
        run.error = "codex executable not available".into();
        return;
    };
    let mut spawned = match spawn_harness(run, &argv, &snapshot, "ask") {
        Ok(s) => s,
        Err(e) => {
            run.outcome = "failed".into();
            run.error = e;
            return;
        }
    };
    let mut rpc_seq: i64 = 0;
    let mut file_changes: HashMap<String, String> = HashMap::new();
    let answer = |run: &Run, payload: &Value, decision: &str| {
        write_stdin(run, &json!({"id": payload.get("rpc_id"),
            "result": codex_approval_result(payload, decision)}).to_string());
    };
    // initialize -> thread/resume|start -> turn/start, consuming events.
    let thread_params = json!({
        "cwd": snapshot, "approvalPolicy": "on-request",
        "approvalsReviewer": "user", "sandbox": "read-only",
        "developerInstructions": role_prompt("codex"),
        "config": {"mcp_servers": {}},
    });
    rpc_seq += 1;
    write_stdin(run, &json!({"id": rpc_seq, "method": "initialize",
        "params": {"clientInfo": {"name": "atlas-room", "title": "Atlas Room", "version": "1"}}}).to_string());
    let mut stage = "init";
    let mut thread_id = String::new();
    let prompt = activation_prompt(run, false);
    loop {
        if run.deadline_exceeded() {
            run.outcome = "timed_out".into();
            run.error = format!("wall-clock hard limit {}s exceeded", wall_clock_s("codex"));
            interrupt_transport(run);
            break;
        }
        match tokio::time::timeout(Duration::from_millis(500), spawned.lines.recv()).await {
            Ok(Some(line)) => {
                let obj: Value = serde_json::from_str(line.trim()).unwrap_or(Value::Null);
                // RPC responses drive the handshake stages.
                if obj.get("id").and_then(|v| v.as_i64()) == Some(rpc_seq)
                    && (obj.get("result").is_some() || obj.get("error").is_some())
                {
                    if let Some(err) = obj.get("error").and_then(|e| e.get("message")).and_then(|m| m.as_str()) {
                        if stage == "resume" {
                            stage = "start";
                            rpc_seq += 1;
                            write_stdin(run, &json!({"id": rpc_seq, "method": "thread/start", "params": thread_params}).to_string());
                            continue;
                        }
                        run.outcome = "failed".into();
                        run.error = err.to_string();
                        break;
                    }
                    match stage {
                        "init" => {
                            write_stdin(run, &json!({"method": "initialized"}).to_string());
                            let ref_id = member_ref(run);
                            rpc_seq += 1;
                            if !ref_id.is_empty() {
                                stage = "resume";
                                let mut p = thread_params.clone();
                                p["threadId"] = json!(ref_id);
                                write_stdin(run, &json!({"id": rpc_seq, "method": "thread/resume", "params": p}).to_string());
                            } else {
                                stage = "start";
                                write_stdin(run, &json!({"id": rpc_seq, "method": "thread/start", "params": thread_params}).to_string());
                            }
                        }
                        "resume" | "start" => {
                            thread_id = obj.pointer("/result/thread/id").and_then(|v| v.as_str()).unwrap_or("").to_string();
                            if thread_id.is_empty() {
                                run.outcome = "failed".into();
                                run.error = "codex app-server returned no thread id".into();
                                break;
                            }
                            save_ref(run, &thread_id);
                            stage = "turn";
                            rpc_seq += 1;
                            write_stdin(run, &json!({"id": rpc_seq, "method": "turn/start", "params": {
                                "threadId": thread_id,
                                "input": [{"type": "text", "text": prompt}],
                                "cwd": snapshot, "approvalPolicy": "on-request",
                                "approvalsReviewer": "user",
                                "sandboxPolicy": {"type": "readOnly", "networkAccess": false},
                            }}).to_string());
                        }
                        _ => {}
                    }
                    continue;
                }
                if obj.get("method").and_then(|v| v.as_str()) == Some("turn/started") {
                    if let Some(tid) = obj.pointer("/params/turn/id").and_then(|v| v.as_str()) {
                        rpc_seq += 1;
                        *run.active.interrupt_record.lock().unwrap() = Some(json!({
                            "id": rpc_seq, "method": "turn/interrupt",
                            "params": {"threadId": thread_id, "turnId": tid}}).to_string());
                    }
                }
                let mut done = false;
                for ev in parse_codex(&line, &mut file_changes) {
                    if handle_ev(run, &ev, &answer).await {
                        done = true;
                    }
                }
                if done {
                    break;
                }
                if run.interrupted() && stage == "turn" {
                    match tokio::time::timeout(Duration::from_secs(2), spawned.lines.recv()).await {
                        Ok(Some(line)) => {
                            for ev in parse_codex(&line, &mut file_changes) {
                                handle_ev(run, &ev, &answer).await;
                            }
                        }
                        _ => {}
                    }
                    break;
                }
            }
            Ok(None) => {
                if run.result_status.is_empty() && run.outcome.is_empty() {
                    if run.interrupted() {
                        run.outcome = "interrupted".into();
                    } else {
                        run.outcome = "failed".into();
                        let tail = spawned.stderr_tail.lock().unwrap().last().cloned().unwrap_or_default();
                        run.error = format!("codex app-server exited mid-turn{}", if tail.is_empty() { String::new() } else { format!(": {}", cap_chars(&tail, 300)) });
                    }
                }
                break;
            }
            Err(_) => {
                if run.interrupted() {
                    break;
                }
            }
        }
    }
    finish_child(run, &mut spawned);
}

// ---------------------------------------------------------------------------
// Hermes via Atlas proxy (service.HermesApiAdapter)
// ---------------------------------------------------------------------------

fn delegate_tool() -> Value {
    json!({"type": "function", "function": {
        "name": "atlas_delegate",
        "description": "Delegate one structured task to a room worker. This tool call is the ONLY way work is dispatched: prose never dispatches. claude takes implement|fix (single writer); codex takes review|investigate (read-only). Atlas validates scope paths, role contract and budget before dispatch; a validation error comes back as the tool result and nothing is dispatched: fix the arguments and call again (bounded retries).",
        "parameters": {
            "type": "object", "additionalProperties": false,
            "required": ["to", "type", "intent", "objective", "acceptance_criteria"],
            "properties": {
                "to": {"type": "string", "enum": ["claude", "codex"]},
                "type": {"type": "string", "enum": ["implement", "review", "investigate", "fix"]},
                "intent": {"type": "string", "maxLength": 300},
                "objective": {"type": "string"},
                "scope_files": {"type": "array", "items": {"type": "string"}},
                "forbidden_paths": {"type": "array", "items": {"type": "string"}},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "context_refs": {"type": "array", "items": {"type": "string"}},
                "output_format": {"type": "string"},
                "budget": {"type": "object", "additionalProperties": false, "properties": {
                    "max_harness_turns": {"type": "integer", "minimum": 1},
                    "max_tokens": {"type": "integer", "minimum": 1},
                    "deadline_min": {"type": "integer", "minimum": 1}}},
                "review": {"type": "object", "additionalProperties": false, "properties": {
                    "reviewer": {"type": "string", "enum": ["codex"]},
                    "max_cycles": {"type": "integer", "minimum": 1, "maximum": 3}}},
                "parent_task_id": {"type": "string"},
                "plan_id": {"type": "string"},
                "idempotency_key": {"type": "string"}
            }
        }
    }})
}
struct HttpStream {
    reader: std::io::BufReader<std::net::TcpStream>,
    chunked: bool,
    chunk_left: usize,
    done: bool,
}
impl HttpStream {
    fn read_line(&mut self) -> Option<String> {
        use std::io::BufRead;
        if self.done {
            return None;
        }
        if !self.chunked {
            let mut line = String::new();
            return match self.reader.read_line(&mut line) {
                Ok(0) | Err(_) => None,
                Ok(_) => Some(line),
            };
        }
        // Chunked: reassemble into lines across chunk boundaries.
        let mut out: Vec<u8> = Vec::new();
        loop {
            if self.chunk_left == 0 {
                let mut size_line = String::new();
                if self.reader.read_line(&mut size_line).ok()? == 0 {
                    self.done = true;
                    break;
                }
                let size = usize::from_str_radix(size_line.trim().split(';').next().unwrap_or("0"), 16).unwrap_or(0);
                if size == 0 {
                    self.done = true;
                    break;
                }
                self.chunk_left = size;
            }
            let want = self.chunk_left.min(8192);
            let mut buf = vec![0u8; want];
            let n = self.reader.read(&mut buf).ok()?;
            if n == 0 {
                self.done = true;
                break;
            }
            self.chunk_left -= n;
            out.extend_from_slice(&buf[..n]);
            if self.chunk_left == 0 {
                // Consume trailing CRLF of the chunk.
                let mut crlf = [0u8; 2];
                let _ = self.reader.read_exact(&mut crlf);
            }
            if out.contains(&b'\n') {
                break;
            }
        }
        if out.is_empty() && self.done {
            None
        } else {
            Some(String::from_utf8_lossy(&out).into_owned())
        }
    }
}
fn proxy_post_stream(body: &Value) -> Result<HttpStream, String> {
    let base = envs("ATLAS_PROXY_URL", "");
    let base = if base.trim().is_empty() { "http://127.0.0.1:8788".to_string() } else { base.trim().trim_end_matches('/').to_string() };
    let rest = base.strip_prefix("http://").ok_or_else(|| format!("room Hermes needs an http:// Atlas proxy URL, got {base}"))?;
    let (hostport, _path) = match rest.split_once('/') {
        Some((h, p)) => (h.to_string(), format!("/{p}")),
        None => (rest.to_string(), String::new()),
    };
    let addr: std::net::SocketAddr = hostport.parse()
        .or_else(|_| std::net::ToSocketAddrs::to_socket_addrs(&hostport).ok().and_then(|mut i| i.next()).ok_or(()))
        .map_err(|_| format!("cannot resolve Atlas proxy address {hostport}"))?;
    let stream = std::net::TcpStream::connect_timeout(&addr, Duration::from_secs(10))
        .map_err(|e| format!("Atlas proxy unreachable at {base}: {e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(30)));
    let payload = body.to_string();
    let mut writer = stream.try_clone().map_err(|e| e.to_string())?;
    let request = format!(
        "POST /v1/chat/completions HTTP/1.1\r\nHost: {hostport}\r\nAuthorization: Bearer atlas-local-dummy\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
        payload.len()
    );
    writer.write_all(request.as_bytes()).map_err(|e| format!("Atlas proxy write failed: {e}"))?;
    let mut reader = std::io::BufReader::new(stream);
    use std::io::BufRead;
    let mut status = String::new();
    reader.read_line(&mut status).map_err(|e| format!("Atlas proxy read failed: {e}"))?;
    let code: u32 = status.split_whitespace().nth(1).and_then(|s| s.parse().ok()).unwrap_or(0);
    let mut chunked = false;
    loop {
        let mut line = String::new();
        if reader.read_line(&mut line).map_err(|e| e.to_string())? == 0 || line == "\r\n" || line == "\n" {
            break;
        }
        if line.to_lowercase().starts_with("transfer-encoding:") && line.to_lowercase().contains("chunked") {
            chunked = true;
        }
    }
    if code != 200 {
        let mut rest = String::new();
        let _ = reader.read_to_string(&mut rest);
        return Err(format!("Atlas proxy returned HTTP {code}: {}", cap_chars(rest.trim(), 300)));
    }
    Ok(HttpStream { reader, chunked, chunk_left: 0, done: false })
}
async fn run_hermes(run: &mut Run) {
    let model = envs("ATLAS_ROOM_HERMES_MODEL", "");
    let model = if model.trim().is_empty() { "meta/muse-ember-1.1:free".to_string() } else { model.trim().to_string() };
    let prompt = activation_prompt(run, true);
    let mut messages = vec![
        json!({"role": "system", "content": role_prompt("hermes")}),
        json!({"role": "user", "content": prompt}),
    ];
    let mut final_text = String::new();
    for _round in 0..4 {
        if run.interrupted() {
            run.outcome = "interrupted".into();
            return;
        }
        if run.deadline_exceeded() {
            run.outcome = "timed_out".into();
            run.error = format!("wall-clock hard limit {}s exceeded", wall_clock_s("hermes"));
            return;
        }
        let body = json!({"model": model, "messages": messages,
                          "tools": [delegate_tool()], "stream": true});
        // Blocking socket IO on a worker thread; lines via channel so
        // interrupt/deadline stay responsive.
        let (tx, mut rx) = tokio::sync::mpsc::channel::<Result<String, String>>(256);
        std::thread::spawn(move || {
            match proxy_post_stream(&body) {
                Ok(mut stream) => {
                    let mut pending = String::new();
                    while let Some(chunk) = stream.read_line() {
                        pending.push_str(&chunk);
                        while let Some(idx) = pending.find('\n') {
                            let line: String = pending.drain(..=idx).collect();
                            if tx.blocking_send(Ok(line)).is_err() {
                                return;
                            }
                        }
                    }
                    if !pending.is_empty() {
                        let _ = tx.blocking_send(Ok(pending));
                    }
                }
                Err(e) => {
                    let _ = tx.blocking_send(Err(e));
                }
            }
        });
        let mut calls: std::collections::BTreeMap<i64, Value> = std::collections::BTreeMap::new();
        let mut round_text = String::new();
        let mut stream_err = String::new();
        loop {
            match tokio::time::timeout(Duration::from_millis(500), rx.recv()).await {
                Ok(Some(Ok(line))) => {
                    let line = line.trim();
                    let Some(data) = line.strip_prefix("data:") else { continue };
                    let data = data.trim();
                    if data == "[DONE]" {
                        break;
                    }
                    let Ok(chunk) = serde_json::from_str::<Value>(data) else { continue };
                    if let Some(usage) = chunk.get("usage") {
                        let i = usage.get("prompt_tokens").and_then(|v| v.as_i64()).unwrap_or(0);
                        let o = usage.get("completion_tokens").and_then(|v| v.as_i64()).unwrap_or(0);
                        if i > 0 || o > 0 {
                            run.usage(i, o);
                        }
                    }
                    let delta = &chunk["choices"][0]["delta"];
                    let think = delta.get("reasoning_content").and_then(|v| v.as_str())
                        .or_else(|| delta.get("reasoning").and_then(|v| v.as_str())).unwrap_or("");
                    if !think.is_empty() {
                        run.thinking(think);
                    }
                    let piece = delta.get("content").and_then(|v| v.as_str()).unwrap_or("");
                    if !piece.is_empty() {
                        round_text.push_str(piece);
                        run.text_delta(piece);
                    }
                    if let Some(tcs) = delta.get("tool_calls").and_then(|v| v.as_array()) {
                        for tc in tcs {
                            let idx = tc.get("index").and_then(|v| v.as_i64()).unwrap_or(0);
                            let slot = calls.entry(idx).or_insert_with(|| json!({
                                "id": "", "type": "function",
                                "function": {"name": "", "arguments": ""}}));
                            if let Some(id) = tc.get("id").and_then(|v| v.as_str()) {
                                if !id.is_empty() {
                                    slot["id"] = json!(id);
                                }
                            }
                            if let Some(name) = tc.pointer("/function/name").and_then(|v| v.as_str()) {
                                if !name.is_empty() {
                                    slot["function"]["name"] = json!(name);
                                }
                            }
                            if let Some(args) = tc.pointer("/function/arguments").and_then(|v| v.as_str()) {
                                let cur = slot["function"]["arguments"].as_str().unwrap_or("").to_string();
                                slot["function"]["arguments"] = json!(format!("{cur}{args}"));
                            }
                        }
                    }
                }
                Ok(Some(Err(e))) => {
                    stream_err = e;
                    break;
                }
                Ok(None) => break,
                Err(_) => {
                    if run.interrupted() {
                        run.outcome = "interrupted".into();
                        return;
                    }
                    if run.deadline_exceeded() {
                        run.outcome = "timed_out".into();
                        run.error = format!("wall-clock hard limit {}s exceeded", wall_clock_s("hermes"));
                        return;
                    }
                }
            }
        }
        run.flush_text();
        if !stream_err.is_empty() {
            run.outcome = "failed".into();
            run.error = stream_err;
            return;
        }
        if !round_text.is_empty() {
            final_text = round_text.clone();
        }
        if calls.is_empty() {
            break;
        }
        let call_list: Vec<Value> = calls.into_values().collect();
        messages.push(json!({"role": "assistant",
            "content": if round_text.is_empty() { Value::Null } else { json!(round_text) },
            "tool_calls": call_list}));
        for call in &call_list {
            let name = call.pointer("/function/name").and_then(|v| v.as_str()).unwrap_or("");
            let result = if name == "atlas_delegate" {
                let mut env: Value = serde_json::from_str(call.pointer("/function/arguments").and_then(|v| v.as_str()).unwrap_or("{}"))
                    .unwrap_or_else(|_| json!({}));
                if env.get("from").is_none() {
                    env["from"] = json!("hermes");
                }
                if !run.tool_event("atlas_delegate", &env) {
                    run.handle_delegation(&env)
                } else {
                    run.handle_delegation(&env)
                }
            } else {
                json!({"ok": false, "errors": [format!("tool {name} is not available in the room; only atlas_delegate")]})
            };
            messages.push(json!({"role": "tool",
                "tool_call_id": call.get("id").cloned().unwrap_or_else(|| json!("")),
                "content": cap_chars(&result.to_string(), 2000)}));
        }
        messages.push(json!({"role": "system", "content":
            "Delegation dispatched and already shown in the room. Reply with at most one short sentence, or nothing. No task ids, no recap of what you sent."}));
        if !run.outcome.is_empty() {
            return;
        }
    }
    let _ = final_text;
    run.result_status = "DONE".into();
}

// ---------------------------------------------------------------------------
// Checkpoints (checkpoints.py): git tree refs / snapshot manifests
// ---------------------------------------------------------------------------

fn git(cwd: &str, args: &[&str], index_file: Option<&FsPath>) -> Result<String, String> {
    let mut cmd = Command::new("git");
    cmd.arg("-C").arg(cwd).args(args)
        .env("GIT_CONFIG_NOSYSTEM", "1")
        .env("GIT_TERMINAL_PROMPT", "0")
        .env("GIT_AUTHOR_NAME", "Atlas Room")
        .env("GIT_AUTHOR_EMAIL", "atlas-room@localhost")
        .env("GIT_COMMITTER_NAME", "Atlas Room")
        .env("GIT_COMMITTER_EMAIL", "atlas-room@localhost")
        .stdin(Stdio::null()).stdout(Stdio::piped()).stderr(Stdio::piped());
    if let Some(idx) = index_file {
        cmd.env("GIT_INDEX_FILE", idx);
    }
    let out = cmd.output().map_err(|e| format!("git not available: {e}"))?;
    if out.status.success() {
        Ok(String::from_utf8_lossy(&out.stdout).trim().to_string())
    } else {
        Err(format!("git {} failed: {}", args.first().unwrap_or(&""),
                    cap_chars(String::from_utf8_lossy(&out.stderr).trim(), 400)))
    }
}
fn is_git_repo(cwd: &str) -> bool {
    FsPath::new(cwd).is_dir()
        && git(cwd, &["rev-parse", "--is-inside-work-tree"], None).map(|s| s == "true").unwrap_or(false)
}
fn repo_root(cwd: &str) -> String {
    git(cwd, &["rev-parse", "--show-toplevel"], None).unwrap_or_else(|_| cwd.to_string())
}
fn capture_tree(cwd: &str) -> Result<String, String> {
    let root = repo_root(cwd);
    let tmp = std::env::temp_dir().join(format!("atlas-room-index-{}", uid()));
    std::fs::create_dir_all(&tmp).map_err(|e| e.to_string())?;
    let index = tmp.join("index");
    let result = (|| {
        git(&root, &["add", "-A"], Some(&index))?;
        git(&root, &["write-tree"], Some(&index))
    })();
    let _ = std::fs::remove_dir_all(&tmp);
    result
}
fn snapshot_manifest(cwd: &str) -> Result<Map<String, Value>, String> {
    const SKIP: [&str; 9] = [".git", "__pycache__", "node_modules", ".venv", "venv", ".atlas-room", ".cache", ".local", ".npm"];
    fn walk(root: &FsPath, dir: &FsPath, out: &mut Map<String, Value>, total: &mut u64) -> Result<(), String> {
        for entry in std::fs::read_dir(dir).map_err(|e| e.to_string())?.flatten() {
            let name = entry.file_name().to_string_lossy().to_string();
            let path = entry.path();
            let meta = std::fs::symlink_metadata(&path).map_err(|e| e.to_string())?;
            if meta.is_dir() {
                if !SKIP.contains(&name.as_str()) {
                    walk(root, &path, out, total)?;
                }
                continue;
            }
            let rel = path.strip_prefix(root).unwrap_or(&path).to_string_lossy().replace('\\', "/");
            if meta.file_type().is_symlink() {
                let target = std::fs::read_link(&path).map(|p| p.to_string_lossy().into_owned()).unwrap_or_default();
                out.insert(rel, json!({"type": "symlink", "target": target}));
                continue;
            }
            if !meta.is_file() {
                continue;
            }
            let data = std::fs::read(&path).unwrap_or_default();
            *total += data.len() as u64;
            if out.len() >= 5000 || *total > 200 * 1024 * 1024 {
                return Err("folder too large for snapshot checkpoint (>5000 files or >200MB); initialise git for checkpoints here".into());
            }
            out.insert(rel, json!({"type": "file", "size": data.len(),
                "sha256": Sha256::digest(&data).iter().map(|b| format!("{b:02x}")).collect::<String>()}));
        }
        Ok(())
    }
    let mut out = Map::new();
    let mut total = 0u64;
    walk(FsPath::new(cwd), FsPath::new(cwd), &mut out, &mut total)?;
    Ok(out)
}
fn manifest_hash(manifest: &Map<String, Value>) -> String {
    hash_token(&canonical_json(&Value::Object(manifest.clone())))
}
fn checkpoint_store_dir(cfg: &Cfg, room_id: &str) -> PathBuf {
    cfg.data.join("room-checkpoints").join(room_id)
}
/// Capture + record a checkpoint. Returns the checkpoint row JSON.
fn create_checkpoint(cfg: &Cfg, room_id: &str, cwd: &str, task_id: Option<&str>, label: &str, created_by: &str) -> Result<Value, String> {
    if !FsPath::new(cwd).is_dir() {
        return Err(format!("checkpoint cwd does not exist: {cwd}"));
    }
    let cp_id = format!("cp_{}", &hash_token(&uid())[..16]);
    let (kind, reference, diff_stats) = if is_git_repo(cwd) {
        let root = repo_root(cwd);
        let tree = capture_tree(&root)?;
        let base = git(&root, &["rev-parse", "--verify", "HEAD"], None).unwrap_or_default();
        let message = format!("atlas room checkpoint {cp_id}\n\nroom: {room_id}\ntask: {}\nagent: {created_by}\nlabel: {label}\n", task_id.unwrap_or(""));
        let mut args: Vec<&str> = vec!["commit-tree", &tree];
        if !base.is_empty() {
            args.extend(["-p", &base]);
        }
        args.extend(["-m", &message]);
        let commit = git(&root, &args, None)?;
        let safe_room: String = room_id.chars().map(|c| if c.is_alphanumeric() || c == '-' || c == '_' { c } else { '-' }).take(64).collect();
        let reference = format!("refs/atlas/room/{safe_room}/{cp_id}");
        git(&root, &["update-ref", &reference, &commit], None)?;
        let base_tree = if base.is_empty() { String::new() } else {
            git(&root, &["rev-parse", &format!("{base}^{{tree}}")], None).unwrap_or_default()
        };
        let stats = if base_tree.is_empty() || base_tree == tree {
            json!({"files_changed": 0, "insertions": 0, "deletions": 0, "files": [],
                   "tree": tree, "commit": commit, "base": base, "cwd": root})
        } else {
            let numstat = git(&root, &["diff", "--numstat", &base_tree, &tree], None).unwrap_or_default();
            let mut files = Vec::new();
            let (mut ins, mut dels) = (0i64, 0i64);
            for line in numstat.lines() {
                let parts: Vec<&str> = line.split('\t').collect();
                if parts.len() >= 3 {
                    ins += parts[0].parse::<i64>().unwrap_or(0);
                    dels += parts[1].parse::<i64>().unwrap_or(0);
                    files.push(json!(parts[2]));
                }
            }
            json!({"files_changed": files.len(), "insertions": ins, "deletions": dels,
                   "files": files.iter().take(200).cloned().collect::<Vec<_>>(),
                   "tree": tree, "commit": commit, "base": base, "cwd": root})
        };
        ("git", reference, stats)
    } else {
        let manifest = snapshot_manifest(cwd)?;
        let dest = checkpoint_store_dir(cfg, room_id).join(&cp_id);
        for (rel, entry) in &manifest {
            if entry.get("type").and_then(|v| v.as_str()) != Some("file") {
                continue;
            }
            let target = dest.join("files").join(rel);
            if let Some(parent) = target.parent() {
                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
            std::fs::copy(FsPath::new(cwd).join(rel), &target).map_err(|e| e.to_string())?;
        }
        std::fs::create_dir_all(&dest).map_err(|e| e.to_string())?;
        std::fs::write(dest.join("manifest.json"), Value::Object(manifest.clone()).to_string())
            .map_err(|e| e.to_string())?;
        let files: Vec<Value> = manifest.keys().take(200).map(|k| json!(k)).collect();
        ("snapshot", dest.to_string_lossy().into_owned(),
         json!({"files_changed": manifest.len(), "insertions": 0, "deletions": 0,
                "files": files, "tree": manifest_hash(&manifest), "cwd": cwd}))
    };
    room_schema(cfg);
    let _ = conn(cfg).execute(
        "INSERT INTO room_checkpoint(id,room_id,task_id,ref,kind,diff_stats,summary,created_by,rollback_state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        params![cp_id, room_id, task_id.unwrap_or(""), reference, kind, diff_stats.to_string(), label, created_by, "available", now()],
    );
    Ok(json!({"id": cp_id, "room_id": room_id, "task_id": task_id, "ref": reference,
              "kind": kind, "diff_stats": diff_stats, "summary": label,
              "created_by": created_by, "rollback_state": "available", "created_at": now()}))
}
fn tree_fingerprint(cwd: &str) -> Result<String, String> {
    if is_git_repo(cwd) {
        capture_tree(&repo_root(cwd))
    } else {
        Ok(manifest_hash(&snapshot_manifest(cwd)?))
    }
}
/// Execute an approved rollback: pre-rollback checkpoint first, restore
/// exact tree, verify fingerprint. Refused while an agent holds the floor.
fn execute_rollback(cfg: &Cfg, room: &Value, checkpoint: &Value) -> Result<Value, String> {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("");
    let cwd = room_cwd(room);
    let st = state_for(cfg, room_id);
    if st.lock().unwrap().active.is_some() {
        return Err("rollback refused while an agent holds the floor; interrupt first (§2.5.2)".into());
    }
    let cp_id = checkpoint.get("id").and_then(|v| v.as_str()).unwrap_or("");
    let kind = checkpoint.get("kind").and_then(|v| v.as_str()).unwrap_or("git");
    let reference = checkpoint.get("ref").and_then(|v| v.as_str()).unwrap_or("");
    let stats = checkpoint.get("diff_stats").cloned().unwrap_or_else(|| json!({}));
    let target_tree = stats.get("tree").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let pre = create_checkpoint(cfg, room_id, &cwd, checkpoint.get("task_id").and_then(|v| v.as_str()),
                                &format!("pre-rollback to {cp_id}"), "system")?;
    let pre_id = pre.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    if kind == "git" {
        let root = repo_root(&cwd);
        let tree = if target_tree.is_empty() {
            git(&root, &["rev-parse", &format!("{reference}^{{tree}}")], None)?
        } else {
            target_tree.clone()
        };
        let current_tree = capture_tree(&root)?;
        let current_files: HashSet<String> = git(&root, &["ls-tree", "-r", "--name-only", &current_tree], None)?
            .lines().map(|s| s.to_string()).collect();
        let target_files: HashSet<String> = git(&root, &["ls-tree", "-r", "--name-only", &tree], None)?
            .lines().map(|s| s.to_string()).collect();
        for rel in current_files.difference(&target_files) {
            let path = FsPath::new(&root).join(rel);
            let _ = std::fs::remove_file(&path);
            let mut parent = path.parent().map(|p| p.to_path_buf());
            while let Some(dir) = parent {
                if dir == FsPath::new(&root) || std::fs::remove_dir(&dir).is_err() {
                    break;
                }
                parent = dir.parent().map(|p| p.to_path_buf());
            }
        }
        let tmp = std::env::temp_dir().join(format!("atlas-room-index-{}", uid()));
        std::fs::create_dir_all(&tmp).map_err(|e| e.to_string())?;
        let index = tmp.join("index");
        let result = (|| {
            git(&root, &["read-tree", &tree], Some(&index))?;
            git(&root, &["checkout-index", "-f", "-a"], Some(&index))?;
            git(&root, &["read-tree", &tree], None)
        })();
        let _ = std::fs::remove_dir_all(&tmp);
        result?;
    } else {
        let store = FsPath::new(reference);
        let manifest_text = std::fs::read_to_string(store.join("manifest.json"))
            .map_err(|e| format!("checkpoint snapshot manifest unreadable: {e}"))?;
        let manifest: Value = serde_json::from_str(&manifest_text).map_err(|e| e.to_string())?;
        let manifest = manifest.as_object().cloned().unwrap_or_default();
        let current = snapshot_manifest(&cwd)?;
        for rel in current.keys() {
            if !manifest.contains_key(rel) {
                let _ = std::fs::remove_file(FsPath::new(&cwd).join(rel));
            }
        }
        for (rel, entry) in &manifest {
            let dest = FsPath::new(&cwd).join(rel);
            if let Some(parent) = dest.parent() {
                std::fs::create_dir_all(parent).map_err(|e| e.to_string())?;
            }
            if entry.get("type").and_then(|v| v.as_str()) == Some("symlink") {
                let _ = std::fs::remove_file(&dest);
                #[cfg(unix)]
                let _ = std::os::unix::fs::symlink(entry.get("target").and_then(|v| v.as_str()).unwrap_or(""), &dest);
            } else {
                std::fs::copy(store.join("files").join(rel), &dest).map_err(|e| e.to_string())?;
            }
        }
    }
    let after = tree_fingerprint(&cwd).unwrap_or_default();
    let verified = !target_tree.is_empty() && after == target_tree;
    let _ = conn(cfg).execute(
        "UPDATE room_checkpoint SET rollback_state=? WHERE id=?",
        params![if verified { "rolled_back" } else { "rollback_mismatch" }, cp_id],
    );
    Ok(json!({"ok": verified, "target_checkpoint": cp_id,
              "pre_rollback_checkpoint": pre_id, "tree_after": after,
              "verified": verified,
              "restore_offer": if verified { Value::Null } else {
                  json!(format!("tree mismatch after rollback; restore from pre-rollback checkpoint {pre_id}")) }}))
}

// ---------------------------------------------------------------------------
// Activation lifecycle + finish routing (dispatcher._run_activation /
// _finish_activation / _handle_verdict)
// ---------------------------------------------------------------------------

async fn run_activation(cfg: &Cfg, room: &Value, st: &Arc<Mutex<RoomState>>, req: Req) {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let cwd = room_cwd(room);
    if !claim_idempotency(cfg, &req.idem) {
        post(cfg, &room_id, "system", "system_note",
             &format!("Duplicate dispatch suppressed (idempotency {}).", req.idem),
             req.task_id.as_deref(), Some(&req.chain_id), json!({}));
        return;
    }
    st.lock().unwrap().breakers.entry(req.agent.clone()).or_default().allow();
    let task = req.task_id.as_deref().and_then(|id| get_task(cfg, id));
    let active = Arc::new(Active {
        req: req.clone(),
        interrupt: Arc::new(AtomicBool::new(false)),
        interrupt_reason: Arc::new(Mutex::new(String::new())),
        pid: Arc::new(Mutex::new(None)),
        stdin: Arc::new(Mutex::new(None)),
        interrupt_record: Arc::new(Mutex::new(None)),
        done: Arc::new(tokio::sync::Notify::new()),
        finished: Arc::new(AtomicBool::new(false)),
    });
    {
        let mut guard = st.lock().unwrap();
        guard.active = Some(active.clone());
        let e = guard.live.entry(req.agent.clone()).or_default();
        *e = Live { status: "thinking".into(), started_at: now(), updated_at: now(), ..Default::default() };
    }
    if task.is_some() && ["delegation", "review", "fix"].contains(&req.kind.as_str()) {
        set_task_state(cfg, st, req.task_id.as_deref().unwrap_or(""), "in_progress", "", "", "", &json!([]));
    }
    set_member_status(cfg, &room_id, &req.agent, "active");
    // Checkpoint before a Claude write activation so the room can roll
    // back exactly what the single writer is about to touch.
    let mut pre_checkpoint: Option<Value> = None;
    if req.agent == "claude" && ["delegation", "fix", "human"].contains(&req.kind.as_str()) {
        match create_checkpoint(cfg, &room_id, &cwd, req.task_id.as_deref(),
                                &format!("before {} activation", req.kind), "system") {
            Ok(cp) => {
                post(cfg, &room_id, "system", "system_note",
                     &format!("Checkpoint {} captured before Claude activation.", cp.get("id").and_then(|v| v.as_str()).unwrap_or("")),
                     req.task_id.as_deref(), Some(&req.chain_id),
                     json!({"card": "checkpoint", "checkpoint_id": cp.get("id")}));
                pre_checkpoint = Some(cp);
            }
            Err(e) => {
                post(cfg, &room_id, "system", "system_note",
                     &format!("Checkpoint before Claude activation failed: {e}"),
                     req.task_id.as_deref(), Some(&req.chain_id), json!({"card": "checkpoint_failed"}));
            }
        }
    }
    let mut run = Run {
        cfg: cfg.clone(),
        room: room.clone(),
        room_id: room_id.clone(),
        cwd: cwd.clone(),
        st: st.clone(),
        req: req.clone(),
        task,
        active: active.clone(),
        text_buf: String::new(),
        text_parts: Vec::new(),
        tool_calls: 0,
        tokens_in: 0,
        tokens_out: 0,
        delegations: 0,
        outcome: String::new(),
        error: String::new(),
        result_status: String::new(),
        verdict: String::new(),
        findings: json!([]),
        started: Instant::now(),
        warned_wall: false,
    };
    match req.agent.as_str() {
        "hermes" => run_hermes(&mut run).await,
        "claude" => run_claude(&mut run).await,
        "codex" => run_codex(&mut run).await,
        other => {
            run.outcome = "failed".into();
            run.error = format!("unknown room agent {other}");
        }
    }
    run.flush_text();
    let wall_ms = run.started.elapsed().as_millis() as i64;
    if req.agent == "claude" && pre_checkpoint.is_some() {
        if let Ok(cp) = create_checkpoint(cfg, &room_id, &cwd, req.task_id.as_deref(),
                                          &format!("after {} activation", req.kind), "claude") {
            post(cfg, &room_id, "system", "system_note",
                 &format!("Checkpoint {} captured after Claude activation.", cp.get("id").and_then(|v| v.as_str()).unwrap_or("")),
                 req.task_id.as_deref(), Some(&req.chain_id),
                 json!({"card": "checkpoint", "checkpoint_id": cp.get("id")}));
        }
    }
    {
        let mut guard = st.lock().unwrap();
        guard.active = None;
        if let Some(e) = guard.live.get_mut(&req.agent) {
            *e = Live { status: "idle".into(), updated_at: now(), ..Default::default() };
        }
    }
    set_member_status(cfg, &room_id, &req.agent, "idle");
    finish_activation(&mut run);
    if let Some(mut chain) = chain_by_id(st, &req.chain_id) {
        chain.harness_turns += run.tool_calls;
        chain.tokens += run.tokens_in + run.tokens_out;
        update_chain(cfg, st, &chain);
    }
    ledger(cfg, &room_id, &req.chain_id, "result", &req.agent, req.task_id.as_deref(),
           run.tokens_in, run.tokens_out, run.tool_calls, wall_ms,
           if run.outcome.is_empty() { &run.result_status } else { &run.outcome }, 0);
    append_event(cfg, &room_id, &req.agent, req.task_id.as_deref(), &req.chain_id,
                 "done", "", if run.outcome.is_empty() { &run.result_status } else { &run.outcome },
                 &run.error, json!({"tool_calls": run.tool_calls, "tokens_in": run.tokens_in, "tokens_out": run.tokens_out}));
    active.finished.store(true, Ordering::SeqCst);
    active.done.notify_waiters();
}
fn finish_activation(run: &mut Run) {
    let cfg = run.cfg.clone();
    let st = run.st.clone();
    let room_id = run.room_id.clone();
    let req = run.req.clone();
    let task = req.task_id.as_deref().and_then(|id| get_task(&cfg, id));
    let partial = run.text_parts.join("\n");
    if run.outcome.is_empty() && run.result_status.is_empty() {
        run.outcome = "no_status".into();
        run.error = "activation ended without machine-readable status".into();
    }
    let outcome = if run.outcome.is_empty() { run.result_status.clone() } else { run.outcome.clone() };
    let delegated = ["delegation", "review", "fix"].contains(&req.kind.as_str()) && task.is_some();
    let interrupt_reason = run.active.interrupt_reason.lock().unwrap().clone();
    // Interrupted / killed: persist partial, never route follow-ups.
    if outcome == "interrupted" || !interrupt_reason.is_empty() {
        let reason = if interrupt_reason.is_empty() { run.error.clone() } else { interrupt_reason };
        if let Some(tid) = &req.task_id {
            if task.is_some() {
                set_task_state(&cfg, &st, tid, "blocked", &reason, &partial, "", &json!([]));
            }
        }
        system_card(&cfg, &room_id, "interrupted",
                    &format!("{} activation interrupted ({reason}); partial output persisted, task state preserved on the board.", req.agent),
                    Some(&req.chain_id), req.task_id.as_deref(), json!({"partial": partial}));
        return;
    }
    if ["failed", "no_status", "contract_violation", "approval_denied", "delegation_unavailable"].contains(&outcome.as_str()) {
        let opened = st.lock().unwrap().breakers.entry(req.agent.clone()).or_default().record_failure();
        if let Some(tid) = &req.task_id {
            if task.is_some() {
                set_task_state(&cfg, &st, tid,
                               if outcome == "delegation_unavailable" { "blocked" } else { "failed" },
                               &run.error, &partial, "", &json!([]));
            }
        }
        if req.agent == "hermes" {
            st.lock().unwrap().failed.insert("hermes".into(), run.error.clone());
            pause_chain(&cfg, &st, &room_id, &req.chain_id, "hermes_failed",
                        &format!("Hermes failed ({}). Board and pending tasks intact; workers will not message each other. Direct @claude/@codex still works; recover Hermes to resume coordination.", run.error),
                        req.task_id.as_deref());
        } else {
            system_card(&cfg, &room_id, "agent_failed",
                        &format!("{} activation {outcome}: {}", req.agent, run.error),
                        Some(&req.chain_id), req.task_id.as_deref(), json!({}));
            if delegated && chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
                if let Some(t) = &task {
                    wake_hermes(&cfg, &st, &room_id, &req,
                                format!("{} failed on task {}: {}", req.agent, t.get("id").and_then(|v| v.as_str()).unwrap_or(""), run.error));
                }
            }
        }
        if opened {
            system_card(&cfg, &room_id, "circuit_open",
                        &format!("Circuit breaker opened for {} (5 failures/60s); cooldown 30s, then one probe.", req.agent),
                        Some(&req.chain_id), None, json!({}));
        }
        return;
    }
    if ["timed_out", "harness_cap", "repeat_loop"].contains(&outcome.as_str()) {
        if let Some(tid) = &req.task_id {
            if task.is_some() {
                set_task_state(&cfg, &st, tid,
                               if outcome == "timed_out" { "timed_out" } else { "blocked" },
                               &run.error, &partial, "", &json!([]));
            }
        }
        system_card(&cfg, &room_id, "cap_hit",
                    &format!("{} activation stopped: {}. Partial result preserved. Resume (raised budget) / Redirect / Stop.", req.agent, run.error),
                    Some(&req.chain_id), req.task_id.as_deref(),
                    json!({"options": ["resume_raised_budget", "redirect", "stop"], "reason": outcome, "partial": partial}));
        if outcome == "repeat_loop" {
            pause_chain(&cfg, &st, &room_id, &req.chain_id, "repeat_loop",
                        "Repeat detection fired; chain paused instead of looping.", req.task_id.as_deref());
            return;
        }
        if outcome == "harness_cap" {
            if let Some(tid) = &req.task_id {
                let hits = {
                    let mut guard = st.lock().unwrap();
                    let h = guard.harness_cap_hits.entry(tid.clone()).or_insert(0);
                    *h += 1;
                    *h
                };
                if hits >= 2 {
                    pause_chain(&cfg, &st, &room_id, &req.chain_id, "no_progress",
                                "Harness-turn cap burned twice on the same task; line terminated and escalated.", Some(tid));
                    return;
                }
            }
        }
        if delegated && chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
            if let Some(t) = &task {
                wake_hermes(&cfg, &st, &room_id, &req,
                            format!("{} stopped on task {}: {}", req.agent, t.get("id").and_then(|v| v.as_str()).unwrap_or(""), run.error));
            }
        }
        return;
    }
    // Success path.
    st.lock().unwrap().breakers.entry(req.agent.clone()).or_default().record_success();
    if req.agent == "hermes" {
        st.lock().unwrap().failed.remove("hermes");
    }
    let summary = cap_chars(&partial, 4000);
    if req.agent == "codex" {
        run.verdict = verdict_of(&partial);
    }
    // Repeat output across activations.
    let repeat_key = format!("{}:{}:{}", req.chain_id, req.agent,
                             if req.agent == "hermes" { "" } else { req.task_id.as_deref().unwrap_or("") });
    let repeated = {
        let mut guard = st.lock().unwrap();
        if summary.trim().is_empty() {
            false
        } else {
            let hash = content_hash(&summary);
            let entry = guard.last_output.entry(repeat_key).or_insert_with(|| (hash.clone(), 0));
            if entry.0 == hash {
                entry.1 += 1;
            } else {
                *entry = (hash, 1);
            }
            entry.1 >= 2
        }
    };
    if repeated {
        if let Some(tid) = &req.task_id {
            if task.is_some() {
                set_task_state(&cfg, &st, tid, "blocked", "repeat_output", &summary, "", &json!([]));
            }
        }
        pause_chain(&cfg, &st, &room_id, &req.chain_id, "repeat_loop",
                    &format!("{} repeated identical output; chain paused and surfaced instead of looping.", req.agent),
                    req.task_id.as_deref());
        return;
    }
    match run.result_status.as_str() {
        "NEEDS_HUMAN" => {
            if let Some(tid) = &req.task_id {
                if task.is_some() {
                    set_task_state(&cfg, &st, tid, "blocked", "needs_human", &summary, "", &json!([]));
                }
            }
            pause_chain(&cfg, &st, &room_id, &req.chain_id, "needs_human",
                        &format!("{} needs Dominic: {summary}", req.agent), req.task_id.as_deref());
        }
        "BLOCKED" => {
            if let Some(tid) = &req.task_id {
                if task.is_some() {
                    set_task_state(&cfg, &st, tid, "blocked", &summary, &summary, "", &json!([]));
                }
            }
            if delegated && chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
                if let Some(t) = &task {
                    wake_hermes(&cfg, &st, &room_id, &req,
                                format!("{} blocked on task {}: {summary}", req.agent, t.get("id").and_then(|v| v.as_str()).unwrap_or("")));
                }
            } else if req.agent == "hermes" {
                pause_chain(&cfg, &st, &room_id, &req.chain_id, "blocked",
                            &format!("Hermes blocked: {summary}"), None);
            }
        }
        "HANDOFF" => {
            if delegated && chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
                if let Some(t) = &task {
                    wake_hermes(&cfg, &st, &room_id, &req,
                                format!("{} handed off task {}: {summary}", req.agent, t.get("id").and_then(|v| v.as_str()).unwrap_or("")));
                }
            }
        }
        _ => {
            // DONE
            if req.agent == "hermes" || !delegated {
                return;
            }
            let Some(task) = task else { return };
            let task_id = task.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
            let task_type = task.get("type").and_then(|v| v.as_str()).unwrap_or("").to_string();
            let cycle = task.get("cycle").and_then(|v| v.as_i64()).unwrap_or(1).max(1);
            if req.kind == "review" || (task_type == "review" && req.agent == "codex") {
                handle_verdict(run, &task, &summary);
                return;
            }
            let env = task_envelope(&task);
            let review = env.get("review").cloned().unwrap_or(Value::Null);
            if (review.get("reviewer").and_then(|v| v.as_str()) == Some("codex") || task_type == "review")
                && req.agent == "claude"
            {
                set_task_state(&cfg, &st, &task_id, "verifying", "", &summary, "", &json!([]));
                st.lock().unwrap().queue.push_back(Req {
                    agent: "codex".into(), kind: "review".into(), chain_id: req.chain_id.clone(),
                    prompt: format!("Review task {task_id} cycle {cycle}: {summary}"),
                    envelope: Some(env), task_id: Some(task_id.clone()), cycle, attempt: req.attempt,
                    idem: format!("{room_id}:{task_id}:{cycle}:{}:review", req.attempt),
                });
                return;
            }
            set_task_state(&cfg, &st, &task_id, "approved", "", &summary, "", &json!([]));
            if chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
                wake_hermes(&cfg, &st, &room_id, &req,
                            format!("{} completed task {task_id}: {summary}", req.agent));
            }
        }
    }
}
fn handle_verdict(run: &mut Run, task: &Value, summary: &str) {
    let cfg = run.cfg.clone();
    let st = run.st.clone();
    let room_id = run.room_id.clone();
    let req = run.req.clone();
    let task_id = task.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let cycle = task.get("cycle").and_then(|v| v.as_i64()).unwrap_or(1).max(1);
    let env = task_envelope(task);
    let (_, _, cap) = room_budgets(&run.room);
    let max_cycles = env.pointer("/review/max_cycles").and_then(|v| v.as_i64()).unwrap_or(cap).min(cap);
    let verdict = run.verdict.clone();
    if verdict == "pass" {
        set_task_state(&cfg, &st, &task_id, "approved", "", summary, "pass", &run.findings);
        if chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
            wake_hermes(&cfg, &st, &room_id, &req,
                        format!("Codex verdict PASS on task {task_id} (cycle {cycle}): {summary}"));
        }
        return;
    }
    if verdict != "fail" {
        set_task_state(&cfg, &st, &task_id, "blocked", "verdict_missing", summary, "", &json!([]));
        pause_chain(&cfg, &st, &room_id, &req.chain_id, "verdict_missing",
                    "Codex review returned no pass/fail verdict; escalated rather than guessing.", Some(&task_id));
        return;
    }
    set_task_state(&cfg, &st, &task_id, "verifying", "", summary, "fail", &run.findings);
    if cycle >= max_cycles {
        set_task_state(&cfg, &st, &task_id, "blocked",
                       &format!("review cycles exhausted ({max_cycles})"), summary, "fail", &run.findings);
        system_card(&cfg, &room_id, "review_exhausted",
                    &format!("Review loop exhausted {max_cycles} cycles on task {task_id}; escalated with findings."),
                    Some(&req.chain_id), Some(&task_id), json!({"findings": run.findings}));
        if chain_by_id(&st, &req.chain_id).map(|c| c.state == "running").unwrap_or(false) {
            wake_hermes(&cfg, &st, &room_id, &req,
                        format!("Review exhausted on task {task_id} after {max_cycles} cycles: {summary}"));
        }
        return;
    }
    let next_cycle = cycle + 1;
    let attempt = req.attempt + 1;
    let _ = conn(&cfg).execute(
        "UPDATE room_task SET cycle=?, updated_at=? WHERE id=?",
        params![next_cycle, now(), task_id],
    );
    system_card(&cfg, &room_id, "review_cycle",
                &format!("Codex verdict FAIL (cycle {cycle}); re-delegating fix to Claude, cycle {next_cycle}/{max_cycles}."),
                Some(&req.chain_id), Some(&task_id), json!({"findings": run.findings}));
    st.lock().unwrap().queue.push_back(Req {
        agent: "claude".into(), kind: "fix".into(), chain_id: req.chain_id.clone(),
        prompt: format!("Fix Codex findings on task {task_id}: {summary}"),
        envelope: Some(env), task_id: Some(task_id.clone()), cycle: next_cycle, attempt,
        idem: format!("{room_id}:{task_id}:{next_cycle}:{attempt}:fix"),
    });
}
async fn interrupt_active(st: &Arc<Mutex<RoomState>>, reason: &str, kill: bool) -> bool {
    let active = st.lock().unwrap().active.clone();
    let Some(active) = active else { return false };
    *active.interrupt_reason.lock().unwrap() = reason.to_string();
    active.interrupt.store(true, Ordering::SeqCst);
    if let Some(record) = active.interrupt_record.lock().unwrap().clone() {
        let mut guard = active.stdin.lock().unwrap();
        if let Some(stdin) = guard.as_mut() {
            let _ = stdin.write_all(record.as_bytes());
            let _ = stdin.write_all(b"\n");
            let _ = stdin.flush();
        }
    }
    let grace = if kill { Duration::from_millis(0) } else { Duration::from_secs(INTERRUPT_GRACE_S) };
    let deadline = Instant::now() + grace;
    while Instant::now() < deadline {
        if active.finished.load(Ordering::SeqCst) {
            return true;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    if active.finished.load(Ordering::SeqCst) {
        return true;
    }
    let pid = *active.pid.lock().unwrap();
    if let Some(pid) = pid {
        kill_group(pid, "TERM");
        let deadline = Instant::now() + Duration::from_secs(2);
        while Instant::now() < deadline && !active.finished.load(Ordering::SeqCst) {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        if !active.finished.load(Ordering::SeqCst) {
            kill_group(pid, "KILL");
        }
    }
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline && !active.finished.load(Ordering::SeqCst) {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    true
}

// ---------------------------------------------------------------------------
// Public surface for phase5 routes (service.RoomService shapes)
// ---------------------------------------------------------------------------

pub(crate) async fn human_message(cfg: &Cfg, room: &Value, content: &str, mentions: &[String], unknown: &[String], routed: &[String], reply_to: &str) -> Value {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let st = state_for(cfg, &room_id);
    let agents: Vec<String> = if routed.is_empty() { vec!["hermes".into()] } else { routed.to_vec() };
    // A fresh human message re-arms a stopped agent (see header note).
    {
        let mut guard = st.lock().unwrap();
        guard.kill.remove(&("room".to_string(), room_id.clone()));
        for a in &agents {
            guard.kill.remove(&("agent".to_string(), a.clone()));
        }
    }
    let active = st.lock().unwrap().active.clone();
    let (soft, hard, _) = room_budgets(room);
    let chain_id: String;
    let message: Value;
    if let Some(active) = active {
        // Priority interrupt: join the running chain, requested
        // activations queue at the head once the floor is quiesced.
        chain_id = active.req.chain_id.clone();
        message = post(cfg, &room_id, "dominic", "text", content, None, Some(&chain_id),
                       json!({"mentions": agents, "unknown_mentions": unknown, "reply_to": reply_to}));
        if !unknown.is_empty() {
            post(cfg, &room_id, "system", "system_note",
                 &format!("Unknown mention(s) {} ignored; routed to {}.",
                          unknown.iter().map(|u| format!("@{u}")).collect::<Vec<_>>().join(", "), agents.join(", ")),
                 None, Some(&chain_id), json!({}));
        }
        st.lock().unwrap().floor_hold = true;
        interrupt_active(&st, "human_interrupt", false).await;
        {
            let mut guard = st.lock().unwrap();
            for agent in agents.iter().rev() {
                guard.queue.push_front(Req {
                    agent: agent.clone(), kind: "human".into(), chain_id: chain_id.clone(),
                    prompt: content.to_string(), envelope: None, task_id: None,
                    cycle: 1, attempt: 1,
                    idem: format!("{room_id}:{chain_id}:human:{agent}:{}", &uid()[..8]),
                });
            }
            guard.floor_hold = false;
        }
    } else {
        let paused: Vec<Chain> = st.lock().unwrap().chains.iter().filter(|c| c.state == "paused").cloned().collect();
        let hermes_dead_only = !paused.is_empty() && paused.iter().all(|c| c.pause_reason == "hermes_failed");
        if !paused.is_empty() && !hermes_dead_only {
            for mut chain in paused {
                cancel_queued(cfg, &st, Some(&chain.id), None);
                chain.state = "redirected".into();
                update_chain(cfg, &st, &chain);
                system_card(cfg, &room_id, "redirect",
                            "Human redirected; paused chain's queued work cancelled.",
                            Some(&chain.id), None, json!({}));
            }
        }
        let chain = new_chain(cfg, &st, &room_id, soft, hard, None);
        chain_id = chain.id.clone();
        message = post(cfg, &room_id, "dominic", "text", content, None, Some(&chain_id),
                       json!({"mentions": agents, "unknown_mentions": unknown, "reply_to": reply_to}));
        if !unknown.is_empty() {
            post(cfg, &room_id, "system", "system_note",
                 &format!("Unknown mention(s) {} ignored; routed to {}.",
                          unknown.iter().map(|u| format!("@{u}")).collect::<Vec<_>>().join(", "), agents.join(", ")),
                 None, Some(&chain_id), json!({}));
        }
        {
            let mut guard = st.lock().unwrap();
            for agent in &agents {
                guard.queue.push_back(Req {
                    agent: agent.clone(), kind: "human".into(), chain_id: chain_id.clone(),
                    prompt: content.to_string(), envelope: None, task_id: None,
                    cycle: 1, attempt: 1,
                    idem: format!("{room_id}:{chain_id}:human:{agent}:{}", &uid()[..8]),
                });
            }
        }
    }
    kick(cfg, room);
    json!({"message": message, "mentions": mentions, "unknown_mentions": unknown,
           "routed_to": agents, "dispatch": "started", "chain_id": chain_id})
}
pub(crate) async fn stop_agent(cfg: &Cfg, room: &Value, agent: &str) -> Value {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let st = state_for(cfg, &room_id);
    cancel_queued(cfg, &st, None, Some(agent));
    let active_agent = st.lock().unwrap().active.as_ref().map(|a| a.req.agent.clone());
    let interrupted = if active_agent.as_deref() == Some(agent) {
        interrupt_active(&st, "kill_switch_hard", true).await
    } else {
        false
    };
    set_member_status(cfg, &room_id, agent, "idle");
    system_card(cfg, &room_id, "kill_switch",
                &format!("Kill switch hard engaged (scope agent:{agent}); queues cleared."),
                None, None, json!({}));
    kick(cfg, room);
    json!({"ok": true, "agent": agent, "interrupted": interrupted})
}
pub(crate) async fn stop_all(cfg: &Cfg, room: &Value) -> Value {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let st = state_for(cfg, &room_id);
    {
        let mut guard = st.lock().unwrap();
        guard.queue.clear();
    }
    for task in rows_json(cfg, &format!("SELECT id,state FROM room_task WHERE room_id='{}' AND state='assigned'", esc(&room_id))) {
        if let Some(tid) = task.get("id").and_then(|v| v.as_str()) {
            set_task_state(cfg, &st, tid, "cancelled", "kill switch hard", "", "", &json!([]));
        }
    }
    let interrupted = interrupt_active(&st, "kill_switch_hard", true).await;
    for agent in AGENTS {
        set_member_status(cfg, &room_id, agent, "idle");
    }
    system_card(cfg, &room_id, "kill_switch",
                "Kill switch hard engaged (scope room); queues cleared.", None, None, json!({}));
    json!({"ok": true, "interrupted": interrupted})
}
pub(crate) async fn resume(cfg: &Cfg, room: &Value, agent: Option<&str>, budget_raise: i64) -> Value {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let st = state_for(cfg, &room_id);
    // Recovery: clear failed/breaker/kill for the named agent (or all).
    {
        let mut guard = st.lock().unwrap();
        guard.kill.clear();
        match agent {
            Some(a) => {
                guard.failed.remove(a);
                if let Some(b) = guard.breakers.get_mut(a) {
                    b.record_success();
                }
            }
            None => {
                guard.failed.clear();
                for b in guard.breakers.values_mut() {
                    b.record_success();
                }
            }
        }
    }
    let paused = st.lock().unwrap().chains.iter().rev().find(|c| c.state == "paused").cloned();
    let Some(chain) = paused else {
        kick(cfg, room);
        return json!({"ok": true, "chain_id": Value::Null});
    };
    let result_id: String;
    if ["soft_cap", "hard_cap"].contains(&chain.pause_reason.as_str()) {
        let (soft, hard) = if budget_raise > 0 {
            (12 + budget_raise, 20 + budget_raise)
        } else {
            (chain.hard, (chain.hard + 8).max(chain.hard))
        };
        let new = new_chain(cfg, &st, &room_id, soft, hard, Some(chain.id.clone()));
        {
            let mut guard = st.lock().unwrap();
            for req in guard.queue.iter_mut() {
                if req.chain_id == chain.id {
                    req.chain_id = new.id.clone();
                }
            }
        }
        for req_task in rows_json(cfg, &format!("SELECT id FROM room_task WHERE room_id='{}' AND chain_id='{}'", esc(&room_id), esc(&chain.id))) {
            if let Some(tid) = req_task.get("id").and_then(|v| v.as_str()) {
                let _ = conn(cfg).execute("UPDATE room_task SET chain_id=? WHERE id=?", params![new.id, tid]);
            }
        }
        let mut old = chain.clone();
        old.state = "stopped".into();
        old.pause_reason = "resumed_with_raised_budget".into();
        update_chain(cfg, &st, &old);
        system_card(cfg, &room_id, "resumed",
                    &format!("Resumed with raised budget ({soft} soft / {hard} hard) as new chain linked to {}.", chain.id),
                    Some(&new.id), None, json!({}));
        result_id = new.id;
    } else {
        let mut chain = chain;
        chain.state = "running".into();
        chain.pause_reason = String::new();
        update_chain(cfg, &st, &chain);
        system_card(cfg, &room_id, "resumed", "Chain resumed by Dominic.", Some(&chain.id), None, json!({}));
        result_id = chain.id;
    }
    kick(cfg, room);
    json!({"ok": true, "chain_id": result_id})
}
/// Resolve an approval card. Live cards wake the waiting activation;
/// rollback cards execute (or record the denial). None = unknown/resolved.
pub(crate) async fn resolve_approval(cfg: &Cfg, room: &Value, approval_id: &str, choice: &str) -> Option<Value> {
    let room_id = room.get("id").and_then(|v| v.as_str()).unwrap_or("").to_string();
    let st = state_for(cfg, &room_id);
    let sender = st.lock().unwrap().pending_approvals.remove(approval_id);
    if let Some(tx) = sender {
        let _ = tx.send(choice.to_string());
        // The waiting activation records the final decision itself.
        let rec = approvals_of(cfg, &room_id).into_iter()
            .find(|a| a.get("id").and_then(|v| v.as_str()) == Some(approval_id));
        return Some(json!({"ok": true, "approval_id": approval_id, "decision": choice,
                           "approval": rec.unwrap_or_else(|| json!({"id": approval_id, "decision": choice}))}));
    }
    let rec = approvals_of(cfg, &room_id).into_iter()
        .find(|a| a.get("id").and_then(|v| v.as_str()) == Some(approval_id))?;
    if rec.get("decision").and_then(|v| v.as_str()) != Some("pending") {
        return None;
    }
    let mut rec = rec;
    rec["decision"] = json!(choice);
    record_approval(cfg, &rec);
    if rec.get("tool").and_then(|v| v.as_str()) == Some("rollback") {
        let checkpoint_id = rec.pointer("/args/checkpoint_id").and_then(|v| v.as_str()).unwrap_or("").to_string();
        if choice == "deny" {
            post(cfg, &room_id, "system", "system_note",
                 &format!("Rollback to checkpoint {checkpoint_id} denied; nothing changed."),
                 rec.get("task_id").and_then(|v| v.as_str()), None, json!({"card": "rollback_denied"}));
            return Some(json!({"ok": true, "approval_id": approval_id, "decision": choice, "approval": rec}));
        }
        let checkpoint = checkpoints_of(cfg, &room_id).into_iter()
            .find(|c| c.get("id").and_then(|v| v.as_str()) == Some(checkpoint_id.as_str()));
        let Some(checkpoint) = checkpoint else {
            return Some(json!({"ok": false, "approval_id": approval_id, "decision": choice,
                               "error": "checkpoint not found", "approval": rec}));
        };
        let cfg2 = cfg.clone();
        let room2 = room.clone();
        let result = tokio::task::spawn_blocking(move || execute_rollback(&cfg2, &room2, &checkpoint)).await;
        match result {
            Ok(Ok(outcome)) => {
                post(cfg, &room_id, "system", "system_note",
                     &format!("Rollback to checkpoint {checkpoint_id} executed (verified: {}). Pre-rollback checkpoint {} can restore the displaced state.",
                              outcome.get("verified").and_then(|v| v.as_bool()).unwrap_or(false),
                              outcome.get("pre_rollback_checkpoint").and_then(|v| v.as_str()).unwrap_or("")),
                     rec.get("task_id").and_then(|v| v.as_str()), None,
                     json!({"card": "rollback", "outcome": outcome}));
                return Some(json!({"ok": true, "approval_id": approval_id, "decision": choice,
                                   "approval": rec, "rollback": outcome}));
            }
            Ok(Err(e)) => {
                post(cfg, &room_id, "system", "system_note",
                     &format!("Rollback to checkpoint {checkpoint_id} failed: {e}"),
                     rec.get("task_id").and_then(|v| v.as_str()), None, json!({"card": "rollback_failed"}));
                return Some(json!({"ok": false, "approval_id": approval_id, "decision": choice,
                                   "error": e, "approval": rec}));
            }
            Err(e) => {
                return Some(json!({"ok": false, "approval_id": approval_id, "decision": choice,
                                   "error": e.to_string(), "approval": rec}));
            }
        }
    }
    Some(json!({"ok": true, "approval_id": approval_id, "decision": choice, "approval": rec}))
}
/// live.merge_members: overlay in-process activity onto member rows.
pub(crate) fn merge_live_members(cfg: &Cfg, room_id: &str, members: Vec<Value>) -> Vec<Value> {
    let st = state_for(cfg, room_id);
    let guard = st.lock().unwrap();
    members.into_iter().map(|mut m| {
        let agent = m.get("agent").and_then(|v| v.as_str()).unwrap_or("").to_string();
        if let Some(e) = guard.live.get(&agent) {
            if let Some(o) = m.as_object_mut() {
                if e.status != "idle" && !e.status.is_empty() {
                    o.insert("status".into(), json!(e.status));
                    o.insert("thinking".into(), json!(e.thinking));
                    o.insert("text".into(), json!(e.text));
                    o.insert("tool".into(), json!(e.tool));
                    o.insert("tool_detail".into(), json!(e.tool_detail));
                    o.insert("tokens".into(), json!(e.tokens));
                    o.insert("started_at".into(), json!(e.started_at as f64));
                    o.insert("elapsed_s".into(), json!((now() - e.started_at).max(0)));
                } else if !e.status.is_empty() {
                    o.insert("status".into(), json!("idle"));
                }
            }
        }
        m
    }).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn envelope_role_contract_and_clamps() {
        let (errors, env, clamps) = validate_envelope(&json!({
            "to": "codex", "type": "implement", "intent": "x", "objective": "y",
            "acceptance_criteria": ["done"]}), "/tmp/room", 3);
        assert!(errors.iter().any(|e| e.contains("role contract")), "{errors:?}");
        let (errors, env, clamps) = validate_envelope(&json!({
            "to": "claude", "type": "implement", "intent": "x", "objective": "y",
            "scope_files": ["src/a.rs", "../escape.rs"],
            "acceptance_criteria": ["done"],
            "budget": {"max_harness_turns": 500},
            "review": {"reviewer": "codex", "max_cycles": 9}}), "/tmp/room", 3);
        assert!(errors.iter().any(|e| e.contains("escapes room folder")), "{errors:?}");
        assert_eq!(env["budget"]["max_harness_turns"], json!(50));
        assert_eq!(env["review"]["max_cycles"], json!(3));
        assert_eq!(clamps.len(), 2);
        let (errors, _, _) = validate_envelope(&json!({
            "to": "claude", "type": "fix", "intent": "x", "objective": "y",
            "scope_files": ["src/a.rs"], "acceptance_criteria": ["done"],
            "from": "claude"}), "/tmp/room", 3);
        assert!(errors.iter().any(|e| e.contains("only hermes")), "{errors:?}");
    }
    #[test]
    fn safeguards_hard_denies() {
        let d = evaluate_action("claude", "Edit", &json!({"file_path": "/etc/passwd"}), "/tmp/room", "/tmp/room", &[], &[], false);
        assert_eq!(d.verdict, "hard_deny");
        let d = evaluate_action("claude", "Read", &json!({"file_path": "/tmp/room/.env"}), "/tmp/room", "/tmp/room", &[], &[], false);
        assert_eq!(d.verdict, "hard_deny");
        let d = evaluate_action("codex", "Bash", &json!({"command": "rm -rf build"}), "/tmp/room", "/tmp/room", &[], &[], false);
        assert_eq!(d.verdict, "hard_deny");
        let d = evaluate_action("claude", "Bash", &json!({"command": "git push --force origin main"}), "/tmp/room", "/tmp/room", &[], &[], false);
        assert_eq!(d.verdict, "hard_deny");
        let d = evaluate_action("claude", "Edit", &json!({"file_path": "/tmp/room/src/a.rs"}), "/tmp/room", "/tmp/room", &["src/a.rs".into()], &[], false);
        assert_eq!(d.verdict, "allow");
        let d = evaluate_action("claude", "Edit", &json!({"file_path": "/tmp/room/src/b.rs"}), "/tmp/room", "/tmp/room", &["src/a.rs".into()], &[], false);
        assert_eq!(d.verdict, "needs_approval");
        let d = evaluate_action("claude", "Bash", &json!({"command": "cargo test"}), "/tmp/room", "/tmp/room", &[], &[], false);
        assert_eq!(d.verdict, "needs_approval");
        let d = evaluate_action("claude", "Bash", &json!({"command": "git status"}), "/tmp/room", "/tmp/room", &[], &[], false);
        assert_eq!(d.verdict, "allow");
    }
    #[test]
    fn verdict_parse() {
        assert_eq!(verdict_of("findings...\nVerdict: FAIL\n"), "fail");
        assert_eq!(verdict_of("verdict: pass"), "pass");
        assert_eq!(verdict_of("no verdict here"), "");
    }
    #[test]
    fn remembered_matching_is_narrow() {
        let r = make_remembered("claude", "Bash", &json!({"command": "cargo test --lib"}), "/tmp/room", "room1");
        assert!(r.matches("claude", "bash", &json!({"command": "cargo test --lib"}), "/tmp/room", "room1"));
        assert!(!r.matches("claude", "bash", &json!({"command": "cargo test --lib; rm -rf /"}), "/tmp/room", "room1"));
        assert!(!r.matches("codex", "bash", &json!({"command": "cargo test --lib"}), "/tmp/room", "room1"));
    }
    #[test]
    fn breaker_opens_after_five() {
        let mut b = Breaker::default();
        for _ in 0..4 {
            assert!(!b.record_failure());
        }
        assert!(b.record_failure());
        assert_eq!(b.state(), "open");
        assert!(!b.allow());
    }
}
