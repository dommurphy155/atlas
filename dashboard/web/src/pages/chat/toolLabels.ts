// Human labels for tool-call rows + redaction for debug details.
//
// Tool rows are conversation, not a debug console: the collapsed AND
// expanded default view show a plain-English label ("Checking agents",
// "Delegating to Claude", "Reading Claude session") and, at most, a
// safe one-line summary (a file path, a command, a search query).
// Raw argument JSON and session/approval ids never render by default;
// they live behind the explicit Details toggle, redacted/truncated.
//
// Why this exists: Atlas Operator tool_use events carry
// meta={"args":{...}}, and the row used to print that verbatim
// (`agents status {"args":{}}`). Other agents already send a human
// arg summary (path/command/query) from the backend, but generic
// JSON args/outputs (MCP, Codex dynamic tools) had the same leak.

const AGENT_NAMES: Record<string, string> = {
  atlas: "Atlas",
  claude: "Claude",
  codex: "Codex",
  hermes: "Hermes",
  opencode: "OpenCode",
  pi: "Pi",
};

export function agentPretty(agent: unknown): string {
  const a = String(agent || "").trim().toLowerCase();
  if (!a) return "";
  return AGENT_NAMES[a] || a.charAt(0).toUpperCase() + a.slice(1);
}

/** Parse a tool arg that is JSON: operator {"args":{...}}, a bare
 *  args object, or {"args":"<json string>"}. Null for plain text
 *  summaries and for the diff payload (rendered as a diff instead). */
export function parseToolArgs(
  arg?: string,
): Record<string, unknown> | null {
  if (!arg || !arg.trimStart().startsWith("{")) return null;
  try {
    const p = JSON.parse(arg) as Record<string, unknown>;
    if (!p || typeof p !== "object" || Array.isArray(p)) return null;
    if (p.diff === 1 && Array.isArray(p.edits)) return null;
    if ("args" in p) {
      const inner = p.args;
      if (inner && typeof inner === "object" && !Array.isArray(inner))
        return inner as Record<string, unknown>;
      if (typeof inner === "string") {
        try {
          const q = JSON.parse(inner) as unknown;
          if (q && typeof q === "object" && !Array.isArray(q))
            return q as Record<string, unknown>;
        } catch {
          /* mangled args: no fields to show */
        }
      }
      return {};
    }
    return p;
  } catch {
    return null;
  }
}

export function isJsonLike(text?: string): boolean {
  if (!text) return false;
  const t = text.trimStart();
  if (!t.startsWith("{") && !t.startsWith("[")) return false;
  try {
    JSON.parse(t);
    return true;
  } catch {
    return false;
  }
}

const UUID_RE =
  /\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi;
