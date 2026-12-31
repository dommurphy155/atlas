// Multi-Agent Room types + identity constants (spec §2.1/2.2/2.10).
// Shapes mirror dashboard/api/routers/room.py; fields the dispatcher
// partition will fill (verb, elapsed, tokens, approvals) are optional
// and rendered only when present — no fabricated presence data.
import type { PermissionMode } from "../types";

export type RoomAgent = "hermes" | "claude" | "codex";
export type RoomAuthor = RoomAgent | "dominic" | "system";

export interface Room {
  id: string;
  title: string;
  cwd: string;
  status: string; // active | paused | archived
  permission_modes?: Partial<Record<RoomAgent, PermissionMode>>;
  budgets?: Record<string, number>;
  plan?: unknown[];
  pinned_decisions?: unknown[];
  created_at?: number;
  updated_at?: number;
  archived_at?: number | null;
  snippet?: string;
  match?: string;
}

export interface RoomMember {
  agent: string;
  role?: string;
  status?: string; // idle|thinking|working|delegated|queued|blocked|needs_you|done|failed|active|offline
  model?: string;
  chat_session_id?: string;
  permission_mode?: PermissionMode;
  verb?: string;
  current_verb?: string;
  activity?: string;
  thinking?: string;
  text?: string;
  tool?: string;
  tool_detail?: string;
  elapsed_s?: number;
  started_at?: number;
  tokens?: number;
  tokens_in?: number;
  tokens_out?: number;
  updated_at?: number;
}

export interface RoomBudget {
  steps?: number;
  soft_steps?: number;
  hard_steps?: number;
  activations?: number;
  harness_turns?: number;
  tokens?: number;
  tokens_in?: number;
  tokens_out?: number;
  cycles?: number;
  max_cycles?: number;
  by_agent?: Record<string, { tokens_total?: number; activations?: number }>;
}

export interface RoomDetail {
  room: Room;
  members?: RoomMember[];
  budget?: RoomBudget;
  counts?: Record<string, number>;
}

export interface TimelineItem {
  id: string;
  room_id?: string;
  seq: number;
  author: string;
  kind: string; // text|delegation|plan|tool_group|approval|result|status|system_note
  body: string;
  mentions?: string[];
  task_id?: string;
  reply_to?: string;
  session_id?: string;
  turn_id?: string;
  ts?: number;
}

export interface RoomTask {
  id: string;
  room_id?: string;
  type?: string;
  from_agent?: string;
  to_agent?: string;
  intent?: string;
  objective?: string;
  state: string;
  state_version?: number;
  cycle?: number;
  envelope?: Record<string, unknown>;
  blocker?: Record<string, unknown>;
  result?: Record<string, unknown>;
  verdict?: Record<string, unknown>;
  board_column?: string;
  elapsed_s?: number;
  tokens_in?: number;
  tokens_out?: number;
  tool_calls?: number;
  harness_turns?: number;
  checkpoint_id?: string;
  checkpoint_ref?: string;
  muted?: boolean;
  created_at?: number;
  updated_at?: number;
  state_changed_at?: number;
}

export type BoardColumnId =
  | "pending" | "in_progress" | "awaiting_review"
  | "blocked" | "completed" | "failed";

export const BOARD_COLUMNS: { id: BoardColumnId; label: string }[] = [
  { id: "pending", label: "Pending" },
  { id: "in_progress", label: "In progress" },
  { id: "awaiting_review", label: "Awaiting review" },
  { id: "blocked", label: "Blocked" },
  { id: "completed", label: "Completed" },
  { id: "failed", label: "Failed" },
];

export interface RoomApproval {
  id: string;
  /** Twin ids folded in by dedupeRoomApprovals (one decision settles all). */
  ids?: string[];
  agent?: string;
  task_id?: string;
  status?: string;
  action?: string;
  command?: string;
  detail?: string;
  scope?: string;
  why?: string;
  risk?: string;
  kind?: string;
  created_at?: number;
  expires_at?: number;
  [k: string]: unknown;
}

export interface RoomCheckpoint {
  id: string;
  task_id?: string;
  ref?: string;
  kind?: string;
  summary?: string;
  created_by?: string;
  rollback_state?: string;
  diff_stats?: Record<string, unknown>;
  created_at?: number;
}

export interface Identity {
  agent: string;
  name: string;
  /** Group-chat label: Orchestrator / Writer / Reviewer / You. */
  shortRole: string;
  role: string;
  personality: string;
  defaultMode: PermissionMode;
}

