// Atlas Operator pure-logic tests (brain pill, PTT mime/sentence
// chunking, status cards, board columns, caps, wake phrase).
// Compiled with the project's esbuild — see dates.test.mjs pattern.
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
     "--loader:.png=dataurl", "--loader:.jpg=dataurl",
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const op = await compileTs("pages/chat/atlas/operator.ts");
const types = await compileTs("pages/chat/types.ts");

test("Atlas is first in agent order", () => {
  assert.equal(types.AGENT_ORDER[0], "atlas");
  assert.deepEqual(types.AGENT_ORDER,
    ["atlas", "claude", "codex", "hermes", "opencode", "pi"]);
  assert.equal(types.isAtlasAgent("Atlas"), true);
  assert.equal(types.isAtlasAgent("claude"), false);
});

test("brain parse + label: free lane, paid, unavailable, garbage", () => {
  const free = op.parseBrain({
    provider: "kilo", model: "kilo-auto/free", tier: "keyless",
    cost_label: "free", reason: "fastest free lane", available: true,
  });
  assert.equal(op.brainLabel(free), "Brain · kilo · kilo-auto/free · free");
  assert.match(op.brainTitle(free), /fastest free lane/);
  const nested = op.parseBrain({ brain: { provider: "openai", model: "gpt-x", tier: "paid", available: true } });
  assert.equal(nested.tier, "paid");
  assert.equal(op.brainLabel({ ...nested, available: false }),
    "Brain · none available");
  assert.equal(op.parseBrain(null), null);
  assert.equal(op.parseBrain({}), null);
  assert.equal(op.brainLabel(null), "Brain · checking…");
});

test("mime pick: Chrome webm/opus, Safari mp4, none", () => {
  assert.equal(op.pickMimeType(() => true), "audio/webm;codecs=opus");
  assert.equal(
    op.pickMimeType((m) => m === "audio/mp4"), "audio/mp4");
  assert.equal(op.pickMimeType(() => false), "");
  assert.equal(op.pickMimeType(() => { throw new Error("x"); }), "");
  assert.equal(op.extensionForMime("audio/mp4"), "m4a");
  assert.equal(op.extensionForMime("audio/webm;codecs=opus"), "webm");
});

test("transcript shapes", () => {
  assert.equal(op.transcriptOf({ text: " hi " }), "hi");
  assert.equal(op.transcriptOf({ transcript: "yo" }), "yo");
  assert.equal(op.transcriptOf({ data: { text: "deep" } }), "deep");
  assert.equal(op.transcriptOf("raw"), "raw");
  assert.equal(op.transcriptOf({}), "");
});

test("sentence chunks flatten markdown and bound length", () => {
  const chunks = op.sentenceChunks(
    "# Done\n\nClaude **finished** the fix. See `trail.ts` for details! " +
    "```\ncode here\n``` Anything else?");
  assert.ok(chunks.length >= 2);
  assert.ok(!chunks.join(" ").includes("**"));
  assert.ok(chunks.join(" ").includes("code block omitted"));
  const long = op.sentenceChunks("word ".repeat(120).trim() + ".");
  assert.ok(long.every((c) => c.length <= 230));
  assert.deepEqual(op.sentenceChunks("   "), []);
});

test("status card parse: pairs, objects, map, non-cards", () => {
  const card = op.parseStatusCard(JSON.stringify({
    card: {
      title: "Agents",
      rows: [
        ["Claude Code", "Verifying folder swap", "Working"],
        { label: "Hermes", value: "Restart dashboard", status: "Needs you" },
      ],
    },
  }));
  assert.equal(card.title, "Agents");
  assert.equal(card.rows.length, 2);
  assert.equal(card.rows[0].status, "Working");
  assert.equal(card.rows[1].label, "Hermes");
  const map = op.parseStatusCard(JSON.stringify({
    card: { title: "Health", rows: { Proxy: "up", Dashboard: "up" } },
  }));
  assert.equal(map.rows[0].label, "Proxy");
  assert.equal(op.parseStatusCard("not json"), null);
  assert.equal(op.parseStatusCard(JSON.stringify({ ok: true })), null);
  assert.equal(op.parseStatusCard(undefined), null);
  assert.equal(op.parseStatusCard(JSON.stringify({ card: { title: "x", rows: [] } })), null);
});

test("brain switch notice", () => {
  assert.equal(
    op.brainSwitchNotice(JSON.stringify(
      { provider: "nvidia", model: "nemotron", reason: "429 on kilo" })),
    "Brain switched to nvidia / nemotron — 429 on kilo");
  assert.equal(op.brainSwitchNotice(JSON.stringify({ ok: true })), "");
  assert.equal(op.brainSwitchNotice("nope"), "");
});

test("board columns", () => {
  assert.equal(op.boardColumn("queued"), "queued");
  assert.equal(op.boardColumn("idle"), "queued");
  assert.equal(op.boardColumn("active"), "working");
  assert.equal(op.boardColumn("in_progress"), "working");
  assert.equal(op.boardColumn("awaiting_input"), "needs_you");
  assert.equal(op.boardColumn("failed"), "needs_you");
  assert.equal(op.boardColumn("done"), "done");
  assert.equal(op.boardColumn(""), "working");
});

test("task + memory parse tolerate backend shape drift", () => {
  const t = op.parseTask({ id: "1", title: "Fix", to_agent: "claude",
    state: "working", progress: 0.5, cwd: "/root/atlas" });
  assert.equal(t.agent, "claude");
  assert.equal(t.progress, 50);
  assert.equal(op.parseTask({}), null);
  const m = op.parseMemory({ id: "m1", text: "Prefers tea", kind: "preference",
    scope: "global", pinned: true, confidence: 0.9 });
  assert.equal(m.pinned, true);
  assert.equal(op.parseMemory({ text: "no id" }), null);
});

test("settings parse + Auto-Best caps validation", () => {
  const s = op.parseSettings({ settings: {
    policy: "auto_best", per_turn_cap_usd: 0.5, per_day_cap_usd: 5,
    paid_providers: ["openai", ""], wake_foreground: true,
  }});
  assert.equal(s.policy, "auto_best");
  assert.deepEqual(s.paid_providers, ["openai"]);
  assert.equal(op.capsError(s), null);
  assert.match(op.capsError({ ...s, per_turn_cap_usd: null, per_day_cap_usd: null }),
    /at least one cap/);
  assert.match(op.capsError({ ...s, per_turn_cap_usd: 9, per_day_cap_usd: 5 }),
    /cannot be higher/);
  assert.equal(op.capsError(op.DEFAULT_SETTINGS), null);
  assert.equal(op.parseSettings(null).policy, "auto_free");
});

test("wake phrase + iOS detection", () => {
  assert.equal(op.wakePhraseHeard("Atlas, what's blocked?"), true);
  assert.equal(op.wakePhraseHeard("hey atlas"), true);
  assert.equal(op.wakePhraseHeard("atlasstack is great"), false);
  assert.equal(op.wakePhraseHeard(""), false);
  assert.equal(op.isIOSLike("Mozilla/5.0 (iPad; CPU OS 17_0)"), true);
  assert.equal(op.isIOSLike("Mozilla/5.0 (Macintosh; Intel Mac OS X)", 5), true);
  assert.equal(op.isIOSLike("Mozilla/5.0 (Macintosh; Intel Mac OS X)", 0), false);
  assert.equal(op.isIOSLike("Mozilla/5.0 (X11; Linux x86_64)"), false);
});
