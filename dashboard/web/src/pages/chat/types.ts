// Shared chat types + small status helpers used across the workspace.
export type Agent = {
  name: string;
  display: string;
  installed: boolean;
  configured: boolean;
  // Codex preflight (complaint B): how dashboard launches authenticate.
  auth_source?: string; // "env_key+dummy" | "env-var" | "auth.json" | "proxy-provider"
  binary?: string;
};

export type PermissionMode = "ask" | "approve_for_me" | "full";

/* Agent union + pill order. Atlas Operator first (Dominic's Jarvis),
   then the coding harnesses, Multi-Chat last (its own pill). Session
   rows keep agent: string (backend-owned), this union is for UI code
   that switches on known agents. */
export type AgentName =
  | "atlas" | "claude" | "codex" | "hermes" | "opencode" | "pi";
export const AGENT_ORDER: AgentName[] = [
  "atlas", "claude", "codex", "hermes", "opencode", "pi",
];
export const isAtlasAgent = (agent: string): boolean =>
  (agent || "").toLowerCase() === "atlas";

export type Session = {
  id: string;
  agent: string;
  title: string;
  model: string;
  cwd: string;
  status: string; // idle|active|done|failed|disconnected
  agent_ref: string;
  created_at: number;
  updated_at: number;
  activity_at?: number; // newest message/activity across every source
  display?: string; // agent display name, filled in by the UI
  // Set for sessions discovered from an existing harness's local storage
  // (read-only history) rather than created in Atlas.
  source?: string; // e.g. "history"
  history?: boolean;
  // Unsent new chat: exists only in this browser tab (slotState draft
  // registry). It has no backend row and must never appear in the
  // Sessions list; the first send materialises the real session.
  draft?: boolean;
  // Per-session permission mode; drafts carry it locally until the
  // first send materialises the row with it.
  permission_mode?: PermissionMode;
  effort?: string;
  // Folder explicitly picked on a history row: rides the next send
  // and lands on the adopted row (discovered cwd alone must not).
  cwd_picked?: boolean;
  resumable?: boolean;
  project?: string;
  // Session-search annotations (backend /chat/search).
  snippet?: string;
  match?: string;
};

export type Message = {
  id: string;
  session_id: string;
  role: string;
  content: string;
  // Epoch seconds (owned rows) or ISO string (legacy history payloads);
  // lib/dates coerces both - never multiply by 1000 unguarded.
  ts: number | string;
};

// Normalised agent activity. Tool calls and results are never conversation.
export type ChatEvent = {
  id: string;
  session_id: string;
  turn_id?: string;
  kind: string; // tool_use|tool_result|status|error|done|raw
  name?: string;
  status?: string;
  text?: string;
  meta?: string;
  arg?: string; // tool_use argument summary
  seq?: number;
  ts?: number;
};

export type Notification = {
  id: string;
  kind: string;
  agent: string;
  session_id: string;
  title: string;
  body: string;
  ts: number;
  read: number;
};

export type Tab =
  | { kind: "agent"; id: string; agent: string; label: string; status?: string }
  | {
      kind: "terminal";
      id: string;
      agent: "";
      label: string;
      status?: string;
      // Folder the shell opened in, and the chat it was opened from.
      // Existing terminals never move on a folder change; the pane
      // compares cwd against the linked chat's current folder.
      cwd?: string;
      forSession?: string;
    };

export function statusColor(status: string): string {
  switch (status) {
    case "active":
      return "var(--info)";
    case "done":
      return "var(--ok)";
    case "awaiting_input":
      return "var(--warn)";
    case "failed":
      return "var(--bad)";
    case "disconnected":
      return "var(--bad)";
    default:
      return "var(--text-3)";
  }
}

export function statusLabel(status: string): string {
  switch (status) {
    case "active":
      return "Active";
    case "done":
      return "Done";
    case "awaiting_input":
      return "Awaiting input";
    case "failed":
      return "Failed";
    case "disconnected":
      return "Disconnected";
    default:
      return "Idle";
  }
}

// Date dialects live in ONE module (lib/dates) - re-exported here so chat
// imports stay local. Relative rows + absolute headers share the helpers.
export { relTime, absTime, isoTime, shortDate } from "../../lib/dates";
