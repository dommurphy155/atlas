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
const { ambientLines, meaningfulAmbientLines, AMBIENT_HOLD_MS, AMBIENT_COLLAPSE_MS } = await import(pathToFileURL(out).href);
const busyOut = join(mkdtempSync(join(tmpdir(), "atlas-busy-")), "mod.mjs");
execFileSync(join(process.cwd(), "node_modules", ".bin", "esbuild"), [
  join(process.cwd(), "src/pages/chat/busyStatus.ts"),
  "--bundle", "--format=esm", "--outfile=" + busyOut,
], { stdio: "pipe" });
const { busyStatusText, meaningfulThinking } = await import(pathToFileURL(busyOut).href);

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

test("solo chat busy block: ambient real thinking + unconditional spinner", () => {
  const src = readFileSync(
    join(process.cwd(), "src/pages/chat/Conversation.tsx"), "utf8");
  assert.match(src, /className="chat-busy"/);
  assert.match(src, /<AmbientThinking text=\{ambientText\} open=\{thinkingOpen\} \/>/);
  assert.match(src, /className="chat-spin"/);
  assert.match(src, /chat-thinking-label">\{statusText\}/);
  assert.doesNotMatch(src, /busy && !thinkingOpen/);
  assert.match(src, /const ambientText = thinking;/);
});

test("ambient collapses completely after thinking stops", () => {
  const css = readFileSync(
    join(process.cwd(), "src/styles/chat.css"), "utf8");
  assert.match(css, /\.ambient-thinking\.is-closed \{\s*height: 0;/);
  assert.match(css, /transition:\s*height 0\.65s/);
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

test("busy label from live tool state, incl. reloaded events", () => {
  const ev = (kind, name, text, ts=100) => ({kind, name, text, ts});
  assert.equal(busyStatusText({events:[ev("tool_use","Read","1")], sinceTs:90}), "Reading file…");
  assert.equal(busyStatusText({events:[ev("tool_use","Edit","1")], sinceTs:90}), "Editing file…");
  assert.equal(busyStatusText({events:[ev("tool_use","Bash","1")], sinceTs:90}), "Running command…");
  assert.equal(busyStatusText({events:[ev("tool_use","atlas.agents.delegate","1")], sinceTs:90}), "Delegating…");
  assert.equal(busyStatusText({events:[ev("tool_use","Read","1"), ev("tool_result","","1")], sinceTs:90, streaming:"hi"}), "Replying…");
  assert.equal(busyStatusText({events:[], thinking:"Checking the folder carefully"}), "Thinking…");
  assert.equal(busyStatusText({events:[]}), "Working…");
  assert.equal(busyStatusText({events:[ev("tool_use","Read","old",10)], sinceTs:90}), "Working…");
  assert.equal(meaningfulThinking("Working…"), false);
  assert.equal(meaningfulThinking("Checking the Atlas folder now"), true);
});

test("room reads live thinking/tool fields", () => {
  const src = readFileSync(
    join(process.cwd(), "src/pages/chat/room/RoomWorkspace.tsx"), "utf8");
  assert.match(src, /member\.tool/);
  assert.match(src, /member\.thinking/);
  assert.match(src, /className="chat-spin"/);
});

test("busy block is inline, no sticky black box", () => {
  const css = readFileSync(join(process.cwd(), "src/styles/chat.css"), "utf8");
  const block = css.match(/\.chat-busy \{[^}]+\}/)[0];
  assert.doesNotMatch(block, /position:\s*sticky/);
  assert.doesNotMatch(block, /linear-gradient/);
  assert.match(block, /background:\s*transparent/);
});

test("terminal status always clears busy; queued frame tracked", () => {
  const src = readFileSync(join(process.cwd(), "src/pages/chat/useFrameApply.ts"), "utf8");
  assert.match(src, /terminal status frame ALWAYS applies/);
  assert.match(src, /case "queued":/);
  assert.match(src, /next\.busy = cur\.queued > 0/);
});

test("send while busy: send + stop both present, Enter not gated by busy", () => {
  const conv = readFileSync(join(process.cwd(), "src/pages/chat/Conversation.tsx"), "utf8");
  assert.match(conv, /busy=\{readOnly\}/);
  assert.match(conv, /Queue message — sends when current turn finishes/);
  assert.match(conv, /chat-queued-chip/);
  const send = readFileSync(join(process.cwd(), "src/pages/chat/useSend.ts"), "utf8");
  assert.match(send, /queued: prev\.busy \? prev\.queued \+ 1/);
});

test("display pacing: minimum hold + collapse delay, no strobe", () => {
  assert.ok(AMBIENT_HOLD_MS >= 900, "line hold too short: " + AMBIENT_HOLD_MS);
  assert.ok(AMBIENT_COLLAPSE_MS >= 1200, "collapse delay too short");
  const src = readFileSync(
    join(process.cwd(), "src/pages/chat/AmbientThinking.tsx"), "utf8");
  // pending snapshot replaced, advance timer single-flight: fast
  // streams skip intermediates instead of flashing each phrase
  assert.match(src, /pendingRef\.current = candidate/);
  assert.match(src, /if \(advanceTimer\.current\) return;/);
  assert.match(src, /lastAdvanceRef\.current \+ AMBIENT_HOLD_MS/);
  assert.match(src, /AMBIENT_COLLAPSE_MS\);/);
  // spinner/activity untouched by pacing
  const conv = readFileSync(
    join(process.cwd(), "src/pages/chat/Conversation.tsx"), "utf8");
  assert.match(conv, /className="chat-spin"/);
  assert.match(conv, /chat-thinking-label">\{statusText\}/);
});

test("meaningful phrases only: stubs and generic words filtered", () => {
  assert.deepEqual(meaningfulAmbientLines("Working…"), []);
  assert.deepEqual(meaningfulAmbientLines("Done."), []);
  assert.deepEqual(
    meaningfulAmbientLines("Checking files. Reading the Atlas folder carefully now")
      .map((l) => l.text),
    ["Reading the Atlas folder carefully now"]);
  assert.deepEqual(
    meaningfulAmbientLines("Reviewing the established facts about the folder.")
      .map((l) => l.text),
    ["Reviewing the established facts about the folder."]);
});
