// PWA static-contract tests: manifest shape, service-worker caching
// rules (above all: /api/ is never cached), and index.html meta.
// These read the source files; serving/MIME is verified against the
// running dashboard separately.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, existsSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => readFileSync(join(web, p), "utf8");

test("manifest: standalone Atlas, matte colours, relative start/scope", () => {
  const m = JSON.parse(read("public/manifest.webmanifest"));
  assert.equal(m.name, "Atlas");
  assert.equal(m.short_name, "Atlas");
  assert.equal(m.display, "standalone");
  assert.equal(m.theme_color, "#04060f");
  assert.equal(m.background_color, "#04060f");
  // Relative so the same build installs from / and from /atlas/.
  assert.equal(m.start_url, ".");
  assert.equal(m.scope, ".");
  // PNG icons (real Atlas mark); src may carry a cache-bust query.
  const purposes = m.icons.map((i) => i.purpose);
  assert.ok(purposes.includes("any"));
  assert.ok(purposes.includes("maskable"));
  for (const icon of m.icons) {
    assert.ok(existsSync(join(web, "public", icon.src.split("?")[0])), icon.src);
    assert.equal(icon.type, "image/png");
  }
});

test("icons are valid PNGs at their declared sizes", () => {
  const dims = { "icons/icon-192.png": 192, "icons/icon-512.png": 512,
    "icons/maskable-512.png": 512, "icons/apple-touch-icon.png": 180 };
  for (const [p, size] of Object.entries(dims)) {
    const buf = readFileSync(join(web, "public", p));
    assert.deepEqual([...buf.subarray(0, 8)],
      [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a], p + " PNG signature");
    assert.equal(buf.readUInt32BE(16), size, p + " width");
    assert.equal(buf.readUInt32BE(20), size, p + " height");
  }
});

test("icon cache-bust ?v= agrees across index, manifest and sw precache", () => {
  // One version everywhere: bumping only some of these is how a new
  // icon ships but iOS/Android keep serving the old cached one. The
  // sw.js precache entries must carry it too — that also changes
  // sw.js bytes, so an icon-only deploy still triggers a worker
  // update even when the bundle-hash build id is unchanged.
  const versions = new Set();
  for (const src of [read("index.html"), read("public/manifest.webmanifest"),
                     read("public/sw.js")])
    for (const m of src.matchAll(/(?:manifest\.webmanifest|favicon\.ico|icons\/[\w-]+\.png)\?v=(\d+)/g))
      versions.add(m[1]);
  assert.equal(versions.size, 1, [...versions].join(","));
});

test("service worker: api network-only, versioned cache, offline fallback", () => {
  const sw = read("public/sw.js");
  assert.match(sw, /isApiPath\(url\.pathname\)\) return;/);
  assert.match(sw, /pathname\.includes\("\/api\/"\)/);
  assert.match(sw, /const VERSION = "atlas-shell-__BUILD_ID__";/);
  assert.match(sw, /skipWaiting\(\)/);
  assert.match(sw, /clients\.claim\(\)/);
  assert.match(sw, /offline\.html/);
  assert.match(sw, /request\.mode === "navigate"/);
  // Non-GET (every mutation, login included) bypasses the worker.
  assert.match(sw, /request\.method !== "GET"/);
  // No precache entry may point at the API.
  assert.doesNotMatch(sw, /PRECACHE = \[[^\]]*api/);
});

