import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const out = join(mkdtempSync(join(tmpdir(), "atlas-ambient-")), "mod.mjs");
execFileSync(join(process.cwd(), "node_modules", ".bin", "esbuild"), [
  join(process.cwd(), "src/pages/chat/AmbientThinking.tsx"),
  "--bundle", "--format=esm", "--outfile=" + out,
], { stdio: "pipe" });
const { ambientLines } = await import(pathToFileURL(out).href);

test("keeps only last lines for the two-line window", () => {
  const lines = ambientLines("First thought here. Second thought here. Third thought here. Fourth thought here. Fifth thought streaming");
  assert.deepEqual(lines.map((l) => l.text), ["Third thought here.", "Fourth thought here.", "Fifth thought streaming"]);
});

test("stable keys grow with the stream, never shrink", () => {
  const a = ambientLines("Checking the folder. Reading files");
  const b = ambientLines("Checking the folder. Reading files now. Done soon");
  assert.equal(a[0].key, b[0].key);
  assert.ok(b[b.length - 1].key >= a[a.length - 1].key);
});

test("empty and whitespace give no lines", () => {
  assert.deepEqual(ambientLines(""), []);
  assert.deepEqual(ambientLines("  \n "), []);
});

test("long unbroken thought is chunked", () => {
  const lines = ambientLines("word ".repeat(80));
  assert.ok(lines.length >= 2 && lines.length <= 3);
});

test("solo chat shows ambient while busy even when reply streams", () => {
  const src = readFileSync(
    join(process.cwd(), "src/pages/chat/Conversation.tsx"), "utf8");
  assert.match(src, /\{busy && \(\s*<AmbientThinking/);
  assert.match(src, /text=\{ambientText\}/);
  assert.match(src, /open=\{thinkingOpen\}/);
  assert.doesNotMatch(src, /busy && !streaming && <AmbientThinking/);
});

test("ambient collapses completely after thinking stops", () => {
  const css = readFileSync(
    join(process.cwd(), "src/styles/chat.css"), "utf8");
  assert.match(css, /\.ambient-thinking\.is-closed \{\s*height: 0;/);
  assert.match(css, /transition:\s*height 0\.45s/);
});

test("lone partial token tail is buffered, not shown as just \"The\"", () => {
  const lines = ambientLines(
    "Currently reviewing these established facts. The");
  assert.deepEqual(lines.map((l) => l.text),
    ["Currently reviewing these established facts."]);
  const grown = ambientLines(
    "Currently reviewing these established facts. The folder contains");
  assert.equal(grown[grown.length - 1].text, "The folder contains");
});

test("single busy indicator: status row only when ambient collapsed", () => {
  const src = readFileSync(
    join(process.cwd(), "src/pages/chat/Conversation.tsx"), "utf8");
  assert.match(src, /\{busy && !thinkingOpen && \(/);
  assert.doesNotMatch(src, /chat-spin[^}]*Thinking/);
});
