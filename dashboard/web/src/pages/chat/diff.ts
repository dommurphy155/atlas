// Diff parsing for agent file edits, from real tool-call data only:
//  - Claude/Hermes Edit/Write/MultiEdit: the backend stores a JSON payload
//    {"diff":1,"path":...,"edits":[{"old":...,"new":...}]} as the arg.
//  - Codex file_change: the result output is the item JSON with
//    changes:[{path, kind, diff}] where diff is unified-diff text.
//  - Patch-style tools: unified diff / apply_patch text in arg or output.
// Anything else returns null — no invented diffs.

export type DiffLine = { kind: "add" | "del" | "ctx" | "hunk"; text: string };
export type ParsedDiff = {
  path: string;
  lines: DiffLine[];
  added: number;
  removed: number;
};

const EDIT_NAME = /edit|write|patch|file_change|notebook/i;

function splitLines(s: string): string[] {
  if (!s) return [];
  const lines = s.split("\n");
  if (lines.length && lines[lines.length - 1] === "") lines.pop();
  return lines;
}

/** Line diff via LCS; bounded — huge sides fall back to del-all/add-all. */
export function lineDiff(oldText: string, newText: string): DiffLine[] {
  const a = splitLines(oldText);
  const b = splitLines(newText);
  if (a.length > 600 || b.length > 600) {
    return [
      ...a.map((text) => ({ kind: "del" as const, text })),
      ...b.map((text) => ({ kind: "add" as const, text })),
    ];
  }
  const dp: number[][] = Array.from({ length: a.length + 1 }, () =>
    new Array(b.length + 1).fill(0),
  );
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) {
      dp[i][j] =
        a[i] === b[j]
          ? dp[i + 1][j + 1] + 1
          : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) {
      out.push({ kind: "ctx", text: a[i] });
      i++;
      j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ kind: "del", text: a[i] });
      i++;
    } else {
      out.push({ kind: "add", text: b[j] });
      j++;
    }
  }
  while (i < a.length) out.push({ kind: "del", text: a[i++] });
  while (j < b.length) out.push({ kind: "add", text: b[j++] });
  return out;
}

function parseUnified(text: string): { path: string; lines: DiffLine[] } | null {
  if (!text || (!text.includes("@@") && !text.includes("*** Begin Patch"))) {
    return null;
  }
  let path = "";
  const lines: DiffLine[] = [];
  for (const raw of splitLines(text)) {
    if (raw.startsWith("+++ ")) {
      path = raw.slice(4).replace(/^b\//, "").trim();
      continue;
    }
    if (raw.startsWith("--- ") || raw.startsWith("diff --git") ||
        raw.startsWith("index ") || raw.startsWith("*** Begin Patch") ||
        raw.startsWith("*** End Patch")) {
      continue;
    }
    const fileHdr = raw.match(/^\*\*\* (?:Update|Add|Delete) File: (.+)$/);
    if (fileHdr) {
      path = fileHdr[1].trim();
      continue;
    }
    if (raw.startsWith("@@")) lines.push({ kind: "hunk", text: raw });
    else if (raw.startsWith("+")) lines.push({ kind: "add", text: raw.slice(1) });
    else if (raw.startsWith("-")) lines.push({ kind: "del", text: raw.slice(1) });
    else if (raw.startsWith(" ")) lines.push({ kind: "ctx", text: raw.slice(1) });
    else if (raw) lines.push({ kind: "ctx", text: raw });
  }
  return lines.length ? { path, lines } : null;
}

function finish(path: string, lines: DiffLine[]): ParsedDiff | null {
  if (!lines.length) return null;
  return {
    path,
    lines,
    added: lines.filter((l) => l.kind === "add").length,
    removed: lines.filter((l) => l.kind === "del").length,
  };
}

export function parseDiff(call: {
  name: string;
  arg?: string;
  output?: string;
}): ParsedDiff | null {
  const arg = call.arg || "";
  // Backend JSON payload (Edit/Write/MultiEdit/NotebookEdit).
  if (arg.startsWith("{")) {
    try {
      const p = JSON.parse(arg) as {
        diff?: number;
        path?: string;
        edits?: { old?: string; new?: string }[];
      };
      if (p.diff === 1 && Array.isArray(p.edits)) {
        const lines: DiffLine[] = [];
        p.edits.forEach((e, idx) => {
          if (idx > 0) lines.push({ kind: "hunk", text: "@@ edit " + (idx + 1) + " @@" });
          lines.push(...lineDiff(e.old || "", e.new || ""));
        });
        return finish(p.path || "", lines);
      }
    } catch {
      /* not a payload; fall through */
    }
  }
  // Codex file_change result JSON.
  const output = call.output || "";
  if (output.startsWith("{")) {
    try {
      const item = JSON.parse(output) as {
        changes?: { path?: string; diff?: string }[];
      };
      if (Array.isArray(item.changes) && item.changes.length) {
        const lines: DiffLine[] = [];
        let path = "";
        for (const ch of item.changes) {
          if (!path && ch.path) path = ch.path;
          if (item.changes.length > 1 && ch.path) {
            lines.push({ kind: "hunk", text: ch.path });
          }
          const uni = ch.diff ? parseUnified(ch.diff) : null;
          if (uni) lines.push(...uni.lines);
        }
        const done = finish(path, lines);
        if (done) return done;
      }
    } catch {
      /* not JSON; fall through */
    }
  }
  // Patch-style text, only for edit-like tools (a Bash `git diff` output
  // is command output, not an agent edit).
  if (EDIT_NAME.test(call.name)) {
    const uni = parseUnified(arg) || parseUnified(output);
    if (uni) return finish(uni.path || arg.split("\n")[0].slice(0, 200), uni.lines);
  }
  return null;
}

export function isEditCall(call: { name: string; arg?: string; output?: string }): boolean {
  return parseDiff(call) !== null;
}

/** Parse raw unified-diff text (e.g. `git diff` output from the Git
 *  panel backend) into the ParsedDiff shape DiffView renders. */
export function parseUnifiedDiff(text: string, path: string): ParsedDiff | null {
  const uni = parseUnified(text);
  if (!uni) return null;
  return finish(path || uni.path, uni.lines);
}