export const IDENTITIES: Identity[] = [
  {
    agent: "dominic",
    shortRole: "You",
    name: "Dominic",
    role: "Human — intent & approvals",
    personality: "Sets the goal, approves the risky bits, holds the kill switch.",
    defaultMode: "ask",
  },
  {
    agent: "hermes",
    shortRole: "Orchestrator",
    name: "Hermes",
    role: "Lead — orchestrator",
    personality: "Analytical, conversational. Plans, delegates, reports outcomes.",
    defaultMode: "approve_for_me",
  },
  {
    agent: "claude",
    shortRole: "Writer",
    name: "Claude",
    role: "Coder — single writer",
    personality: "Focused, technical. Scope, files, tests, what was not verified.",
    defaultMode: "approve_for_me",
  },
  {
    agent: "codex",
    shortRole: "Reviewer",
    name: "Codex",
    role: "Reviewer — read-only",
    personality: "Critical, evidence-driven. Verdict first, findings by severity.",
    defaultMode: "ask",
  },
];

export const identityOf = (agent: string): Identity =>
  IDENTITIES.find((i) => i.agent === agent) ?? {
    agent,
    shortRole: "",
    name: agent || "System",
    role: "",
    personality: "",
    defaultMode: "ask",
  };

const STATUS_LABELS: Record<string, string> = {
  idle: "Idle",
  thinking: "Thinking",
  working: "Working",
  active: "Working",
  delegated: "Delegated",
  queued: "Queued",
  blocked: "Blocked",
  needs_you: "Needs you",
  awaiting_input: "Needs you",
  done: "Done",
  failed: "Failed",
  offline: "Offline",
  paused: "Paused",
};

export const statusLabel = (s?: string): string =>
  STATUS_LABELS[(s || "idle").toLowerCase()] ?? (s || "Idle");

export const isActiveStatus = (s?: string): boolean =>
  ["thinking", "working", "active", "delegated", "queued"].includes(
    (s || "").toLowerCase(),
  );

export const isAttentionStatus = (s?: string): boolean =>
  ["needs_you", "awaiting_input", "blocked"].includes((s || "").toLowerCase());

/** Client mirror of the server @mention grammar (§2.4) for hints only;
 * the server parse is authoritative. */
export function parseMentionsClient(content: string): {
  mentions: string[];
  unknown: string[];
  routed: string[];
} {
  const text = content
    .replace(/```[\s\S]*?```|~~~[\s\S]*?~~~/g, " ")
    .replace(/`[^`\n]*`/g, " ")
    .split("\n")
    .filter((l) => !l.trimStart().startsWith(">"))
    .join("\n");
  const mentions: string[] = [];
  const unknown: string[] = [];
  for (const m of text.matchAll(/(?<![\w@])@([A-Za-z][A-Za-z0-9_-]*)/g)) {
    const name = m[1].toLowerCase();
    if (["hermes", "claude", "codex", "all"].includes(name)) {
      if (!mentions.includes(name)) mentions.push(name);
    } else if (!unknown.includes(name)) unknown.push(name);
  }
  const routed: string[] = [];
  for (const name of mentions) {
    for (const a of name === "all" ? ["hermes", "claude", "codex"] : [name]) {
      if (!routed.includes(a)) routed.push(a);
    }
  }
  return { mentions, unknown, routed: routed.length ? routed : ["hermes"] };
}

export function fmtTokens(n?: number): string {
  if (!n) return "";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M tok`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k tok`;
  return `${n} tok`;
}

export function fmtElapsed(s?: number): string {
  if (s === undefined || s === null || Number.isNaN(s)) return "";
  const t = Math.max(0, Math.floor(s));
  if (t < 60) return `${t}s`;
  if (t < 3600) return `${Math.floor(t / 60)}m ${String(t % 60).padStart(2, "0")}s`;
  return `${Math.floor(t / 3600)}h ${Math.floor((t % 3600) / 60)}m`;
}

export const basename = (p?: string): string => {
  if (!p) return "";
  const parts = p.replace(/\/+$/, "").split("/");
  return parts[parts.length - 1] || p;
};

/** Dedupe identical pending room approvals (same agent + task +
 *  action): one card, every twin id carried so one decision
 *  settles them all and no duplicate pops up afterwards. */
export function dedupeRoomApprovals(
  approvals: RoomApproval[],
): RoomApproval[] {
  const byKey = new Map<string, RoomApproval>();
  const out: RoomApproval[] = [];
  for (const a of approvals) {
    if (a.status && a.status !== "pending") continue;
    const key = [a.agent || "", a.task_id || "", a.kind || "",
      a.action || a.command || a.detail || ""].join("\u0000");
    const existing = byKey.get(key);
    if (existing) {
      existing.ids = [...(existing.ids || [existing.id]), a.id];
      continue;
    }
    const copy = { ...a, ids: [a.id] };
    byKey.set(key, copy);
    out.push(copy);
  }
  return out;
}
