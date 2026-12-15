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
  assert.equal(m.theme_color, "#050303");
  assert.equal(m.background_color, "#050303");
  // Relative so the same build installs from / and from /atlas/.
  assert.equal(m.start_url, ".");
  assert.equal(m.scope, ".");
  // SVG icons: the repo stays text-only (snapshot pushes are UTF-8 only).
  const purposes = m.icons.map((i) => i.purpose);
  assert.ok(purposes.includes("any"));
  assert.ok(purposes.includes("maskable"));
  for (const icon of m.icons) {
    assert.ok(existsSync(join(web, "public", icon.src)), icon.src);
    assert.equal(icon.type, "image/svg+xml");
  }
});

test("icons are valid SVG with the matte Atlas mark", () => {
  for (const p of ["icons/icon.svg", "icons/maskable.svg"]) {
    const svg = read(join("public", p));
    assert.match(svg, /<svg[^>]*viewBox="0 0 512 512"/);
    assert.match(svg, /#050303/);
    assert.match(svg, /#c9712e/);
  }
});

test("service worker: api network-only, versioned cache, offline fallback", () => {
  const sw = read("public/sw.js");
  assert.match(sw, /isApiPath\(url\.pathname\)\) return;/);
  assert.match(sw, /pathname\.includes\("\/api\/"\)/);
  assert.match(sw, /const VERSION = "atlas-shell-v\d+";/);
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
  assert.match(html, /rel="manifest" href="%BASE_URL%manifest\.webmanifest"/);
  assert.match(html, /name="theme-color" content="#050303"/);
  assert.match(html, /name="apple-mobile-web-app-capable" content="yes"/);
  assert.match(html, /apple-mobile-web-app-status-bar-style" content="black-translucent"/);
  assert.match(html, /rel="apple-touch-icon"[^>]*icons\/icon\.svg/);
  assert.match(html, /viewport-fit=cover/);
});

test("registration is production-only and scope-relative", () => {
  const reg = read("src/pwa/register.ts");
  assert.match(reg, /import\.meta\.env\.PROD/);
  assert.match(reg, /register\("sw\.js", \{ scope: "\.\/"/);
});
