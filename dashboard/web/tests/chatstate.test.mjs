// Persisted chat workspace normalisation: malformed/legacy localStorage
// state must never crash Chat on refresh (the iPad
// "undefined is not an object (evaluating 'i.id.startsWith')" crash).
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

function compileTs(relPath) {
  const out = join(mkdtempSync(join(tmpdir(), "atlas-test-")), "mod.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    [join(process.cwd(), "src", relPath), "--bundle", "--format=esm",
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const cs = await compileTs("pages/chat/chatState.ts");
globalThis.window = { location: { pathname: "/atlas/chat" } };
const slotOps = await compileTs("pages/chat/useSlotOps.ts");
const slot = await compileTs("pages/chat/slotState.ts");

const agentTab = (id, agent = "claude") =>
  ({ kind: "agent", id, agent, label: `Chat ${id}`, status: "idle" });

test("tab without an id is dropped, valid tabs/panes survive (the crash)", () => {
  const s = cs.normaliseChatState({
    tabs: [
      agentTab("s1"),
      { kind: "terminal", agent: "", label: "Terminal-1" }, // no id: crashed restore
      agentTab("s2", "codex"),
      null,
      "junk",
      { kind: "agent", id: 42, agent: "claude", label: "numeric id" },
      { kind: "agent", id: "", agent: "claude", label: "empty id" },
    ],
    activeTab: "s1",
    panes: ["s2", null, undefined, { id: "s2" }, "gone"],
    ratio: 0.5,
    focused: "b",
  });
  assert.deepEqual(s.tabs.map((t) => t.id), ["s1", "s2"]);
  assert.equal(s.activeTab, "s1");
  assert.deepEqual(s.panes, ["s2"]);
  assert.equal(s.focused, "b");
});

test("legacy two-pane split/splitId migrates", () => {
  const s = cs.normaliseChatState({
    tabs: [agentTab("s1"), agentTab("s2", "hermes")],
    activeTab: "s1",
    split: true,
    splitId: "s2",
    ratio: 0.6,
    focused: "b",
  });
  assert.deepEqual(s.panes, ["s2"]);
  assert.equal(s.ratio, 0.6);
});

test("terminal pane/tab restores with defaults repaired", () => {
  const s = cs.normaliseChatState({
    tabs: [
      agentTab("s1"),
      { kind: "terminal", id: "term-1", cwd: "/root", forSession: "s1" },
    ],
    activeTab: "term-1",
    panes: ["s1"],
    focused: "a",
  });
  assert.equal(s.tabs[1].kind, "terminal");
  assert.equal(s.tabs[1].label, "Terminal");
  assert.equal(s.tabs[1].cwd, "/root");
  assert.deepEqual(s.panes, ["s1"]);
});

test("drafts, pending, duplicates and agent-less tabs never restore", () => {
  const s = cs.normaliseChatState({
    tabs: [
      agentTab("draft-123"),
      agentTab("pending-9"),
      agentTab("s1"),
      agentTab("s1"),
      { kind: "agent", id: "s2", label: "no agent" },
    ],
    activeTab: "draft-123",
    panes: ["s1", "s1"],
    focused: "d",
  });
  assert.deepEqual(s.tabs.map((t) => t.id), ["s1"]);
  assert.equal(s.activeTab, "s1"); // repaired to first real tab
  assert.deepEqual(s.panes, []); // pane == active, duplicate dropped
  assert.equal(s.focused, "a"); // repaired: no pane d exists
});

test("garbage shapes fall back to an empty usable workspace", () => {
  for (const raw of [null, undefined, 42, "x", [], {}, { tabs: "no" },
                     { tabs: null }, { tabs: [null, null] }]) {
    const s = cs.normaliseChatState(raw);
    assert.deepEqual(s.tabs, []);
    assert.equal(s.activeTab, "");
    assert.deepEqual(s.panes, []);
  }
  assert.deepEqual(cs.parseChatState("{not json").tabs, []);
  assert.deepEqual(cs.parseChatState(null).tabs, []);
  assert.deepEqual(cs.parseChatState("").tabs, []);
});

test("ratio is clamped to a sane split", () => {
  const base = { tabs: [agentTab("s1")], activeTab: "s1", panes: [] };
  assert.equal(cs.normaliseChatState({ ...base, ratio: 0.99 }).ratio, 0.5);
  assert.equal(cs.normaliseChatState({ ...base, ratio: NaN }).ratio, 0.5);
  assert.equal(cs.normaliseChatState({ ...base, ratio: "0.3" }).ratio, 0.5);
  assert.equal(cs.normaliseChatState({ ...base, ratio: 0.3 }).ratio, 0.3);
});

test("isRestorableId / isDraftId tolerate unknown values", () => {
  for (const v of [undefined, null, 0, {}, [], ""]) {
    assert.equal(cs.isRestorableId(v), false);
    assert.equal(slot.isDraftId(v), false);
  }
  assert.equal(cs.isRestorableId("s1"), true);
  assert.equal(slot.isDraftId("draft-1"), true);
});

test("transcript rows without ids get stable synthetic ids", () => {
  const msgs = slotOps.normaliseMessages([
    { role: "user", content: "hi", ts: 1 },
    null,
    { id: "m2", role: "assistant", content: "yo", ts: 2 },
    { id: 7, content: 9 },
  ]);
  assert.equal(msgs.length, 3);
  assert.ok(msgs.every((m) => typeof m.id === "string" && m.id));
  assert.equal(msgs[1].id, "m2");
  assert.equal(msgs[2].content, "");
  const evs = slotOps.normaliseEvents([{ kind: "tool_use" }, null, "x"]);
  assert.equal(evs.length, 1);
  assert.ok(typeof evs[0].id === "string" && evs[0].id);
  assert.deepEqual(slotOps.normaliseMessages(undefined), []);
  assert.deepEqual(slotOps.normaliseEvents("nope"), []);
});
