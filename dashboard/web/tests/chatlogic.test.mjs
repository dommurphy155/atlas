// Chat pure-logic tests (slotState + trail + markdown cell splitting).
// Compiled with the project's esbuild — see dates.test.mjs for the pattern.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

function compileTs(relPath) {
  const out = join(mkdtempSync(join(tmpdir(), "atlas-test-")), "mod.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    // react is bundled (not external): the outfile lives in /tmp, where
    // bare "react" would not resolve for modules with runtime imports.
    [join(process.cwd(), "src", relPath), "--bundle", "--format=esm", "--loader:.png=dataurl", "--loader:.jpg=dataurl", "--loader:.svg=dataurl",
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const slot = await compileTs("pages/chat/slotState.ts");

test("emptySlot starts idle with no transcript", () => {
  const s = slot.emptySlot();
  assert.equal(s.sid, "");
  assert.equal(s.after, 0);
  assert.equal(s.streaming, "");
});

test("transcript cache is bounded (oldest evicted past cap)", () => {
  const cache = slot.transcriptCache;
  for (let i = 0; i < 40; i++) cache.set(`s${i}`, { messages: [], events: [] });
  assert.ok(cache.size <= 24, `size ${cache.size} exceeds cap`);
  assert.equal(cache.has("s0"), false); // oldest evicted
  assert.equal(cache.has("s39"), true); // newest retained
  // Re-setting an existing key refreshes it to newest (evicted last).
  cache.set("s39", { messages: [], events: [] });
  const keys = [...cache.keys()];
  assert.equal(keys[keys.length - 1], "s39");
});

test("nextTabSeq is unique and monotonic", () => {
  const a = slot.nextTabSeq();
  const b = slot.nextTabSeq();
  assert.notEqual(a, b);
});

test("drafts: unsent chats are local-only and leave nothing behind", () => {
  const d1 = slot.createDraft("claude", "Claude Code");
  const d2 = slot.createDraft("codex", "Codex");
  assert.ok(slot.isDraftId(d1.id));
  assert.notEqual(d1.id, d2.id);
  assert.equal(d1.draft, true);
  assert.equal(d1.agent, "claude");
  assert.equal(slot.getDraft(d1.id), d1);
  assert.equal(slot.getDraft("no-such-id"), null);
  assert.equal(slot.isDraftId("pending-123"), false);
  // Abandoning a draft removes it entirely.
  slot.clearDraft(d1.id);
  assert.equal(slot.getDraft(d1.id), null);
  // A failed first send restores the draft for retry.
  slot.restoreDraft(d1);
  assert.equal(slot.getDraft(d1.id), d1);
  slot.clearDraft(d1.id);
  slot.clearDraft(d2.id);
});

test("loading set tracks in-flight loads", () => {
  assert.equal(slot.loading.has("sess-1"), false);
  slot.loading.add("sess-1");
  assert.equal(slot.loading.has("sess-1"), true);
  slot.loading.delete("sess-1");
  assert.equal(slot.loading.has("sess-1"), false);
});

// --- nextLocalId + baseFromPathname (api module reads window at load) ---
globalThis.window = { location: { pathname: "/atlas/chat" } };
const send = await compileTs("pages/chat/useSend.ts");
const apiMod = await compileTs("lib/api.ts");

test("nextLocalId is unique even within the same millisecond", () => {
  const ids = new Set(Array.from({ length: 1000 }, () => send.nextLocalId()));
  assert.equal(ids.size, 1000);
});

test("baseFromPathname anchors /atlas to the path start", () => {
  assert.equal(apiMod.baseFromPathname("/atlas"), "/atlas");
  assert.equal(apiMod.baseFromPathname("/atlas/"), "/atlas");
  assert.equal(apiMod.baseFromPathname("/atlas/chat"), "/atlas");
  assert.equal(apiMod.baseFromPathname("/atlasfoo"), "");
  assert.equal(apiMod.baseFromPathname("/foo/atlas"), "");
  assert.equal(apiMod.baseFromPathname("/"), "");
  assert.equal(apiMod.BASE, "/atlas");
});

// --- workspace navigation: push only on real page change ---
const fakeReact = await import(
  pathToFileURL(join(process.cwd(), "tests", "fake-react.mjs")).href
);

async function compileWorkspace() {
  const dir = mkdtempSync(join(tmpdir(), "atlas-ws-"));
  const jsxStub = join(dir, "jsx.mjs");
  writeFileSync(jsxStub,
    "export const jsx=(t,p)=>({t,p}); export const jsxs=jsx; export const Fragment=Symbol('f');\n");
  const out = join(dir, "mod.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    [join(process.cwd(), "src", "lib", "workspace.ts"), "--bundle",
     "--format=esm", "--loader:.png=dataurl", "--loader:.jpg=dataurl", "--loader:.svg=dataurl",
     `--alias:react=${join(process.cwd(), "tests", "fake-react.mjs")}`,
     `--alias:react/jsx-runtime=${jsxStub}`,
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

test("workspace: open pushes, same-page open and hashchange do not", async () => {
  const pushes = [];
  const replaces = [];
  const listeners = new Map();
  globalThis.localStorage = {
    getItem: () => null,
    setItem: () => {},
  };
  globalThis.window = {
    location: { hash: "" },
    addEventListener: (ev, fn) => listeners.set(ev, fn),
    removeEventListener: (ev, fn) => {
      if (listeners.get(ev) === fn) listeners.delete(ev);
    },
  };
  globalThis.history = {
    pushState: (_s, _t, url) => { pushes.push(url); window.location.hash = url; },
    replaceState: (_s, _t, url) => { replaces.push(url); window.location.hash = url; },
  };
  fakeReact.__reset();
  const { useWorkspace } = await compileWorkspace();
  const renderWs = () => {
    fakeReact.__beginRender();
    const ws = useWorkspace();
    fakeReact.__commit();
    return ws;
  };
  let ws = renderWs();
  assert.equal(ws.page, "overview");
  assert.deepEqual(replaces, ["#overview"], "initial sync replaces");
  assert.deepEqual(pushes, []);

  ws.open("system");
  ws = renderWs();
  assert.equal(ws.page, "system");
  assert.deepEqual(pushes, ["#system"], "user navigation pushes");

  // Opening the current page must not arm a push for the next sync
  // (pushNext leak), and hashchange adoption must not push either.
  ws.open("system");
  ws = renderWs();
  window.location.hash = "#logs";
  listeners.get("hashchange")?.();
  ws = renderWs();
  assert.equal(ws.page, "logs");
  assert.deepEqual(pushes, ["#system"], "no spurious push after same-page open");
  fakeReact.__unmount();
});

// --- diff viewer + turn notifications (pure logic) ---
const diffMod = await compileTs("pages/chat/diff.ts");
const notifyMod = await compileTs("pages/chat/notify.ts");

test("diff: backend Edit payload parses with counts", () => {
  const arg = JSON.stringify({
    diff: 1, path: "/tmp/x.py",
    edits: [{ old: "a = 1\nb = 2\n", new: "a = 9\nb = 2\nc = 3\n" }],
  });
  const d = diffMod.parseDiff({ name: "Edit", arg });
  assert.equal(d.path, "/tmp/x.py");
  assert.equal(d.added, 2);
  assert.equal(d.removed, 1);
  assert.ok(d.lines.some((l) => l.kind === "ctx" && l.text === "b = 2"));
});

test("diff: Codex file_change output parses unified diff", () => {
  const output = JSON.stringify({
    type: "file_change",
    changes: [{ path: "src/a.ts", kind: "update",
                diff: "@@ -1,2 +1,2 @@\n-old\n+new\n same\n" }],
  });
  const d = diffMod.parseDiff({ name: "file_change", output });
  assert.equal(d.path, "src/a.ts");
  assert.equal(d.added, 1);
  assert.equal(d.removed, 1);
});

test("diff: non-edit calls and bash git-diff output are not diffs", () => {
  assert.equal(diffMod.parseDiff({ name: "Read", arg: "/tmp/x.py" }), null);
  assert.equal(
    diffMod.parseDiff({ name: "Bash", arg: "git diff",
                        output: "@@ -1 +1 @@\n-a\n+b\n" }),
    null,
  );
  assert.equal(diffMod.parseDiff({ name: "Edit", arg: "/tmp/x.py" }), null);
});

test("notify: only hidden tab, granted, long turn or approval", () => {
  const base = { enabled: true, permission: "granted", hidden: true };
  assert.equal(notifyMod.shouldNotify({ ...base, kind: "turn", durationMs: 21_000 }), true);
  assert.equal(notifyMod.shouldNotify({ ...base, kind: "turn", durationMs: 5_000 }), false);
  assert.equal(notifyMod.shouldNotify({ ...base, kind: "approval" }), true);
  assert.equal(notifyMod.shouldNotify({ ...base, hidden: false, kind: "approval" }), false);
  assert.equal(notifyMod.shouldNotify({ ...base, permission: "default", kind: "approval" }), false);
  assert.equal(notifyMod.shouldNotify({ ...base, enabled: false, kind: "approval" }), false);
});

const trail = await compileTs("pages/chat/trail.ts");

test("notice events stand alone in the trail (folder fallback note)", () => {
  const items = trail.buildTrail(
    [{ id: "m1", role: "user", content: "hi", ts: 1 }],
    [{ id: "e1", kind: "notice", text: "Folder /gone no longer exists — this chat is now working in /root.", ts: 2 }],
  );
  assert.equal(items.length, 2);
  assert.equal(items[1].kind, "notice");
  assert.match(items[1].ev.text, /no longer exists/);
});
