// Pasted-text attachments: large pastes become chips, small pastes stay
// inline, send payload preserves full text, long user messages collapse.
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

const pt = await compileTs("pages/chat/pastedText.ts");
const lines = (n) => Array.from({ length: n }, (_, i) => `line ${i + 1}`).join("\n");

test("threshold: >=8 lines or >=800 chars is a chip, smaller stays inline", () => {
  assert.equal(pt.isLargePaste(lines(7)), false);
  assert.equal(pt.isLargePaste(lines(8)), true);
  assert.equal(pt.isLargePaste("x".repeat(799)), false);
  assert.equal(pt.isLargePaste("x".repeat(800)), true);
  assert.equal(pt.isLargePaste("hello"), false);
  assert.equal(pt.lineCount("a\nb\n"), 2);
  assert.equal(pt.lineCount("a\r\nb\r\nc"), 3);
});

test("send payload: typed instruction plus full pasted text, verbatim", () => {
  const pasted = lines(86) + "\n\ntrailing  spaces  \n\ttab";
  const out = pt.composeWithPasted("  Review this  ", [
    { id: "1", text: pasted },
  ]);
  assert.ok(out.startsWith("Review this\n\n--- Pasted text (89 lines) ---\n"));
  assert.ok(out.includes(pasted));
  assert.ok(out.endsWith("\n--- End pasted text ---"));
});

test("multiple pasted blocks are numbered and all preserved", () => {
  const out = pt.composeWithPasted("", [
    { id: "1", text: lines(10) },
    { id: "2", text: "second block\n".repeat(9) },
  ]);
  assert.ok(out.includes("Pasted text 1 of 2 (10 lines)"));
  assert.ok(out.includes("Pasted text 2 of 2"));
  assert.ok(out.includes("line 10"));
});

test("pasted-only send works with no typed text", () => {
  const out = pt.composeWithPasted("   ", [{ id: "1", text: lines(9) }]);
  assert.ok(out.startsWith("--- Pasted text (9 lines) ---"));
});

test("long user messages collapse; short ones do not", () => {
  assert.equal(pt.isLongMessage(lines(12)), false);
  assert.equal(pt.isLongMessage(lines(13)), true);
  assert.equal(pt.isLongMessage("x".repeat(1501)), true);
  const preview = pt.collapsedPreview(lines(86));
  assert.equal(preview.split("\n").length, 10);
  assert.ok(preview.includes("line 10"));
  assert.ok(!preview.includes("line 11"));
});

test("collapsed preview closes an unclosed code fence", () => {
  const text = "```\n" + lines(30);
  const preview = pt.collapsedPreview(text);
  const fences = preview.split("\n").filter((l) => l.startsWith("```")).length;
  assert.equal(fences % 2, 0);
});

test("persisted blocks parse defensively", () => {
  assert.deepEqual(pt.parsePastedBlocks(null), []);
  assert.deepEqual(pt.parsePastedBlocks("{nope"), []);
  assert.deepEqual(pt.parsePastedBlocks('{"x":1}'), []);
  const good = [{ id: "a", text: lines(9) }];
  assert.deepEqual(pt.parsePastedBlocks(JSON.stringify(good)), good);
  assert.deepEqual(
    pt.parsePastedBlocks(JSON.stringify([{ id: 1, text: "x" }, null, ...good])),
    good,
  );
});

test("both composers intercept large paste and keep typing free", () => {
  const composer = readFileSync("src/pages/chat/Composer.tsx", "utf8");
  assert.match(composer, /isLargePaste\(text\)/);
  assert.match(composer, /PastedTextChips/);
  // File paste behaviour is preserved and checked first.
  assert.ok(composer.indexOf("onPasteFiles(files)") <
            composer.indexOf("isLargePaste(text)"));
  const room = readFileSync("src/pages/chat/room/RoomWorkspace.tsx", "utf8");
  assert.match(room, /isLargePaste\(text\)/);
  assert.match(room, /composeWithPasted\(composer, pastedBlocks\)/);
  assert.match(room, /LongUserMessage/);
  const conv = readFileSync("src/pages/chat/Conversation.tsx", "utf8");
  assert.match(conv, /composeWithPasted\(draft, pastedBlocks\)/);
  assert.match(conv, /isUser \? <LongUserMessage/);
});
