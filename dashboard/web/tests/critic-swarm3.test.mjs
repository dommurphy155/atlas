// Critic swarm3 remaining top issues: proxy-down chat, bell grouping,
// key-count wording, loading skeleton, keyboard regression, drilldown
// reset, logs collapse copy, inspector terminal reason, room header /
// stale timeline, Defa truncation, chrome merge, Switch clipping.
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

test("bell groups identical errors across sessions, badge is 1 event", () => {
  const n = (id, sid, readFlag = 0) => ({
    id, kind: "failed", session_id: sid, title: "Session error",
    body: "API Error: Connection refused (ECONNREFUSED)", read: readFlag,
  });
  const items = Array.from({ length: 47 }, (_, i) => n(String(i), `s${i}`));
  items.push({ id: "x", kind: "done", session_id: "s1",
               title: "Session completed", body: "Hey.", read: 0 });
  const out = h.collapseNotifications(items);
  assert.equal(out.length, 2);
  assert.equal(out[0].count, 47);
  assert.equal(out[0].sessionIds.length, 47);
  assert.equal(out[0].item.id, "0", "latest (newest-first input) kept");
  assert.equal(out[0].unread, true);
  // Unread if ANY copy unread, even when latest is read.
  const mixed = h.collapseNotifications([n("1", "a", 1), n("2", "b", 0)]);
  assert.equal(mixed[0].unread, true);
});

test("chat proxy-down: banner + Start + grey dots + fail-fast send", () => {
  const chat = read("src/pages/chat/Chat.tsx");
  assert.ok(chat.includes("chat-proxy-banner"), "banner in chat");
  assert.ok(chat.includes("ProxyAction"), "Start/Restart in banner");
  assert.ok(chat.includes("proxyDown={proxyDown}"), "dots + pane get truth");
  assert.ok(chat.includes("usePolling(loadAgents, 15000)"), "proxy truth refreshes");
  const picker = read("src/pages/chat/AgentPicker.tsx");
  assert.ok(picker.includes('proxyDown && a.configured'), "grey dot when down");
  assert.ok(picker.includes("var(--text-3)"), "grey, not green");
  const conv = read("src/pages/chat/Conversation.tsx");
  assert.ok(conv.includes("if (proxyDown)"), "submit fails fast");
  assert.ok(conv.includes("your message is kept here"), "draft kept, said so");
  assert.ok(conv.includes('aria-label={proxyDown'), "send named for SR");
});

test("key count wording: one number one meaning on Overview", () => {
  const ov = read("src/pages/Overview.tsx");
  assert.ok(!ov.includes("configured?.enabled)} keys configured"),
    "enabled count no longer labelled configured");
  const occurrences = ov.split("keys configured (${fmt(configured?.enabled)} enabled)").length - 1;
  assert.equal(occurrences, 2, "banner + card use identical wording");
});

test("loading skeleton, no no-agents flash, stuck pane recovers", () => {
  const pane = read("src/pages/chat/PaneView.tsx");
  assert.ok(pane.includes("if (p.loading)"), "skeleton while loading");
  assert.ok(pane.includes('aria-busy="true"'));
  assert.ok(pane.includes("could not be opened"), "stuck state explains + New chat");
  assert.ok(!pane.includes("<p>Opening a new chat"), "no stuck spinner copy");
  const chat = read("src/pages/chat/Chat.tsx");
  assert.ok(chat.includes("loading={!agentsLoaded || sessionsLoading}"));
  assert.ok(chat.includes("notifLoaded"), "badge gated on load");
  assert.ok(chat.includes('n.kind !== "done"'), "completions do not badge");
  const picker = read("src/pages/chat/AgentPicker.tsx");
  assert.ok(picker.includes("skeleton-chip"), "agent chips skeleton");
});

test("session delete keyboard regression fixed", () => {
  const side = read("src/pages/chat/SessionSidebar.tsx");
  assert.ok(!side.includes("onKeyDown={(e) => e.stopPropagation()}"),
    "action buttons no longer swallow arrows");
  assert.ok(side.includes("ArrowRight"), "right walks rename -> delete");
  const tabs = read("src/pages/chat/TabBar.tsx");
  assert.ok(!tabs.includes("onKeyDown={(e) => e.stopPropagation()}"),
    "tab close no longer a dead end");
  assert.ok(tabs.includes('"ArrowDown"'), "down from tab reaches close");
});

test("drilldown resets stale state everywhere", () => {
  const live = read("src/pages/Live.tsx");
  assert.ok(live.includes('setQ(intent.q ?? "")'));
  assert.ok(live.includes("setOnlyErr(!!intent.failedOnly)"));
  assert.ok(live.includes("setInsp(null)"), "stale inspector closed");
  const logs = read("src/pages/Logs.tsx");
  assert.ok(logs.includes('setLevel(intent.level ?? "")'));
  const keys = read("src/pages/Keypool.tsx");
  assert.ok(keys.includes("setSel(new Set())"), "stale selection cleared");
  const drill = read("src/lib/drilldown.ts");
  assert.ok(drill.includes("30_000"), "stale intents expire");
});

test("inspector terminal reason, done retry note not a failure", () => {
  const live = read("src/pages/Live.tsx");
  assert.ok(live.includes("if (!isFailed(r)) return \"\""),
    "done requests get no why-it-failed");
  assert.ok(live.includes("terminal failure (✗)"),
    "failed with no status/detail still explained");
});

test("room header overlap + stale timeline + Stop All idle", () => {
  const room = read("src/pages/chat/room/RoomWorkspace.tsx");
  assert.ok(room.includes("stale · {stateWords(task.state)}"),
    "delegation pill says stale, not Working");
  assert.ok(room.includes("board says"), "member contradiction named");
  assert.ok(room.includes("room-archive-label"), "archive labelled");
  assert.ok(room.includes("anyActive"), "Stop All muted when idle");
  const css = read("src/styles/room.css");
  assert.ok(css.includes("grid-template-columns: minmax(0, 1fr) auto"),
    "header grid cannot overlap");
  assert.ok(css.includes(".room-stop-all.idle"));
});

test("Defa truncation + 16px effort + Switch clipping + chrome merge", () => {
  const css = read("src/styles/chat-responsive.css");
  assert.ok(css.includes(".effort-wrap select {\n  font-size: 16px; min-width: 104px"),
    "effort 16px and wide enough for Default");
  assert.ok(!css.includes("max-width: 56px"), "56px Defa cap gone");
  assert.ok(css.includes(".chat-chrome-row"), "chrome merged one row");
  assert.ok(css.includes("display: contents"), "title/chips/actions share row");
  const conv = read("src/pages/chat/Conversation.tsx");
  assert.ok(conv.includes("<span>Switch to {a.display}</span>"), "Switch label names target agent");
  assert.ok(!conv.includes("Switch agent · {session.display"),
    "long clipped label gone");
});
