// Composer attachment/voice pure-logic tests.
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
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const att = await compileTs("pages/chat/attachments.ts");

test("validateFile accepts image/video within caps", () => {
  assert.equal(att.validateFile("a.png", "image/png", 1000, 0), null);
  assert.equal(att.validateFile("a.mp4", "video/mp4", 1000, 3), null);
});

test("validateFile rejects type, size, count, empty", () => {
  assert.match(att.validateFile("a.svg", "image/svg+xml", 10, 0), /only PNG/);
  assert.match(
    att.validateFile("a.png", "image/png", 9 * 1048576, 0), /max 8MB/);
  assert.match(
    att.validateFile("a.mp4", "video/mp4", 26 * 1048576, 0), /max 25MB/);
  assert.match(att.validateFile("a.png", "image/png", 10, 4), /At most 4/);
  assert.match(att.validateFile("a.png", "image/png", 0, 0), /empty/);
});

test("splitMarkers extracts attachments and cleans text", () => {
  const id = "a".repeat(32);
  const { text, attachments } = att.splitMarkers(
    `what is this?\n\n[[attachment:${id}:image:pic.png]]`);
  assert.equal(text, "what is this?");
  assert.deepEqual(attachments, [{ id, kind: "image", name: "pic.png" }]);
  assert.deepEqual(att.splitMarkers("plain"), { text: "plain", attachments: [] });
});

test("markerFor round-trips through splitMarkers", () => {
  const a = { id: "b".repeat(32), kind: "video", name: "clip.mp4" };
  const { attachments } = att.splitMarkers(att.markerFor(a));
  assert.deepEqual(attachments, [a]);
});

test("capabilityNote names the real transport per harness", () => {
  assert.match(att.capabilityNote("claude"), /native image blocks/);
  assert.match(att.capabilityNote("codex"), /localImage/);
  assert.match(att.capabilityNote("hermes"), /ACP image blocks/);
  assert.match(att.capabilityNote("codex"), /extracted frames/);
});

test("voice detection is honest when unsupported", () => {
  assert.equal(att.speechCtor({}), null);
  assert.match(att.voiceUnavailableReason({}, true), /no Web Speech/);
  assert.match(att.voiceUnavailableReason({}, false), /secure context/);
  class Fake {}
  assert.equal(att.speechCtor({ webkitSpeechRecognition: Fake }), Fake);
  assert.equal(
    att.voiceUnavailableReason({ webkitSpeechRecognition: Fake }, true),
    null);
});