test("index.html: manifest, theme, iOS meta, viewport-fit", () => {
  const html = read("index.html");
  assert.match(html, /rel="manifest" href="%BASE_URL%manifest\.webmanifest\?v=\d+"/);
  assert.match(html, /name="theme-color" content="#04060f"/);
  assert.match(html, /name="apple-mobile-web-app-capable" content="yes"/);
  assert.match(html, /apple-mobile-web-app-status-bar-style" content="black-translucent"/);
  assert.match(html, /rel="apple-touch-icon"[^>]*icons\/apple-touch-icon\.png/);
  assert.match(html, /viewport-fit=cover/);
});

test("registration is production-only and scope-relative", () => {
  const reg = read("src/pwa/register.ts");
  assert.match(reg, /import\.meta\.env\.PROD/);
  assert.match(reg, /register\("sw\.js", \{ scope: "\.\/"/);
});

test("install prompt: gated on first chat + auth, dismissal persists, 44px, top", () => {
  const tsx = read("src/pwa/PwaPrompt.tsx");
  const css = read("src/pwa/pwa.css");
  const send = read("src/pages/chat/useSend.ts");
  // No ambush on login/first load: needs first successful chat + session.
  assert.match(tsx, /atlas-first-chat-sent/);
  assert.match(tsx, /installPending && authed/);
  assert.match(send, /atlas-first-chat-sent/);
  // Dismissal persists for the install prompt, not just iOS hint.
  assert.match(tsx, /atlas-install-prompt-dismissed/);
  assert.match(tsx, /localStorage\.setItem\(INSTALL_DISMISSED_KEY/);
  // Never over bottom nav/composer; 44px dismiss + action targets.
  assert.match(css, /top: calc\(var\(--topbar-h/);
  assert.doesNotMatch(css, /\.pwa-prompts \{[^}]*bottom:/);
  assert.match(css, /width: 44px;\s*height: 44px/);
  assert.match(css, /min-height: 44px/);
});

test("composer: 16px input wins specificity, overflow menu + fades exist", () => {
  const css = read("src/styles/chat-responsive.css");
  const conv = read("src/pages/chat/Conversation.tsx");
  const picker = read("src/pages/chat/AgentPicker.tsx");
  assert.match(css, /\.chat-composer textarea\.chat-input[\s\S]*?font-size: 16px/);
  assert.match(css, /\.chat-quick \.chat-quick-secondary \{ display: none; \}/);
  assert.match(css, /scroll-fade-r/);
  assert.match(conv, /chat-overflow-toggle/);
  assert.match(conv, /More composer actions/);
  assert.match(picker, /scrollIntoView/);
});

test("update flow: resident PWA hears about deploys (no stale shell)", () => {
  const reg = read("src/pwa/register.ts");
  const prompt = read("src/pwa/PwaPrompt.tsx");
  const vite = read("vite.config.ts");
  // Every build stamps a new worker version — no manual bump to forget.
  assert.match(vite, /atlas-stamp-sw/);
  assert.match(vite, /__BUILD_ID__/);
  // Resident app checks on foreground + periodically, not just load.
  assert.match(reg, /registration\.update\(\)/);
  assert.match(reg, /visibilitychange/);
  assert.match(reg, /controllerchange/);
  // Update listener registers in standalone too (only install
  // offers are browser-tab-only) — the stale-shell root cause.
  assert.doesNotMatch(prompt, /useEffect\(\(\) => \{\s*if \(isStandalone\(\)\) return;/);
  assert.match(prompt, /window\.addEventListener\(SW_UPDATE_EVENT, onUpdate\);/);
});

test("footer flush + live turn never blanks on refetch", () => {
  const css = read("src/styles/chat-responsive.css");
  const slot = read("src/pages/chat/useSlotOps.ts");
  const pane = read("src/pages/chat/PaneView.tsx");
  // Single safe-area source under the composer.
  assert.match(css, /\.main \.content-chat \{ padding-bottom: 0; \}/);
  assert.match(css, /\.chat-composer \{ padding-bottom: max\(10px, env\(safe-area-inset-bottom/);
  // Tool boxes flush left, full width.
  assert.match(css, /\.chat-stack, \.chat-act \{[^}]*margin-inline: 0;/);
  // Snapshot/resync refetch merges live events, never clears busy.
  assert.match(slot, /mergeEvents/);
  assert.match(slot, /const terminal = atSeq !== undefined;/);
  assert.doesNotMatch(slot, /\["done", "failed", "idle"\]\.includes\(r\.session/);
  // Slot busy wins over a stale done/failed list row.
  assert.match(pane, /status: data\.busy/);
  assert.doesNotMatch(pane, /s\.status !== "done" && s\.status !== "failed"/);
});
