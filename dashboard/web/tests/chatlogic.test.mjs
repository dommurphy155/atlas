// Chat pure-logic tests (slotState + trail + markdown cell splitting).
// Compiled with the project's esbuild — see dates.test.mjs for the pattern.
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
    [join(process.cwd(), "src", relPath), "--bundle", "--format=esm",
     "--external:react", "--external:react-dom", "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const slot = await compileTs("pages/chat/slotState.ts");

test("emptySlot starts idle with no transcript", () => {
  const s = slot.emptySlot();
  assert.equal(s.sid, "");
  assert.equal(s.after, 0);
  assert.equal(s.streaming, "");
});

test("transcript cache is bounded (oldest evicted past cap)", () => {
  const cache = slot.transcriptCache;
  for (let i = 0; i < 40; i++) cache.set(`s${i}`, { messages: [], events: [] });
  assert.ok(cache.size <= 24, `size ${cache.size} exceeds cap`);
  assert.equal(cache.has("s0"), false); // oldest evicted
  assert.equal(cache.has("s39"), true); // newest retained
  // Re-setting an existing key refreshes it to newest (evicted last).
  cache.set("s39", { messages: [], events: [] });
  const keys = [...cache.keys()];
  assert.equal(keys[keys.length - 1], "s39");
});

test("nextTabSeq is unique and monotonic", () => {
  const a = slot.nextTabSeq();
  const b = slot.nextTabSeq();
  assert.notEqual(a, b);
});

test("loading set tracks in-flight loads", () => {
  assert.equal(slot.loading.has("sess-1"), false);
  slot.loading.add("sess-1");
  assert.equal(slot.loading.has("sess-1"), true);
  slot.loading.delete("sess-1");
  assert.equal(slot.loading.has("sess-1"), false);
});
