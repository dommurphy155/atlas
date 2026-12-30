// Critic batch 3 (items 7–10): humanising, dedupe, stale flags,
// drill-down contracts + static contracts for the scary-copy fixes.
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

const h = await compileTs("lib/humanise.ts");

test("digest humanised: no task ids, plain states, labelled budget", () => {
  const out = h.humaniseDigest([
    "Room: Fix login (active) cwd=/home/x/proj",
    "Board: pending 1, in_progress 2",
    "Members: hermes=idle, claude=working; write-owner claude",
    "- [task_abc123] claude: Fix thing (in_progress, cycle 1, 2340m)",
    "Budget: chain steps 3/20 (soft 12), activations 9, tokens 100 (in 80 / out 20), tool calls 4, harness turns 6, review cycles max 3",
  ].join("\n"));
  assert.ok(!out.includes("task_abc123"), out);
  assert.ok(out.includes("Claude: Fix thing (in progress"), out);
  assert.ok(out.includes("39h 0m ago"), out);
  assert.ok(out.includes("Hermes idle"), out);
  assert.ok(out.includes("2 in progress"), out);
  assert.ok(out.includes("busiest chain 3 of 20"), out);
  assert.ok(out.includes("header counts all chains"), out);
});

test("result JSON becomes labelled rows, ids dropped", () => {
  const rows = h.humaniseResultJson({
    status: "DONE", task_id: "t1", files_changed: ["a.ts", "b.ts"],
    tests_run: "npm test — pass", unverified: "phone layout",
  });
  const text = rows.map((r) => `${r.label}: ${r.value}`).join("\n");
  assert.ok(text.includes("Outcome: DONE"));
  assert.ok(text.includes("Files changed: a.ts, b.ts"));
  assert.ok(!text.includes("t1"));
  assert.equal(h.humaniseResultJson(null), null);
});

test("diff stats humanised, never raw JSON", () => {
  assert.equal(
    h.humaniseDiffStats({ additions: 120, deletions: 30, files: 4 }),
    "+120 · −30 · 4 files",
  );
  assert.ok(!h.humaniseDiffStats({ weird_key: 3 }).includes("{"));
  assert.equal(h.humaniseDiffStats({}), "");
});

test("notifications collapse identical spam with counts", () => {
  const n = (id) => ({ id, kind: "done", session_id: "s1", title: "Done", body: "x" });
  const out = h.collapseNotifications([n("1"), n("2"), n("3"),
    { id: "4", kind: "failed", session_id: "s1", title: "Failed", body: "y" }]);
  assert.equal(out.length, 2);
  assert.equal(out[0].count, 3);
  assert.deepEqual(out[0].ids, ["1", "2", "3"]);
});

test("stale label only after threshold, human age", () => {
  const now = 1_800_000_000_000;
  assert.equal(h.staleLabel(now / 1000 - 600, now), "");
  assert.ok(h.staleLabel(now / 1000 - 39 * 3600, now).includes("39h"));
  assert.equal(h.staleLabel(undefined, now), "");
});

test("item 7 contracts: drill-down links + failed filter + dates", () => {
  const live = read("src/pages/Live.tsx");
  assert.ok(live.includes("isFailed"), "failed includes open/stalled");
  assert.ok(live.includes('drillTo({ page: "logs"'), "request → logs");
  assert.ok(live.includes('drillTo({ page: "keypool"'), "request → key");
  assert.ok(live.includes("Why it failed"), "modal gives a reason");
  assert.ok(live.includes("shortDate(r.ts)"), "dates, not bare clock");
  const overview = read("src/pages/Overview.tsx");
  assert.ok(overview.includes("requestId: e.id"), "overview error drills in");
  const logs = read("src/pages/Logs.tsx");
  assert.ok(logs.includes("latest 250"), "tail labelled");
  assert.ok(logs.includes("onDrill"), "logs receives drill");
  const keys = read("src/pages/Keypool.tsx");
  assert.ok(keys.includes("cover all"), "global key search labelled");
  assert.ok(!keys.includes("apply to this page"), "page-local search gone");
});

test("item 8 contracts: picker clamp, refuse broad, clear inspector", () => {
  const menu = read("src/pages/chat/GlassMenu.tsx");
  assert.ok(menu.includes('position: "fixed"'), "viewport-clamped menu");
  assert.ok(menu.includes("window.innerHeight"), "flips/clamps vertically");
  const picker = read("src/pages/chat/FolderPicker.tsx");
  assert.ok(picker.includes("refuseBroad"), "broad folders refused");
  const room = read("src/pages/chat/room/RoomWorkspace.tsx");
  assert.ok(room.includes("clearInspector"), "draft clears inspector");
  assert.ok(room.includes("humaniseDigest"), "digest humanised");
  assert.ok(room.includes("staleLabel"), "stale flags");
  assert.ok(room.includes("pending means queued work"), "approvals vs board explained");
});

test("item 9 contracts: type floor, touch inputs, stacked tables, one header", () => {
  const tokens = read("src/styles/tokens.css");
  assert.ok(tokens.includes("--t-base: calc(14px * var(--text-scale))"));
  assert.ok(tokens.includes("--t-2xs: calc(11px * var(--text-scale))"));
  const shell = read("src/styles/shell.css");
  assert.ok(shell.includes("font-size: 16px !important"), "iOS zoom guard");
  assert.ok(shell.includes(".table.stack-table"), "phone tables stack");
  assert.ok(shell.includes("min-height: 44px"), "touch targets");
  const app = read("src/App.tsx");
  assert.ok(!app.includes("subnav-title"), "double header band removed");
});

test("item 10 contracts: login, audit, stop dialog, bell, taxonomy, config", () => {
  const login = read("src/pages/Login.tsx");
  assert.ok(login.includes("Show password") || login.includes("Hide password"));
  assert.ok(login.includes("atlas dashboard change-password"), "forgot explained");
  assert.ok(login.includes("lockedFor"), "lockout countdown");
  const security = read("src/pages/Security.tsx");
  assert.ok(!security.includes("possible tampering detected"), "no scary assertion");
  assert.ok(security.includes("Nothing is wrong"), "unconfigured audit explained");
  const system = read("src/pages/System.tsx");
  assert.ok(system.includes('modal.unit === "dashboard"'), "per-unit dialog copy");
  assert.ok(system.includes("atlas dashboard start"), "dashboard stop consequence");
  const sidebar = read("src/components/Sidebar.tsx");
  assert.ok(!sidebar.includes("Providers & Routing"));
  assert.ok(!sidebar.includes("System Settings"));
  assert.ok(sidebar.includes("nav-section-chev") && sidebar.includes("aria-expanded={isGroupOpen}"), "group expand affordance");
  const config = read("src/pages/Config.tsx");
  assert.ok(config.includes("Always use the default model"), "English labels");
  assert.ok(!config.includes("Password to apply"), "no password re-entry to apply");
  const centre = read("src/pages/chat/NotificationCentre.tsx");
  assert.ok(centre.includes("collapseNotifications"), "bell dedupe");
});
