// Frontend unit tests with Node's built-in runner (no new deps available).
// Covers the pure logic that caused user-visible bugs: date coercion dialects.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// dates.ts is TS; strip types crudely for direct evaluation in Node.
let src = readFileSync(new URL("../src/lib/dates.ts", import.meta.url), "utf8");
src = src
  .replace(/export function toEpochSeconds\(v: [^)]+\): number/, "export function toEpochSeconds(v)")
  .replace(/export function relTime\(tsIn: [^)]+\): string/, "export function relTime(tsIn)")
  .replace(/export function absTime\(tsIn: [^)]+\): string/, "export function absTime(tsIn)")
  .replace(/export function absTimeSec\(tsIn: [^)]+\): string/, "export function absTimeSec(tsIn)")
  .replace(/export function isoTime\(tsIn: [^)]+\): string/, "export function isoTime(tsIn)")
  .replace(/export function clockTime\(tsIn: [^)]+\): string/, "export function clockTime(tsIn)")
  .replace(/export function shortDate\(tsIn: [^)]+\): string/, "export function shortDate(tsIn)")
  .replace(/function toDate\(v: [^)]+\): Date \| null/, "function toDate(v)");
const mod = await import("data:text/javascript," + encodeURIComponent(src));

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
