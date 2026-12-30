/* Humanising raw machine dumps for display: room digest lines, RESULT
   JSON, diff-stat JSON, notification spam. Pure functions, unit-tested.
   Raw forms stay available behind "verbatim" disclosures in the UI. */

const AGENT_NAMES: Record<string, string> = {
  atlas: "Atlas",
  opencode: "OpenCode",
  pi: "Pi",
  hermes: "Hermes",
  claude: "Claude",
  codex: "Codex",
  dominic: "Dominic",
  system: "Atlas",
};

export function agentName(id: string): string {
  return AGENT_NAMES[(id || "").toLowerCase()] || id || "System";
}

const STATE_WORDS: Record<string, string> = {
  in_progress: "in progress",
  awaiting_review: "awaiting review",
  needs_you: "needs you",
  timed_out: "timed out",
  proposed: "proposed",
  assigned: "assigned",
  accepted: "accepted",
  approved: "approved",
  rejected: "rejected",
  blocked: "blocked",
  completed: "completed",
  failed: "failed",
  pending: "pending",
  verifying: "being reviewed",
  done: "done",
  idle: "idle",
  working: "working",
  thinking: "thinking",
  delegated: "delegated",
  queued: "queued",
  offline: "offline",
  paused: "paused",
  active: "active",
};

export function stateWords(state: string): string {
  return STATE_WORDS[(state || "").toLowerCase()] || (state || "").replace(/_/g, " ");
}

/** One digest line → plain English. Internal task ids are dropped. */
export function humaniseDigestLine(line: string): string {
  let out = line.trim();
  if (!out) return out;
  // "- [task_abc123] claude: Fix thing (in_progress, cycle 1, 39m)"
  out = out.replace(/^-\s*\[[^\]]+\]\s*/, "- ");
  out = out.replace(
    /^-\s*(hermes|claude|codex|dominic|system):\s*/i,
    (_, a: string) => `- ${agentName(a)}: `,
  );
  out = out.replace(
    /\(([a-z_]+), cycle (\d+), (\d+)m\)/i,
    (_, st: string, cycle: string, mins: string) => {
      const age = Number(mins) >= 60
        ? `${Math.floor(Number(mins) / 60)}h ${Number(mins) % 60}m`
        : `${mins}m`;
      return `(${stateWords(st)}${Number(cycle) ? `, review cycle ${cycle}` : ""}, started ${age} ago)`;
    },
  );
  // "Members: hermes=idle, claude=working; write-owner claude"
  if (/^Members:/.test(out)) {
    out = out.replace(
      /\b(hermes|claude|codex|dominic|system)=([a-z_]+)/gi,
      (_, a: string, st: string) => `${agentName(a)} ${stateWords(st)}`,
    );
    out = out.replace(/write-owner (hermes|claude|codex)/i,
      (_, a: string) => `${agentName(a)} is the writer`);
  }
  // "Board: pending 1, in_progress 2, ..."
  if (/^Board:/.test(out)) {
    out = out.replace(/\b([a-z_]+) (\d+)\b/g,
      (_, st: string, n: string) => `${n} ${stateWords(st)}`);
  }
  // "Room: Title (active) cwd=/path"
  out = out.replace(/\bcwd=(\S+)/, "· folder $1");
  out = out.replace(/^Room: (.+?) \(([a-z_]+)\)/,
    (_, t: string, st: string) => `Room “${t}” (${stateWords(st)})`);
  // Budget line: label the worst-chain figure so it stops contradicting
  // the header, which counts steps across the whole room.
  if (/^Budget:/.test(out)) {
    out = out
      .replace(/chain steps (\d+)\/(\d+) \(soft (\d+)\)/,
        "busiest chain $1 of $2 steps (soft limit $3; header counts all chains)")
      .replace(/tokens (\d+) \(in (\d+) \/ out (\d+)\)/,
        "$1 tokens ($2 in, $3 out)")
      .replace(/tool calls (\d+)/, "$1 tool calls")
      .replace(/harness turns (\d+)/, "$1 agent turns")
      .replace(/review cycles max (\d+)/, "max $1 review cycles")
      .replace(/activations (\d+)/, "$1 activations");
  }
  out = out.replace(/\bmember (hermes|claude|codex) is ([a-z_]+)/i,
    (_, a: string, st: string) => `${agentName(a)} is ${stateWords(st)}`);
  out = out.replace(/no accept-ack from (hermes|claude|codex)/i,
    (_, a: string) => `no acknowledgement from ${agentName(a)} yet`);
  out = out.replace(/checkpoint ([0-9a-f]{12})\b/i,
    (_, ref: string) => `checkpoint ${ref.slice(0, 8)}`);
  return out;
}

export function humaniseDigest(content: string): string {
  return content.split("\n").map(humaniseDigestLine).join("\n");
}

export interface ResultRow {
  label: string;
  value: string;
}

/** RESULT JSON → labelled rows. Returns null when the body is plain text
    (render as markdown) or has a summary (render that). */
