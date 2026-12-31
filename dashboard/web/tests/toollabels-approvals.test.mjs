// Tool-row human labels/redaction + approval vanish/dedupe.
// Regression: operator rows rendered `agents status {"args":{}}`,
// `agents delegate {"args":{"agent":"claude","prompt":"Say hi."}}`,
// `sessions read {"args":{"session_id":"d8d..."}}`, and resolved
// approval cards lingered stacked while the session was active.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

function compileTs(relPath) {
  const out = join(mkdtempSync(join(tmpdir(), "atlas-test-")), "mod.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    [join(process.cwd(), "src", relPath), "--bundle", "--format=esm",
     "--loader:.png=dataurl", "--loader:.jpg=dataurl",
     "--loader:.svg=dataurl", "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

globalThis.window = { location: { pathname: "/atlas/chat" } };
const tl = await compileTs("pages/chat/toolLabels.ts");
const card = await compileTs("pages/chat/ApprovalCard.tsx");
const room = await compileTs("pages/chat/room/roomTypes.ts");

const SID = "d8d12345-6789-4abc-9def-0123456789ab";
const args = (o) => JSON.stringify({ args: o });

test("operator labels are human, no raw args", () => {
  assert.equal(tl.humanToolLabel("atlas.agents.status", args({})),
    "Checking agents");
  assert.equal(
    tl.humanToolLabel("atlas.agents.delegate",
      args({ agent: "claude", prompt: "Say hi." })),
    "Delegating to Claude");
  assert.equal(
    tl.humanToolLabel("atlas.sessions.read", args({ session_id: SID })),
    "Reading session");
  // Once the result lands, the row names whose session it read.
  assert.equal(
    tl.humanToolLabel("atlas.sessions.read", args({ session_id: SID }),
      JSON.stringify({ session: { id: SID, agent: "claude" } })),
    "Reading Claude session");
  assert.equal(tl.humanToolLabel("atlas.approvals.pending", args({})),
    "Checking approvals");
  assert.equal(tl.humanToolLabel("atlas.harness.apply",
    args({ harness: "codex" })), "Setting up Codex");
  // Unknown operator tool still humanises, never dotted raw name.
  assert.equal(tl.humanToolLabel("atlas.future.thing_now", args({})),
    "Future thing now");
});

test("other agents keep human labels; MCP names humanise", () => {
  assert.equal(tl.humanToolLabel("Read", "/root/atlas/x.py"), "Reading file");
  assert.equal(tl.humanToolLabel("Bash", "ls -la"), "Running command");
  assert.equal(tl.humanToolLabel("command_execution", "ls"),
    "Running command");
  assert.equal(tl.humanToolLabel("web_search", "atlas"), "Searching the web");
  assert.equal(tl.humanToolLabel("mcp__github__create_issue", "{}"),
    "Create issue");
});

test("collapsed summary never leaks prompt, ids, or raw JSON", () => {
  assert.equal(tl.humanArgSummary("atlas.agents.status", args({})), "");
  assert.equal(tl.humanArgSummary("atlas.agents.delegate",
    args({ agent: "claude", prompt: "Say hi." })), "");
  assert.equal(tl.humanArgSummary("atlas.sessions.read",
    args({ session_id: SID })), "");
  assert.equal(tl.humanArgSummary("atlas.sessions.search",
    args({ query: "bin reminder" })), "bin reminder");
  assert.equal(tl.humanArgSummary("atlas.models.switch_global",
    args({ provider: "kilo", model: "kilo-auto/free" })),
    "kilo/kilo-auto/free");
  // Plain summaries from other agents pass through (path/command).
  assert.equal(tl.humanArgSummary("Bash", "git status --short"),
    "git status --short");
  assert.equal(tl.humanArgSummary("Read", "/root/atlas/x.py"),
    "/root/atlas/x.py");
  // Generic JSON args: only safe fields surface.
  assert.equal(tl.humanArgSummary("mcp__x__y",
    JSON.stringify({ session_id: SID, query: "hello" })), "hello");
  assert.equal(tl.humanArgSummary("mcp__x__y",
    JSON.stringify({ session_id: SID, prompt: "secret prompt" })), "");
  // Diff payloads render as diffs, not as a summary.
  assert.equal(tl.humanArgSummary("Edit",
    JSON.stringify({ diff: 1, path: "x.py", edits: [] })), "");
});

test("redaction truncates ids and blanks secrets everywhere", () => {
  const out = tl.redactIds(
    `session ${SID} {"session_id":"${SID}","api_key":"sk-live-123"}`);
  assert.ok(!out.includes(SID), out);
  assert.ok(out.includes("d8d12345…"), out);
  assert.ok(!out.includes("sk-live-123"), out);
  const dbg = tl.debugDetails(args({ session_id: SID, prompt: "hi" }),
    JSON.stringify({ session: { id: SID, agent: "claude" } }));
  assert.ok(!dbg.includes(SID), dbg);
  assert.ok(dbg.includes("d8d12345…"), dbg);
  // Commands users approve stay readable.
  assert.equal(tl.redactIds("rm -rf /tmp/build && make"),
    "rm -rf /tmp/build && make");
});

test("approval title humanises operator asks, detail ids redacted", () => {
  assert.equal(tl.humanApprovalTitle("atlas.agents.delegate",
    "atlas.agents.delegate: Tier 2 operator action",
    "Delegate to claude: Say hi."), "Delegating to Claude");
  assert.equal(tl.humanApprovalTitle("Bash", "Bash: run command",
    "ls -la"), "Bash: run command");
});

function ev(kind, meta, extra = {}) {
  return { id: meta.approval_id || kind, kind, name: meta.tool || "",
    text: meta.approval_id || "", meta: JSON.stringify(meta), ...extra };
}
const delegateAsk = (id) => ev("approval_request", {
  approval_id: id, tool: "atlas.agents.delegate",
  title: "atlas.agents.delegate: Tier 2 operator action",
  detail: "Delegate to claude: Say hi.", can_always: true,
  expires_at: 9999999999,
});

test("identical pending approvals dedupe into one card with all ids", () => {
  const approvals = card.approvalsFromEvents(
    [delegateAsk("a1"), delegateAsk("a2")]);
  assert.equal(approvals.length, 1);
  assert.deepEqual(approvals[0].ids, ["a1", "a2"]);
  assert.equal(approvals[0].title, "Delegating to Claude");
  assert.equal(card.pendingApprovals(approvals).length, 1);
});

test("resolved approvals vanish; repeat ask after decision is new", () => {
  const events = [delegateAsk("a1"),
    ev("approval_decision", { approval_id: "a1", decision: "allow" })];
  assert.equal(card.pendingApprovals(card.approvalsFromEvents(events)).length, 0);
  const again = card.approvalsFromEvents([...events, delegateAsk("a3")]);
  assert.equal(again.length, 2);
  assert.deepEqual(card.pendingApprovals(again).map((a) => a.id), ["a3"]);
});

test("local decision hides card instantly (count updates on tap)", () => {
  const approvals = card.approvalsFromEvents(
    [delegateAsk("a1"), delegateAsk("a2"),
     ev("approval_request", { approval_id: "b1", tool: "Bash",
       title: "Bash", detail: "ls" })]);
  assert.equal(card.pendingApprovals(approvals).length, 2);
  // Tapping allow on the deduped delegate card removes it at once,
  // before any server decision frame arrives.
  const after = card.pendingApprovals(approvals, new Set(["a1", "a2"]));
  assert.deepEqual(after.map((a) => a.id), ["b1"]);
});

test("room approvals dedupe identical pending, keep distinct tasks", () => {
  const base = { agent: "claude", task_id: "t1", kind: "bash",
    action: "rm -rf build", status: "pending" };
  const deduped = room.dedupeRoomApprovals([
    { id: "r1", ...base }, { id: "r2", ...base },
    { id: "r3", ...base, task_id: "t2" },
    { id: "r4", ...base, status: "allowed" },
  ]);
  assert.equal(deduped.length, 2);
  assert.deepEqual(deduped[0].ids, ["r1", "r2"]);
});

test("rendering: no resolved-card branch, details behind toggle", () => {
  const row = readFileSync(join(process.cwd(),
    "src/pages/chat/ActivityRow.tsx"), "utf8");
  assert.match(row, /humanToolLabel\(call\.name, call\.arg, call\.output\)/);
  assert.match(row, /humanArgSummary\(call\.name, call\.arg\)/);
  assert.match(row, /debugDetails\(call\.arg, call\.output\)/);
  assert.ok(!row.includes("diff ? diff.path : call.arg"),
    "raw arg no longer the header text");
  const conv = readFileSync(join(process.cwd(),
    "src/pages/chat/Conversation.tsx"), "utf8");
  assert.match(conv, /pendingApprovals\(approvals, locallyResolved\)/);
  assert.ok(!conv.includes('session.status === "active"') ||
    !conv.includes("visibleApprovals = approvals.filter"),
    "resolved cards no longer pinned while active");
  const roomSrc = readFileSync(join(process.cwd(),
    "src/pages/chat/room/RoomWorkspace.tsx"), "utf8");
  assert.match(roomSrc, /dedupeRoomApprovals\(approvals\)/);
  assert.match(roomSrc, /setResolvedApprovalIds/);
});

test("delegation expanded details are human, populated, redacted", () => {
  const output = JSON.stringify({
    session: { id: SID, agent: "claude", title: "Audit ~/atlas folder",
      cwd: "/root/atlas", status: "idle" },
    delegation: { state: "running", agent: "claude",
      target_session_id: SID },
    watcher: { registered: true, status: "watching" },
    queued: true,
    card: { kind: "delegation", title: "Delegated", data: {
      session: { id: SID, agent: "claude",
        title: "Audit ~/atlas folder", cwd: "/root/atlas" },
      delegation: { state: "running", agent: "claude" },
      watcher: { registered: true, status: "watching" },
    } },
  });
  const rows = tl.humanToolDetails(
    "atlas.agents.delegate",
    args({ agent: "claude", cwd: "/root/atlas",
      prompt: `Inspect Atlas, session ${SID}` }),
    output, "ok");
  const by = Object.fromEntries(rows.map((r) => [r.label, r.value]));
  assert.equal(by.status, "Running");
  assert.equal(by.agent, "Claude");
  assert.equal(by.session, "Audit ~/atlas folder");
  assert.equal(by.folder, "/root/atlas");
  assert.match(by.task, /Inspect Atlas/);
  assert.match(by["follow-up"], /Watching/);
  assert.ok(!JSON.stringify(rows).includes(SID));
  assert.ok(!JSON.stringify(rows).includes('"args"'));
  assert.match(tl.debugDetails(" ", ""),
    /No raw arguments or output/);
});

test("health/brain/generic operator details are populated, never blank", () => {
  const health = tl.humanToolDetails("atlas.health.overview", args({}),
    JSON.stringify({
      proxy: { reachable: true, proxy: { status: "ok" },
        keys: { total: 10, healthy: 9 } },
      runtime: { running: false, message: "stopped" },
      provider: "openrouter", default_model: "nemotron:free",
      busy_sessions: [SID], kill_switch: false,
      card: { kind: "health", title: "Health", data: {} },
    }), "ok");
  const hb = Object.fromEntries(health.map((r) => [r.label, r.value]));
  assert.match(hb.proxy, /reachable yes/);
  assert.equal(hb.provider, "openrouter");
  assert.equal(hb["default model"], "nemotron:free");
  assert.ok(health.every((r) => r.label && r.value));
  assert.ok(!JSON.stringify(health).includes(SID));

  const brain = tl.humanToolDetails("atlas.brain.status",
    args({ lane: "planner" }),
    JSON.stringify({
      provider: "kilo", model: "solar-mini:free",
      cost_label: "Free · no key", lane: "planner",
      policy: "auto_free", available: true,
      reason: "tool-calling proven",
      card: { kind: "brain", title: "Brain", data: {} },
    }), "ok");
  const bb = Object.fromEntries(brain.map((r) => [r.label, r.value]));
  assert.match(bb.model, /kilo\/solar-mini/);
  assert.equal(bb["cost label"], "Free · no key");
  assert.equal(bb.lane, "planner");
  assert.ok(brain.every((r) => r.label && r.value));

  // Unknown shape still summarises; empty output says so in words.
  const generic = tl.humanToolDetails("atlas.future.thing", args({}),
    JSON.stringify({ widgets: [{ name: "alpha" }, { name: "beta" }],
      enabled: true, session_id: SID }), "ok");
  assert.ok(generic.length > 1);
  assert.ok(generic.every((r) => r.label && r.value));
  assert.ok(!JSON.stringify(generic).includes(SID));
  const empty = tl.humanToolDetails("atlas.health.overview",
    args({}), "", "ok");
  assert.ok(empty.length > 1);
  assert.ok(empty.every((r) => r.label && r.value));
});
