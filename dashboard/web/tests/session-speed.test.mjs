// Lane B session-switch speed (frontend contracts):
//  - per-agent list cache paints instantly on switch-back, fresh page
//    merges behind it; pill hover/focus/touch prefetches one agent
//  - no bulk top-5 transcript prefetch after list load
//  - small first page (15); load-more only on scroll / explicit ask
//  - /chat/agents is SWR-cached client-side
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";

const src = (rel) => readFileSync(join(process.cwd(), "src", rel), "utf8");

test("session list cache paints on switch and prefetches on intent", () => {
  const hook = src("pages/chat/useSessionList.ts");
  assert.match(hook, /listCache = useRef\(new Map/);
  assert.match(hook, /painted = entry/);
  assert.match(hook, /prefetchSessions/);
  assert.match(hook, /dropFromCache/);
  const chat = src("pages/chat/Chat.tsx");
  assert.match(chat, /onPrefetchAgent=\{\(name\) => prefetchSessions\(name, PAGE_SIZE\)\}/);
  assert.match(chat, /onMouseEnter=\{\(\) => onPrefetchAgent\?\.\(a\.name\)\}/);
  assert.match(chat, /onTouchStart=\{\(\) => onPrefetchAgent\?\.\(a\.name\)\}/);
});

test("no bulk transcript prefetch; small first page", () => {
  const chat = src("pages/chat/Chat.tsx");
  assert.doesNotMatch(chat, /sessions\.slice\(0, 5\)\.forEach/);
  assert.match(chat, /const PAGE_SIZE = 15;/);
  // Session fetch starts in parallel with /chat/agents (boot agent),
  // not after it picks one.
  assert.match(chat, /atlas\.chat\.agent/);
  assert.match(chat, /bootTab\?\.agent/);
});

test("load-more is scroll-gated with an explicit button", () => {
  const sidebar = src("pages/chat/SessionSidebar.tsx");
  assert.match(sidebar, /scrolledRef\.current &&/);
  assert.match(sidebar, /Load older sessions/);
  assert.doesNotMatch(sidebar, /rootMargin: "320px"/);
});

test("agents endpoint SWR-cached in the api client", () => {
  const api = src("lib/api.ts");
  assert.match(api, /path === "\/chat\/agents"/);
  assert.match(api, /chatSessions: \(agent = "", limit = 15/);
});

test("first Chat open warms chunk+data immediately, paints SWR", () => {
  const app = src("App.tsx");
  // No 4s idle wait before warming Chat (the 5s tab).
  assert.doesNotMatch(app, /requestIdleCallback\(\(\) => prefetchRoute\("chat"\)/);
  assert.match(app, /setTimeout\(\(\) => prefetchRoute\("chat"\), 0\)/);
  // Data warmed alongside chunk: agents + restored sessions + transcript.
  assert.match(app, /api\.chatAgents\(\)/);
  assert.match(app, /api\.chatSessions\(agent, 15, 0\)/);
  assert.match(app, /api\.chatSession\(sid, agent\)/);
  const api = src("lib/api.ts");
  // List + transcript stale-paint for 60s while revalidating behind.
  assert.ok((api.match(/stale: 60_000/g) || []).length >= 4);
  const chat = src("pages/chat/Chat.tsx");
  // Restore runs parallel with list, not gated on it.
  assert.doesNotMatch(chat, /if \(!sessions\.length && sessionsLoadedFor !== activeAgent\) return;/);
  assert.match(chat, /Synthetic row from the persisted tab/);
});