const ID_FIELD_RE =
  /("(?:session_id|approval_id|memory_id|undo_id|room_id|task_id|id|tool_call_id|call_id)"\s*:\s*")([^"]+)(")/g;
const SECRET_FIELD_RE =
  /("(?:[^"]*(?:key|token|secret|password|passwd|auth)[^"]*)"\s*:\s*")([^"]+)(")/gi;
const LONG_TOKEN_RE = /\b[0-9a-f]{32,}\b/gi;

/** Truncate ids, blank secret-looking values. Applied to anything
 *  shown in the default view and to the debug Details view alike. */
export function redactIds(text: string): string {
  if (!text) return text;
  return text
    .replace(UUID_RE, (m) => `${m.slice(0, 8)}…`)
    .replace(ID_FIELD_RE, (_m, pre: string, v: string, post: string) =>
      `${pre}${v.length > 12 ? `${v.slice(0, 8)}…` : v}${post}`)
    .replace(SECRET_FIELD_RE, "$1•••$3")
    .replace(LONG_TOKEN_RE, (m) => `${m.slice(0, 8)}…`);
}

function str(v: unknown): string {
  return typeof v === "string" ? v.trim() : "";
}

/** Agent named inside a tool result (operator sessions.read returns
 *  {session:{agent,title}}), so a finished row can say whose session
 *  it read. Best-effort only; "" while running / unknown. */
function agentFromOutput(output?: string): string {
  if (!output || !isJsonLike(output)) return "";
  try {
    const p = JSON.parse(output) as Record<string, unknown>;
    const sess = p.session as Record<string, unknown> | undefined;
    return agentPretty(sess?.agent || p.agent);
  } catch {
    return "";
  }
}

/** Every Atlas Operator tool (dashboard/api/services/atlas/tools.py
 *  registry) as a plain-English verb phrase. {agent}/{harness}/
 *  {provider}/{model}/{mode}/{lane}/{source} fill from safe args. */
const OPERATOR_LABELS: Record<string, string> = {
  "agents.status": "Checking agents",
  "agents.delegate": "Delegating to {agent}",
  "sessions.list": "Listing sessions",
  "sessions.read": "Reading {agent}session",
  "sessions.search": "Searching sessions",
  "sessions.summarise": "Summarising {agent}session",
  "sessions.create": "Creating {agent}session",
  "sessions.rename": "Renaming session",
  "sessions.set_folder": "Moving session folder",
  "sessions.set_mode": "Setting session mode",
  "sessions.send": "Sending to {agent}session",
  "sessions.cancel": "Cancelling {agent}session",
  "sessions.delete": "Deleting {agent}session",
  "health.overview": "Checking health",
  "providers.status": "Checking providers",
  "models.catalogue": "Checking models",
  "models.switch_global": "Switching global model",
  "folders.list": "Listing folders",
  "approvals.pending": "Checking approvals",
  "approvals.decide": "Relaying approval decision",
  "config.read": "Reading config",
  "config.set": "Updating config",
  "appearance.read": "Checking appearance",
  "appearance.set": "Updating appearance",
  "logs.tail": "Reading logs",
  "memory.search": "Searching memory",
  "memory.list": "Listing memory",
  "memory.remember": "Remembering that",
  "memory.forget": "Forgetting memory",
  "memory.edit": "Editing memory",
  "vault.search": "Searching vault",
  "vault.read": "Reading vault note",
  "vault.write_inbox": "Adding to vault inbox",
  "vault.index": "Indexing vault",
  "brain.status": "Checking brain",
  "brain.pin": "Pinning brain",
  "brain.paid": "Using paid brain",
  "rooms.list": "Listing rooms",
  "room.post": "Posting to room",
  "harness.status": "Checking harness",
  "harness.apply": "Setting up {harness}",
  "kill_switch.status": "Checking kill switch",
  "kill_switch.enable": "Enabling kill switch",
  "undo.list": "Checking undo stack",
  "undo.apply": "Undoing last action",
  "audit.list": "Checking audit log",
  "service.restart": "Restarting proxy",
};

function fillLabel(
  template: string,
  args: Record<string, unknown> | null,
  output?: string,
): string {
  const agent =
    agentPretty(args?.agent) || agentFromOutput(output);
  const harness = agentPretty(args?.harness);
  return template
    .replace("{agent}", agent ? `${agent} ` : "")
    .replace("{harness}", harness || "harness")
    .replace(/\s+/g, " ")
    .replace(/\s+to\s*$/, "")
    .trim();
}

function humaniseName(name: string): string {
  // mcp__server__do_thing / some_tool_name / CamelCase -> sentence.
  const tail = name.split("__").filter(Boolean).pop() || name;
  const words = tail
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/[._-]+/g, " ")
    .trim()
    .toLowerCase();
  if (!words) return "Tool call";
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Plain-English label for one tool call. Never returns raw JSON,
 *  dotted operator names, or ids. */
export function humanToolLabel(
  name: string,
  arg?: string,
  output?: string,
): string {
  const raw = (name || "tool").trim();
  const n = raw.toLowerCase();
  const args = parseToolArgs(arg);

  if (n.startsWith("atlas.") || n.startsWith("operator.")) {
    const key = n.replace(/^(atlas|operator)\./, "");
    const template = OPERATOR_LABELS[key];
    if (template) return fillLabel(template, args, output);
    return humaniseName(key);
  }

  if (n === "read" || n === "read_file" || n === "view") return "Reading file";
  if (n === "glob" || n === "grep" || n === "search" || n.includes("search_code"))
    return "Searching code";
  if (n === "bash" || n === "command_execution" || n === "terminal" ||
      n === "execute" || n === "execute_code" || n === "shell")
    return "Running command";
  if (n.includes("multiedit") || n === "edit" || n === "patch" ||
      n === "apply_patch" || n === "file_change")
    return "Editing file";
  if (n === "write" || n === "write_file" || n === "create_file")
    return "Writing file";
  if (n === "web_search" || n === "websearch") return "Searching the web";
  if (n === "web_fetch" || n === "fetch" || n === "webfetch")
    return "Fetching page";
  if (n === "todowrite" || n === "todo_write" || n === "task")
    return "Updating tasks";
  if (n.includes("delegate")) {
    const agent = agentPretty(args?.agent);
    return agent ? `Delegating to ${agent}` : "Delegating";
  }
  return humaniseName(raw);
}

const SAFE_ARG_FIELDS = [
  "file_path", "path", "command", "pattern", "query", "url",
] as const;

/** Safe one-line secondary text for the collapsed row: a path,
 *  command, or query the user recognises — never prompt/content
 *  bodies, never ids, never raw JSON. "" when nothing safe. */
export function humanArgSummary(name: string, arg?: string): string {
  if (!arg) return "";
  const n = (name || "").toLowerCase();
  const args = parseToolArgs(arg);
  if (args) {
    // Operator tools: only a search query / vault path / model is
    // recognisable without leaking prompt or session ids.
    if (n.startsWith("atlas.") || n.startsWith("operator.")) {
      const q = str(args.query);
      if (q) return clip(redactIds(q));
      const p = str(args.path);
      if (p) return clip(redactIds(p));
      const provider = str(args.provider);
      const model = str(args.model);
      if (provider && model) return clip(`${provider}/${model}`);
      if (model) return clip(model);
      const title = str(args.title);
      if (title && n.includes("sessions.create")) return clip(redactIds(title));
      return "";
    }
    for (const key of SAFE_ARG_FIELDS) {
      const v = str(args[key]);
      if (v) return clip(redactIds(v));
    }
    return "";
  }
  if (isJsonLike(arg)) return ""; // diff payloads render as diffs
  return clip(redactIds(arg.trim()));
}

function clip(s: string, max = 160): string {
  const one = s.replace(/\s*\n\s*/g, " ").trim();
  return one.length > max ? `${one.slice(0, max - 1)}…` : one;
}

export type HumanToolDetail = { label: string; value: string };

function jsonObject(text?: string): Record<string, unknown> | null {
  if (!text || !isJsonLike(text)) return null;
  try {
    const p = JSON.parse(text) as unknown;
    return p && typeof p === "object" && !Array.isArray(p)
      ? p as Record<string, unknown> : null;
  } catch { return null; }
}
function obj(v: unknown): Record<string, unknown> {
  return v && typeof v === "object" && !Array.isArray(v)
    ? v as Record<string, unknown> : {};
}
function detailValue(v: unknown, max = 320): string {
  const s = str(v);
  return s ? clip(redactIds(s), max) : "";
}
function humanState(v: unknown): string {
  const s = str(v).replace(/[_-]+/g, " ").trim();
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : "";
}

const SKIP_DETAIL_KEY =
  /(^id$|_id$|token|secret|password|passwd|api_?key|auth|chain|card|note$)/i;

function humanKey(key: string): string {
  return key.replace(/[_-]+/g, " ").trim().toLowerCase();
}

/** One-line human summary of any JSON value: scalars plainly,
 *  arrays as count + recognisable names, objects as their salient
 *  scalar fields. Ids/secrets never surface. */
function summariseValue(v: unknown, depth = 0): string {
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (typeof v === "number") return String(v);
  if (typeof v === "string") return detailValue(v, 240);
  if (Array.isArray(v)) {
    if (!v.length) return "none";
    const names = v.slice(0, 3).map((item) => {
      if (typeof item === "string") return detailValue(item, 80);
      const o = obj(item);
      return detailValue(
        o.title || o.name || o.label || o.agent || o.path ||
        o.model || o.text || o.key, 80);
    }).filter(Boolean);
    const count = `${v.length} item${v.length === 1 ? "" : "s"}`;
    return names.length ? `${count}: ${names.join(", ")}` : count;
  }
  if (v && typeof v === "object" && depth < 2) {
    const o = v as Record<string, unknown>;
    const preferred = [
      "reachable", "status", "message", "running", "provider",
      "default_model", "model", "healthy", "total", "count",
      "available", "cost_label", "lane", "title", "name", "label",
      "agent", "cwd", "path", "enabled", "ok",
    ];
    const parts: string[] = [];
    for (const key of preferred) {
      if (!(key in o) || SKIP_DETAIL_KEY.test(key)) continue;
      const s = summariseValue(o[key], depth + 1);
      if (s) parts.push(`${humanKey(key)} ${s}`);
      if (parts.length >= 4) break;
    }
    if (!parts.length) {
      for (const [key, val] of Object.entries(o)) {
        if (SKIP_DETAIL_KEY.test(key)) continue;
        if (val && typeof val === "object") continue;
        const s = summariseValue(val, depth + 1);
        if (s) parts.push(`${humanKey(key)} ${s}`);
        if (parts.length >= 4) break;
      }
    }
    return clip(redactIds(parts.join(" · ")), 320);
  }
  return "";
}

/** Human expanded details for a tool row. Delegation/command rows
 *  used to expand to status + a blank DETAILS area because JSON
 *  output was hidden and the delegation card carried data, not
 *  rows. Show result/session/folder/task/status in plain English,
 *  redacted; raw args stay behind the explicit Details toggle. */
export function humanToolDetails(
  _name: string,
  arg?: string,
  output?: string,
  status?: string,
): HumanToolDetail[] {
  const args = parseToolArgs(arg) || {};
  const out = jsonObject(output) || {};
  const card = obj(out.card);
  const cardData = obj(card.data);
  const session = {
    ...obj(cardData.session),
    ...obj(out.session),
  };
  const delegation = {
    ...obj(cardData.delegation),
    ...obj(out.delegation),
  };
  const watcher = {
    ...obj(cardData.watcher),
    ...obj(out.watcher),
  };
  const rows: HumanToolDetail[] = [];
  const add = (label: string, value: string) => {
    if (value && !rows.some((r) => r.label === label && r.value === value))
      rows.push({ label, value });
  };

  const state = humanState(delegation.state) ||
    (status === "running" ? "Running"
      : status === "failed" ? "Failed"
      : status === "ok" ? "Completed" : humanState(status));
  add("status", state);
  add("agent", agentPretty(
    args.agent || delegation.agent || cardData.agent ||
    session.agent || out.agent));
  add("session", detailValue(session.title || args.title));
  add("folder", detailValue(args.cwd || session.cwd || args.folder));
  add("task", detailValue(
    args.prompt || args.task || args.instruction, 420));
  add("query", detailValue(args.query));
  add("path", detailValue(args.path || args.file_path));
  add("command", detailValue(args.command));
  const result = detailValue(
    delegation.reply || delegation.error || out.reply || out.error ||
    out.message || out.result, 700);
  add(delegation.error || out.error ? "error" : "result", result);
  if (out.queued === true) add("queued", "Yes — sends when the agent is free");
  if (watcher.registered === true)
    add("follow-up", humanState(watcher.status) || "Watcher registered");
  else if (watcher.registered === false && Object.keys(delegation).length)
    add("follow-up", "No watcher registered");
  add("model", detailValue(
    args.model || session.model ||
    (str(out.provider) && str(out.model)
      ? `${str(out.provider)}/${str(out.model)}` : "")));
  add("mode", humanState(args.permission_mode || session.permission_mode));
  /* Every operator tool result summarised, not just delegation:
     health/brain/providers/folders/memory/… expanded to status +
     a blank DETAILS label because only delegation fields were
     extracted (Dominic screenshot, 2026-12-31). Walk the result
     (card data merged under top-level) in a recognisable order,
     then any remaining safe fields, capped so the row stays a
     summary rather than a JSON dump. */
  const source: Record<string, unknown> = { ...cardData, ...out };
  delete source.card;
  const preferred = [
    "provider", "default_model", "active_provider", "active_model",
    "model", "cost_label", "lane", "policy", "available", "reason",
    "proxy", "runtime", "busy_sessions", "kill_switch",
    "brain_configured", "usage_today", "brain", "count", "ok",
    "home", "default", "current_session_cwd", "recents", "matches",
    "agents", "providers", "models", "sessions", "results",
    "pending", "memories", "rooms", "undo", "actions", "lines",
    "source", "harness", "changed", "appearance", "resolved",
    "summary_kind", "message_counts", "last_assistant", "tools_used",
    "recent_errors", "watcher_active", "env_forced",
  ];
  const seenKeys = new Set([
    "agent", "session", "delegation", "watcher", "queued",
    "permission_mode",
  ]);
  const addGeneric = (key: string) => {
    if (seenKeys.has(key) || SKIP_DETAIL_KEY.test(key)) return;
    seenKeys.add(key);
    if (!(key in source)) return;
    const label = humanKey(key);
    if (rows.some((r) => r.label === label)) return;
    add(label, summariseValue(source[key]));
  };
  for (const key of preferred) {
    if (rows.length >= 11) break;
    addGeneric(key);
  }
  for (const key of Object.keys(source)) {
    if (rows.length >= 11) break;
    addGeneric(key);
  }
  if (rows.length <= 1) {
    /* No output fields at all: say so in words, never a blank
       DETAILS area. */
    add("result", status === "running"
      ? "Waiting for the result…"
      : status === "failed"
        ? "Failed with no result recorded"
        : "Completed with no output recorded");
  }
  return rows;
}

/** Redacted debug text for the explicit Details toggle. */
export function debugDetails(arg?: string, output?: string): string {
  const parts: string[] = [];
  if (arg?.trim()) parts.push(`arguments\n${pretty(arg)}`);
  if (output?.trim()) parts.push(`output\n${pretty(output)}`);
  return redactIds(parts.join("\n\n")) ||
    "No raw arguments or output were recorded for this call.";
}

function pretty(text: string): string {
  if (isJsonLike(text)) {
    try {
      return JSON.stringify(JSON.parse(text), null, 2);
    } catch {
      /* fall through */
    }
  }
  return text;
}

/** Approval-card title: operator asks arrive as
 *  "atlas.agents.delegate: Tier 2 operator action" — show the human
 *  label instead. Other agents' titles pass through (redacted). */
export function humanApprovalTitle(
  tool: string,
  title: string,
  detail: string,
): string {
  const t = (tool || "").toLowerCase();
  if (t.startsWith("atlas.") || t.startsWith("operator.")) {
    // Detail summary names the delegate target ("Delegate to claude: …").
    const m = detail.match(/^Delegate to ([a-z]+)\b/i);
    const arg = m ? JSON.stringify({ args: { agent: m[1] } }) : undefined;
    return humanToolLabel(tool, arg);
  }
  return redactIds(title || tool || "Approval requested");
}
