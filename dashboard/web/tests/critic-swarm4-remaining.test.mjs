// Swarm4 remaining top findings (post-6273d44) regression pins.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";
const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const root = join(web, "..", "..");
const read = (p) => readFileSync(join(web, p), "utf8");
const readRoot = (p) => readFileSync(join(root, p), "utf8");

test("chat landing never dead-ends: restored agent + dead-tab fallback", () => {
  const chat = read("src/pages/chat/Chat.tsx");
  assert.ok(chat.includes("bootTab?.agent"), "lands on restored tab's agent");
  assert.ok(chat.includes("never land on the no-composer dead end"));
  assert.ok(chat.includes("sessionCache"), "cross-agent pane stays open");
  assert.ok(read("src/pages/chat/useSessionList.ts").includes("sessionsLoadedFor"));
});

test("room header title yields last; chips fit at tablet", () => {
  const room = read("src/styles/room.css");
  assert.ok(room.includes(".room-shell.with-inspector .room-budget { display: none; }"));
  assert.ok(room.includes(".room-title-input { min-width: 140px"));
  const css = read("src/styles/chat-responsive.css");
  assert.ok(css.includes(".chat-chrome-row .chat-h1 { display: none; }"));
});

test("trust pages: security/harness/config/services truth", () => {
  const sec = read("src/pages/Security.tsx");
  assert.ok(sec.includes("!chainOk && !chainUnconfigured"), "no false tamper alarm");
  const har = read("src/pages/Harnesses.tsx");
  assert.ok(har.includes("setTested"), "per-harness test result");
  assert.ok(!har.includes("await load(true);\n    } catch"), "single Test does not deep-verify all");
  assert.ok(read("src/pages/Config.tsx").includes("will use when it starts"));
  assert.ok(read("src/pages/Config.tsx").includes("exposes the proxy"));
  assert.ok(readRoot("dashboard/api/services/system_service.py")
    .includes("unknown — proxy down, not zero"));
});

test("bell attention section, sanitise, global bell", () => {
  const bell = read("src/pages/chat/NotificationCentre.tsx");
  assert.ok(bell.includes("Needs attention"));
  assert.ok(bell.includes("sanitiseNotifBody"));
  assert.ok(read("src/lib/humanise.ts").includes("binary error detail omitted"));
  assert.ok(read("src/components/TopBar.tsx").includes("topbar-bell"));
});

test("models all-catalogue cache, phone meta, score explainer", () => {
  const models = readRoot("atlas/bin/models.py");
  assert.ok(models.includes("require_full=not free_only"));
  assert.ok(models.includes("Cache the FULL relevant list"));
  const page = read("src/pages/Models.tsx");
  assert.ok(page.includes("model-meta-sm"));
  assert.ok(page.indexOf("Score:") < page.indexOf("<table"), "explainer above table");
});

test("live dead columns, stale age, grouped errors", () => {
  const live = read("src/pages/Live.tsx");
  assert.ok(live.includes("showProvider"));
  assert.ok(live.includes("history from the log, not live traffic"));
  assert.ok(live.includes("attempt=N"), "errors grouped across attempts");
});

test("palette forced-colors + target floor", () => {
  const css = read("src/styles/chat-responsive.css");
  assert.ok(css.includes("@media (forced-colors: active)"));
  assert.ok(css.includes("background: Highlight"));
  assert.ok(css.includes(".row-link, .card-link { min-height: 32px; min-width: 36px"));
});

test("login lockout survives reload, accurate retry, failures only", () => {
  assert.ok(read("src/pages/Login.tsx").includes("login_retry_after"));
  const auth = readRoot("dashboard/api/routers/auth.py");
  assert.ok(auth.includes('"login_retry_after": retry'));
  assert.ok(auth.includes("count only FAILURES"));
  assert.ok(readRoot("dashboard/api/security.py").includes("def rate_limit_peek"));
});
