// Critic batch 2 (items 4–6): palette ranking, roving maths, active
// model pinning, score labelling + static contracts for chrome/focus.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(join(web, p), "utf8");

function compileTs(relPath) {
  const out = join(mkdtempSync(join(tmpdir(), "atlas-test-")), "mod.mjs");
  execFileSync(
    join(web, "node_modules", ".bin", "esbuild"),
    [join(web, "src", relPath), "--bundle", "--format=esm", "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const kb = await compileTs("lib/keyboard.ts");
const mc = await compileTs("lib/modelCatalogue.ts");

const ITEMS = [
  { id: "chat", label: "Chat — new session", action: "new-session" },
  { id: "chat", label: "Chat — open terminal", action: "new-terminal" },
  { id: "system", label: "System Settings — run doctor", action: "doctor" },
  { id: "overview", label: "Overview", action: "", sectionLabel: "Overview", destinationLabel: "Overview" },
  { id: "chat", label: "Chat", action: "", sectionLabel: "Chat", destinationLabel: "Chat" },
  { id: "config", label: "System Settings · Configuration", action: "", sectionLabel: "Configuration", destinationLabel: "System Settings" },
  { id: "system", label: "System Settings · Infrastructure", action: "", sectionLabel: "Infrastructure", destinationLabel: "System Settings" },
];

test("palette: exact page outranks actions (chat/settings never execute)", () => {
  assert.equal(kb.rankPalette(ITEMS, "chat")[0].action, "");
  assert.equal(kb.rankPalette(ITEMS, "chat")[0].id, "chat");
  const settings = kb.rankPalette(ITEMS, "settings");
  assert.equal(settings[0].action, "");
  assert.ok(settings.findIndex((i) => i.action === "doctor") > 0);
  // Action-only terms still find the action first.
  assert.equal(kb.rankPalette(ITEMS, "doctor")[0].action, "doctor");
  assert.equal(kb.rankPalette(ITEMS, "new session")[0].action, "new-session");
  // Empty query: Enter opens a page, never runs an action.
  assert.equal(kb.rankPalette(ITEMS, "")[0].action, "");
});

test("rovingIndex wraps and handles Home/End/orientation", () => {
  assert.equal(kb.rovingIndex("ArrowDown", 0, 3), 1);
  assert.equal(kb.rovingIndex("ArrowDown", 2, 3), 0);
  assert.equal(kb.rovingIndex("ArrowUp", 0, 3), 2);
  assert.equal(kb.rovingIndex("Home", 2, 3), 0);
  assert.equal(kb.rovingIndex("End", 0, 3), 2);
  assert.equal(kb.rovingIndex("ArrowRight", 0, 3, "horizontal"), 1);
  assert.equal(kb.rovingIndex("ArrowDown", 0, 3, "horizontal"), -1);
  assert.equal(kb.rovingIndex("Tab", 0, 3), -1);
});

const M = (id, extra = {}) => ({
  id, name: id, provider: "openrouter", context: "128k", tasks: ["chat"],
  prompt_price: 0, completion_price: 0, is_free: true, score_hint: 0.5, ...extra,
});

test("active model pinned when missing from catalogue, marked synthetic", () => {
  const out = mc.withActivePinned([M("a:free")], {
    activeId: "meta/muse-ember-1.1:free", activeProvider: "openrouter",
    provider: "openrouter",
  });
  assert.equal(out[0].id, "meta/muse-ember-1.1:free");
  assert.equal(out[0].pinnedActive, true);
  assert.equal(out.length, 2);
  // Already present: untouched. Wrong provider tab: untouched.
  assert.equal(mc.withActivePinned([M("x")], {
    activeId: "x", activeProvider: "openrouter", provider: "openrouter",
  }).length, 1);
  assert.equal(mc.withActivePinned([M("a")], {
    activeId: "x", activeProvider: "openrouter", provider: "nvidia",
  }).length, 1);
  // Non-matching search does not force it in.
  assert.equal(mc.withActivePinned([], {
    activeId: "x", activeProvider: "openrouter", provider: "openrouter",
    query: "zzz",
  }).length, 0);
});

test("score: 0 is no-signal dash, never 0.00; recommended skips pinned", () => {
  assert.equal(mc.scoreLabel(0), "—");
  assert.equal(mc.scoreLabel(undefined), "—");
  assert.equal(mc.scoreLabel(0.876), "0.88");
  assert.match(mc.SCORE_EXPLAIN, /not a quality/);
  assert.equal(mc.recommendedId([M("pin", { pinnedActive: true }), M("top")]), "top");
});

test("static: skip link, main landmark, page titles, terminal escape", () => {
  const app = read("src/App.tsx");
  assert.match(app, /skip-link/);
  assert.match(app, /id="main-content"/);
  assert.match(app, /document\.title/);
  const term = read("src/pages/chat/TerminalPane.tsx");
  assert.match(term, /attachCustomKeyEventHandler/);
  assert.match(term, /atlas:open-palette/);
  assert.match(read("src/pages/chat/SessionSidebar.tsx"), /rovingIndex/);
  assert.match(read("src/components/Sidebar.tsx"), /ArrowRight/);
  assert.match(read("src/components/ui.tsx"), /trapTab/);
});