export function humaniseResultJson(
  json: Record<string, unknown> | null,
): ResultRow[] | null {
  if (!json) return null;
  const rows: ResultRow[] = [];
  const push = (label: string, v: unknown) => {
    if (v === null || v === undefined || v === "") return;
    if (Array.isArray(v)) {
      if (!v.length) return;
      rows.push({
        label,
        value: v.map((x) => (typeof x === "object" ? JSON.stringify(x) : String(x))).join(", "),
      });
    } else if (typeof v === "object") {
      rows.push({ label, value: JSON.stringify(v) });
    } else if (typeof v === "boolean") {
      rows.push({ label, value: v ? "yes" : "no" });
    } else {
      rows.push({ label, value: String(v) });
    }
  };
  const known: [string, string][] = [
    ["status", "Outcome"],
    ["verdict", "Verdict"],
    ["summary", "Summary"],
    ["files_changed", "Files changed"],
    ["files", "Files"],
    ["tests", "Tests"],
    ["tests_run", "Tests run"],
    ["test_results", "Test results"],
    ["unverified", "Not verified"],
    ["not_verified", "Not verified"],
    ["blocker", "Blocker"],
    ["needs", "Needs"],
    ["next_step", "Next step"],
    ["checkpoint_ref", "Checkpoint"],
    ["diff_ref", "Diff"],
  ];
  const seen = new Set<string>();
  for (const [key, label] of known) {
    if (key in json) {
      seen.add(key);
      push(label, json[key]);
    }
  }
  for (const [key, v] of Object.entries(json)) {
    if (seen.has(key) || key === "task_id" || key === "id") continue;
    push(key.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase()), v);
  }
  return rows.length ? rows : null;
}

/** diff_stats JSON → "+120 −30 · 4 files" (shape-tolerant). */
export function humaniseDiffStats(
  stats: Record<string, unknown> | null | undefined,
): string {
  if (!stats || !Object.keys(stats).length) return "";
  const num = (...keys: string[]): number | null => {
    for (const k of keys) {
      const v = stats[k];
      if (typeof v === "number" && Number.isFinite(v)) return v;
    }
    return null;
  };
  const add = num("additions", "added", "insertions", "lines_added");
  const del = num("deletions", "deleted", "lines_deleted", "removed");
  const files = num("files", "files_changed", "file_count", "changed_files");
  const parts: string[] = [];
  if (add !== null) parts.push(`+${add}`);
  if (del !== null) parts.push(`−${del}`);
  if (files !== null) parts.push(`${files} file${files === 1 ? "" : "s"}`);
  if (parts.length) return parts.join(" · ");
  // Unknown shape: labelled pairs, never a raw JSON blob.
  return Object.entries(stats)
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${String(v)}`)
    .join(" · ");
}

export interface CollapsedNotification<T> {
  item: T;
  count: number;
  ids: string[];
  /** Distinct sessions the group spans (Open targets the latest). */
  sessionIds: string[];
  /** True when any copy is unread, even if the latest is read. */
  unread: boolean;
}

/** Collapse identical notifications into one row with a count.
    Grouping deliberately IGNORES session_id (swarm3): when the proxy
    is down every session fails with the same "Session error /
    ECONNREFUSED" body, and session-scoped grouping showed 47 rows
    and a 47 badge for what is one event. Input is newest-first, so
    the kept item is the latest occurrence. */
export function collapseNotifications<
  T extends { id: string; kind: string; session_id?: string; title: string; body?: string; read?: number },
>(items: T[]): CollapsedNotification<T>[] {
  const out: CollapsedNotification<T>[] = [];
  const byKey = new Map<string, CollapsedNotification<T>>();
  for (const item of items) {
    const key = [item.kind, item.title, item.body || ""].join("\0");
    const hit = byKey.get(key);
    if (hit) {
      hit.count += 1;
      hit.ids.push(item.id);
      if (item.session_id && !hit.sessionIds.includes(item.session_id))
        hit.sessionIds.push(item.session_id);
      if (!item.read) hit.unread = true;
    } else {
      const row: CollapsedNotification<T> = {
        item, count: 1, ids: [item.id],
        sessionIds: item.session_id ? [item.session_id] : [],
        unread: !item.read,
      };
      byKey.set(key, row);
      out.push(row);
    }
  }
  return out;
}

/** Stale = claimed in-progress but untouched for a long while. */
export function staleLabel(
  updatedAt: number | undefined,
  nowMs: number,
  thresholdMs = 30 * 60 * 1000,
): string {
  if (!updatedAt) return "";
  const age = nowMs - updatedAt * 1000;
  if (age < thresholdMs) return "";
  const mins = Math.floor(age / 60000);
  const human = mins >= 2880
    ? `${Math.floor(mins / 1440)}d`
    : mins >= 60
      ? `${Math.floor(mins / 60)}h ${mins % 60}m`
      : `${mins}m`;
  return `stale · no update for ${human}`;
}

/** Notification bodies can carry raw upstream bytes (a gzipped 404
    body rendered as control-char garbage — swarm4). Strip
    non-printables; if what remains is mostly junk, say so plainly. */
export function sanitiseNotifBody(body: string | undefined): string {
  if (!body) return "—";
  const cleaned = body
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f\ufffd]/g, "")
    .replace(/\s+/g, " ")
    .trim();
  const junk = body.length - cleaned.length;
  if (!cleaned || junk > Math.max(8, body.length / 3)) {
    // Keep only the readable prefix: cut at the first token that is
    // mostly symbols / implausibly long (printable binary fragments).
    const words = cleaned.split(" ");
    const keep: string[] = [];
    for (const w of words) {
      const symbols = (w.match(/[^A-Za-z0-9.,_\-()/]/g) || []).length;
      if (w.length > 24 || symbols > Math.max(2, w.length / 3)) break;
      keep.push(w);
    }
    const prefix = keep.join(" ").slice(0, 80);
    return `${prefix ? prefix + " " : ""}(binary error detail omitted)`.trim();
  }
  return cleaned.length > 240 ? cleaned.slice(0, 240) + "…" : cleaned;
}
