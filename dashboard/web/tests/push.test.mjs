// Web Push static contract: service-worker push/click handlers,
// subscription sync rules, and the notify toggle wiring. Behaviour
// against a real push service is verified live; this pins the shape
// so a refactor cannot silently drop closed-app notifications.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(join(web, p), "utf8");

test("service worker: push shows a notification, click focuses/opens chat", () => {
  const sw = read("public/sw.js");
  assert.match(sw, /addEventListener\("push"/);
  assert.match(sw, /showNotification\(title/);
  assert.match(sw, /addEventListener\("notificationclick"/);
  assert.match(sw, /openWindow\(target\)/);
  // Click target resolves inside the worker scope (root or /atlas/).
  assert.match(sw, /self\.registration\.scope/);
});

test("push sync: granted-only, pref-gated, stale-key re-subscribes", () => {
  const push = read("src/pwa/push.ts");
  assert.match(push, /permission !== "granted"/);
  assert.match(push, /atlas\.chat\.notify\.v1/);
  assert.match(push, /userVisibleOnly: true/);
  assert.match(push, /applicationServerKey/);
  assert.match(push, /chatPushSubscribe/);
  assert.match(push, /chatPushUnsubscribe/);
  // Never prompts from the sync path.
  assert.doesNotMatch(push, /requestPermission/);
});

test("notify toggle: on subscribes, off unsubscribes, SW shows first", () => {
  const notify = read("src/pages/chat/notify.ts");
  assert.match(notify, /ensurePushSubscription/);
  assert.match(notify, /disablePushSubscription/);
  assert.match(notify, /registration\.showNotification/);
});

test("registration syncs an existing grant without prompting", () => {
  const reg = read("src/pwa/register.ts");
  assert.match(reg, /ensurePushSubscription\(\)/);
});
