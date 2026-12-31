// Stale-chunk recovery regression tests.
//
// 2026-12-30: Dominic's resident PWA ran the previous shell after the
// Operator deploy, lazy-loaded Chat-<oldhash>.js, got a 404, and Vite's
// preload helper swallowed it (our handler preventDefault()ed), so the
// import resolved `undefined` and React.lazy crashed reading
// `_result.default`. The crash card's reload button only reset the
// boundary, re-crashing instantly. These tests pin every defence.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync } from "node:fs";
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

const chunk = await compileTs("lib/chunkReload.ts");
const read = (p) => readFileSync(join(process.cwd(), p), "utf8");

test("classifies every stale-chunk error shape, incl. _result.default", () => {
  for (const msg of [
    "Importing a module script failed.",
    "Failed to fetch dynamically imported module",
    "ChunkLoadError: Loading chunk chat failed",
    // Safari, exactly as Dominic's iPad reported it:
    "undefined is not an object (evaluating 'e._result.default')",
    // Chrome's wording of the same crash:
    "Cannot read properties of undefined (reading 'default')",
  ]) {
    assert.equal(chunk.isChunkLoadError(new Error(msg)), true, msg);
  }
  assert.equal(chunk.isChunkLoadError(new Error("boom")), false);
  assert.equal(chunk.isChunkLoadError(null), false);
});

test("safeLazy converts an undefined module into a chunk error", async () => {
  // Vite preload swallow: import resolves undefined instead of rejecting.
  const Lazy = chunk.safeLazy(async () => undefined);
  await assert.rejects(
    () => Lazy._payload._result(),
    (err) => chunk.isChunkLoadError(err),
  );
});

test("safeLazy converts a default-less module into a chunk error", async () => {
  const Lazy = chunk.safeLazy(async () => ({}));
  await assert.rejects(
    () => Lazy._payload._result(),
    (err) => chunk.isChunkLoadError(err),
  );
});

test("safeLazy passes a real module through untouched", async () => {
  const Comp = () => null;
  const Lazy = chunk.safeLazy(async () => ({ default: Comp }));
  assert.deepEqual(await Lazy._payload._result(), { default: Comp });
});

test("every lazy page goes through safeLazy, never raw React.lazy", () => {
  for (const f of ["src/App.tsx", "src/pages/chat/Chat.tsx",
                   "src/pages/chat/PaneView.tsx"]) {
    const src = read(f);
    assert.match(src, /safeLazy\(/, f);
    assert.doesNotMatch(src, /(?<!safe)\blazy\(/, f);
  }
});

test("preload handler only swallows when a reload is triggered", () => {
  const src = read("src/lib/chunkReload.ts");
  assert.match(src, /if \(reloadOnceForStaleChunk\(\)\) event\.preventDefault\(\);/);
});

test("crash-card reload is a real reload for chunk errors", () => {
  const src = read("src/components/PaneBoundary.tsx");
  assert.match(src, /isChunkLoadError\(err\)[\s\S]*?window\.location\.reload\(\)/);
});

test("service worker precaches every hashed chunk of the build", () => {
  const sw = read("public/sw.js");
  const vite = read("vite.config.ts");
  assert.match(sw, /\.\.\.__PRECACHE_ASSETS__/);
  assert.match(vite, /__PRECACHE_ASSETS__/);
  assert.ok(vite.includes("(?:js|css)"), "precache filter covers js+css");
});
