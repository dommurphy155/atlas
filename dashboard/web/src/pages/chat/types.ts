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
  resumable?: boolean;
  project?: string;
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
  | { kind: "terminal"; id: string; agent: ""; label: string; status?: string };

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
