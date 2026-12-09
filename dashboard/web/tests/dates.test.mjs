// Frontend unit tests with Node's built-in runner (no new deps).
// Covers the pure logic that caused user-visible bugs: date coercion dialects.
//
// The TS sources are compiled with the project's own esbuild (already a
// vite dependency) into a temp .mjs, then imported — no regex type-stripping.
// Run: npm test   (or: node --test tests/dates.test.mjs)
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

function compileTs(relPath) {
  const out = join(mkdtempSync(join(tmpdir(), "atlas-test-")), "mod.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    [join(process.cwd(), "src", relPath), "--bundle", "--format=esm", "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const mod = await compileTs("lib/dates.ts");

test("epoch seconds pass through", () => {
  assert.equal(mod.toEpochSeconds(1796724965), 1796724965);
  assert.equal(mod.absTime(1796724965).includes("2026"), true);
});

test("ISO strings parse (the Invalid Date regression)", () => {
  assert.equal(mod.toEpochSeconds("2026-12-08T10:15:30.123Z"), 1796724930);
  const s = mod.absTime("2026-12-08T10:15:30.123Z");
  assert.notEqual(s, "Invalid Date");
  assert.equal(s.includes("2026"), true);
  assert.equal(mod.isoTime("2026-12-08T10:15:30.123Z"), "2026-12-08T10:15:30.000Z");
});

test("garbage yields empty, never Invalid Date", () => {
  for (const bad of ["", "not-a-date", NaN, 0, -5, null, undefined]) {
    assert.equal(mod.absTime(bad), "");
    assert.equal(mod.isoTime(bad), "");
    assert.equal(mod.relTime(bad), "");
    assert.equal(mod.shortDate(bad), "");
  }
});

test("relative + short formats", () => {
  const now = Math.floor(Date.now() / 1000);
  assert.equal(mod.relTime(now - 30), "just now");
  assert.equal(mod.relTime(now - 3600), "1h ago");
  assert.match(mod.shortDate(now), /^Today /);
});
