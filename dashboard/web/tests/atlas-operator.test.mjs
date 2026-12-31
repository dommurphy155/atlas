// Atlas Operator pure-logic tests (brain pill, PTT mime/sentence
// chunking, status cards, board columns, caps, wake phrase).
// Compiled with the project's esbuild — see dates.test.mjs pattern.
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
  assert.ok(chunks.length >= 1);
  assert.ok(!chunks.join(" ").includes("**"));
  assert.ok(chunks.join(" ").includes("code block omitted"));
  const long = op.sentenceChunks("word ".repeat(120).trim() + ".");
  assert.ok(long.every((c) => c.length <= 230));
  assert.deepEqual(op.sentenceChunks("   "), []);
  assert.deepEqual(op.sentenceChunks("Done. It is ready. You can play it now."), ["It's ready. You can play it now."]);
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
  // Health/brain card data (no delegation fields) still renders rows.
  const health = op.parseStatusCard(JSON.stringify({
    card: { kind: "health", title: "Health", data: {
      proxy: { reachable: true, proxy: { status: "ok" } },
      provider: "openrouter", default_model: "nemotron:free",
      busy_sessions: ["abc"], kill_switch: false,
    } },
  }));
  assert.ok(health && health.rows.length >= 3, JSON.stringify(health));
  assert.ok(health.rows.every((r) => r.label && r.value));
  const brain = op.parseStatusCard(JSON.stringify({
    card: { kind: "brain", title: "Brain", data: {
      provider: "kilo", model: "solar-mini:free",
      cost_label: "Free · no key", lane: "planner", available: true,
    } },
  }));
  assert.ok(brain && brain.rows.length >= 3, JSON.stringify(brain));
  assert.ok(brain.rows.every((r) => r.label && r.value));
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

test("Edge voice catalogue: curated GB/US styles, preview + persist", () => {
  assert.equal(op.EDGE_VOICE_OPTIONS.length, 24);
  assert.deepEqual(op.EDGE_VOICES, op.EDGE_VOICE_OPTIONS.map((v) => v.id));
  for (const locale of ["en-GB", "en-US"]) {
    for (const gender of ["Female", "Male"]) {
      assert.ok(op.EDGE_VOICE_OPTIONS.some(
        (v) => v.locale === locale && v.gender === gender && v.style));
    }
  }
  for (const id of [
    "en-GB-HollieNeural", "en-GB-OliverNeural",
    "en-US-AvaMultilingualNeural", "en-US-AndrewMultilingualNeural",
    "en-US-EmmaMultilingualNeural", "en-US-BrianMultilingualNeural",
  ]) assert.ok(op.EDGE_VOICES.includes(id), id);
  assert.equal(
    op.parseSettings({ atlas_edge_voice: "en-GB-HollieNeural" }).edge_voice,
    "en-GB-HollieNeural");
  const panel = readFileSync(
    join(process.cwd(), "src/pages/chat/atlas/OperatorPanel.tsx"), "utf8");
  assert.match(panel, /optgroup label="British English"/);
  assert.match(panel, /optgroup label="American English"/);
  assert.match(panel, /previewVoice\("edge"\)/);
  assert.match(panel, /atlasSaveSettings\(\{ atlas_edge_voice: edge_voice \}\)/);
  assert.match(panel, /saveLocalSettings\(\{ \.\.\.loadLocalSettings\(\), edge_voice \}\)/);
  assert.deepEqual(
    op.EDGE_VOICE_PRESETS.map((p) => [p.id, p.voice_pitch_hz, p.voice_speed]),
    [
      ["ryan-butler", -8, 1],
      ["ryan-brisk", -10, 1.04],
      ["ryan-softer", -6, 0.97],
      ["thomas-butler", -12, 1],
      ["thomas-deeper", -14, 1],
      ["thomas-lighter", -10, 1],
    ]);
  assert.equal(
    op.parseSettings({ atlas_voice_pitch_hz: "-8" }).voice_pitch_hz, -8);
  assert.match(panel, /applyEdgePreset/);
  assert.match(panel, /atlas_voice_pitch_hz: String\(preset\.voice_pitch_hz\)/);
  assert.match(panel, /previewVoice\("edge", preset\)/);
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

// --- Hands-free call VAD (vad.ts) ---
const vadMod = await compileTs("pages/chat/atlas/vad.ts");

function feed(vad, level, fromMs, toMs, atlas = "listening", stepMs = 50) {
  const events = [];
  for (let t = fromMs; t <= toMs; t += stepMs) {
    const e = vad.feed(level, t, atlas);
    if (e) events.push([e, t]);
  }
  return events;
}

test("VAD: silence stays silent, speech starts, held silence ends turn", () => {
  const vad = new vadMod.Vad();
  assert.deepEqual(feed(vad, 0.002, 0, 2000), []);
  const start = feed(vad, 0.09, 2050, 2600);
  assert.equal(start[0][0], "speech-start");
  assert.equal(vad.userSpeaking, true);
  // Mid-sentence pause (350ms) must not chop the turn.
  assert.deepEqual(feed(vad, 0.002, 2650, 3000), []);
  assert.deepEqual(feed(vad, 0.09, 3050, 3600), []);
  const end = feed(vad, 0.002, 3650, 4800);
  assert.equal(end[0][0], "speech-end");
  assert.equal(vad.userSpeaking, false);
});

test("VAD endpointing: incomplete partial survives a thinking pause", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  feed(vad, 0.09, 1050, 2200);
  vad.setPartialTranscript("go and ask Claude to read the", 2200);
  // 900ms silence would have ended the old flat-400ms turn.
  assert.deepEqual(feed(vad, 0.002, 2250, 3150), []);
  assert.match(vad.endpointDebug.reason, /mid-thought/);
  assert.equal(vad.endpointDebug.requiredSilenceMs, 1400);
  // Dominic resumes; pause counted, turn continues.
  assert.deepEqual(feed(vad, 0.09, 3200, 3900), []);
  assert.equal(vad.endpointDebug.pauses, 1);
  vad.setPartialTranscript("go and ask Claude to read the Atlas folder.", 3900);
  const end = feed(vad, 0.002, 3950, 5000);
  assert.equal(end[0][0], "speech-end");
  assert.ok(end[0][1] - 3950 <= 1000, `complete end took ${end[0][1] - 3950}ms`);
});

test("VAD endpointing: short complete command ends promptly", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  feed(vad, 0.09, 1050, 1700);
  vad.setPartialTranscript("stop", 1000); // stable before silence
  const end = feed(vad, 0.002, 1750, 2800);
  assert.equal(end[0][0], "speech-end");
  assert.ok(end[0][1] - 1750 <= 550, `short end took ${end[0][1] - 1750}ms`);
  assert.match(vad.endpointDebug.reason, /short complete/);
});

test("VAD endpointing: no partial waits longer, noise blip does not reset", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  feed(vad, 0.09, 1050, 2200);
  assert.deepEqual(feed(vad, 0.002, 2250, 2600), []); // 350ms: old code ended ~400
  feed(vad, 0.12, 2650, 2650); // one-frame click
  const end = feed(vad, 0.002, 2700, 3600);
  assert.equal(end[0][0], "speech-end");
  assert.ok(end[0][1] <= 3000, `noise blip delayed end to ${end[0][1]}`);
});

test("VAD endpointing: quiet trailing speech resumes the turn", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  feed(vad, 0.09, 1050, 2200);
  feed(vad, 0.002, 2250, 2600);
  // Sustained quiet tail above hysteresis threshold = still talking.
  assert.deepEqual(feed(vad, 0.02, 2650, 3200), []);
  assert.equal(vad.userSpeaking, true);
  assert.equal(vad.endpointDebug.pauses, 1);
});

test("VAD: cough-length blip is not a turn", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  assert.deepEqual(feed(vad, 0.12, 1050, 1100), []);
  assert.equal(vad.userSpeaking, false);
});

test("VAD: echo-level bleed ignored, normal speech barges in fast", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  const floorBefore = vad.noiseFloor;
  // Atlas speaks for ~6s; echo-level bleed never interrupts AND
  // must not adapt the floor up (the old bug: echo raised the
  // floor, the barge bar rose with it, speech could not clear it).
  assert.deepEqual(feed(vad, 0.03, 1050, 7000, "speaking"), []);
  assert.ok(Math.abs(vad.noiseFloor - floorBefore) < 0.0005,
    `floor adapted during TTS: ${floorBefore} -> ${vad.noiseFloor}`);
  assert.ok(vad.lastThreshold < 0.045,
    `barge threshold too high: ${vad.lastThreshold}`);
  // Normal speech (not shouting) barges within ~250ms.
  const events = feed(vad, 0.06, 7050, 7600, "speaking");
  assert.equal(events[0][0], "barge-in");
  assert.ok(events[0][1] - 7050 <= 250, `barge took ${events[0][1] - 7050}ms`);
  assert.equal(vad.userSpeaking, true);
  // The barge utterance ends on silence even if Atlas is still
  // nominally speaking (TTS winding down).
  const end = feed(vad, 0.002, 7650, 9000, "speaking");
  assert.equal(end[0][0], "speech-end");
});

test("VAD: TTS guard window ignores onset pop, then barge works", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  assert.deepEqual(feed(vad, 0.2, 1050, 1250, "speaking"), []);
  const events = feed(vad, 0.09, 1300, 2000, "speaking");
  assert.equal(events[0][0], "barge-in");
});

test("VAD: talking while Atlas thinks barges in (redirect)", () => {
  const vad = new vadMod.Vad();
  feed(vad, 0.002, 0, 1000);
  // Room tone while thinking: nothing, floor frozen.
  const floorBefore = vad.noiseFloor;
  assert.deepEqual(feed(vad, 0.004, 1050, 3000, "thinking"), []);
  assert.ok(Math.abs(vad.noiseFloor - floorBefore) < 0.0005);
  const events = feed(vad, 0.07, 3050, 3800, "thinking");
  assert.equal(events[0][0], "barge-in");
  assert.equal(vad.userSpeaking, true);
  assert.equal(vad.lastEvent, "barge-in");
  const end = feed(vad, 0.002, 3850, 5200, "thinking");
  assert.equal(end[0][0], "speech-end");
});

test("VAD: muted never starts an utterance", () => {
  const vad = new vadMod.Vad();
  assert.deepEqual(feed(vad, 0.2, 0, 2000, "muted"), []);
  assert.equal(vad.userSpeaking, false);
});

test("PCM: downsample to 16k, PCM16 encode clamps, pre-roll ring", () => {
  const src = new Float32Array(4800).fill(0.5); // 100ms @48k
  const down = vadMod.downsampleTo16k(src, 48000);
  assert.equal(down.length, 1600);
  assert.ok(Math.abs(down[0] - 0.5) < 0.001);
  assert.equal(vadMod.downsampleTo16k(src, 16000).length, 4800);
  const bytes = vadMod.pcm16Bytes(new Float32Array([0, 1, -1, 2, -2]));
  const view = new DataView(bytes.buffer);
  assert.deepEqual(
    [0, 1, 2, 3, 4].map((i) => view.getInt16(i * 2, true)),
    [0, 32767, -32767, 32767, -32767]);
  // Pre-roll holds only the last ~600ms, oldest first.
  const ring = new vadMod.PreRollBuffer(600);
  ring.push(new Float32Array(16000).fill(0.1)); // 1s
  ring.push(new Float32Array([0.9]));
  const snap = ring.snapshot();
  assert.equal(snap.length, 9600);
  assert.equal(snap[snap.length - 1], Math.fround(0.9));
  assert.ok(Math.abs(snap[0] - 0.1) < 0.001);
  ring.clear();
  assert.equal(ring.snapshot().length, 0);
});

test("VAD: utterance cap force-ends a stuck-open mic", () => {
  const vad = new vadMod.Vad({ maxUtteranceMs: 3000 });
  feed(vad, 0.002, 0, 500);
  feed(vad, 0.09, 550, 1000);
  const events = feed(vad, 0.09, 1050, 6000);
  assert.ok(events.some(([e]) => e === "speech-end"));
});

test("rmsLevel + unspokenSentences streaming split", () => {
  assert.equal(vadMod.rmsLevel(new Uint8Array([128, 128, 128])), 0);
  assert.ok(vadMod.rmsLevel(new Uint8Array([255, 0, 255, 0])) > 0.9);
  const first = vadMod.unspokenSentences("All idle. Claude is still work", 0);
  assert.deepEqual(first.sentences, ["All idle."]);
  const second = vadMod.unspokenSentences(
    "All idle. Claude is still working. Anything else?",
    first.spokenUpTo);
  assert.deepEqual(second.sentences,
    ["Claude is still working.", "Anything else?"]);
  assert.deepEqual(vadMod.unspokenSentences("no end yet", 0).sentences, []);
});

const read = (p) => readFileSync(join(process.cwd(), p), "utf8");

test("call screen: brain dropdown, unlocked TTS audio, in-call speaks", () => {
  const call = read("src/pages/chat/atlas/VoiceCall.tsx");
  assert.match(call, /<BrainPill lane="voice" pin=\{pin\} onPinChange=\{onPinChange\} \/>/);
  assert.match(call, /unlockAudio\(\)/);
  const conv = read("src/pages/chat/Conversation.tsx");
  assert.match(conv, /pin=\{session\.model \|\| ""\}/);
  // In-call replies speak even if voice_replies setting is off.
  assert.match(conv, /!voiceReplies && !callOpen/);
  const voice = read("src/pages/chat/atlas/useOperatorVoice.ts");
  // Persistent gesture-unlocked element reused for TTS (iOS play()).
  assert.match(voice, /sharedAudio/);
  assert.match(voice, /const el = unlockAudio\(\) \|\| new Audio\(\)/);
  assert.doesNotMatch(voice, /new Audio\(url\)/);
  // Playback/TTS failure is visible, never silent text-only.
  assert.match(voice, /couldn't play its voice reply/);
  assert.match(voice, /Server voice failed/);
  // Dropdown panel sits above the call overlay (z 95).
  // Barge-in cancels the busy turn + drops the pending spoken reply.
  assert.match(conv, /onBargeIn: \(\) => \{/);
  assert.match(conv, /voiceTurnAfter\.current = null;/);
  // Mic: AEC on, NS/AGC off (iPad speech mangling), mono.
  assert.match(voice, /echoCancellation: true/);
  assert.match(voice, /noiseSuppression: \{ ideal: false \}/);
  assert.match(voice, /autoGainControl: \{ ideal: false \}/);
  assert.match(voice, /channelCount: \{ ideal: 1 \}/);
  // PCM pre-roll capture + live partial captions, recorder fallback.
  assert.match(voice, /createScriptProcessor/);
  assert.match(voice, /preRoll\.current\.snapshot\(\)/);
  assert.match(voice, /partial: true, format: "pcm16"/);
  assert.match(voice, /beginRecording\(stream\)/);
  const api = read("src/lib/api.ts");
  assert.match(api, /voice\/transcribe\$\{opts\?\.partial \? "\/partial" : ""\}/);
  // Debug overlay toggle, persisted, default off.
  assert.match(call, /atlas\.operator\.voiceDebug\.v1/);
  assert.match(call, /atlas-call-debug/);
  const css = read("src/styles/shell.css");
  assert.match(css, /\.model-dropdown-panel \{\n  position:fixed; z-index:120;/);
});

const speech = await compileTs("pages/chat/atlas/speech.ts");

test("speech queue: duplicate sentence ids dropped across paths", () => {
  const q = new speech.SpeechQueue();
  const item = { id: "s:turn1@0#0", text: "All idle.", kind: "reply", group: "s:turn1" };
  assert.equal(q.enqueue(item), true);
  // Same sentence via a second pane / replayed effect: dropped.
  assert.equal(q.enqueue({ ...item }), false);
  assert.equal(q.length, 1);
  assert.equal(q.shift().text, "All idle.");
  // Even after playing, a replay of the same id never re-speaks.
  assert.equal(q.enqueue({ ...item }), false);
  assert.equal(q.enqueue({ ...item, id: "s:turn1@9#0", text: "Next." }), true);
});

test("speech queue: filler superseded by reply, never doubled", () => {
  const q = new speech.SpeechQueue();
  const filler = (id) => ({ id, text: "One moment.", kind: "filler", group: id });
  assert.equal(q.enqueue(filler("filler:1"), 1000), true);
  assert.equal(q.enqueue(filler("filler:2"), 1500), false); // queued already
  q.enqueue({ id: "r#0", text: "Done.", kind: "reply", group: "r" }, 1600);
  assert.equal(q.length, 1); // filler dropped, reply only
  assert.equal(q.peek().text, "Done.");
  q.shift();
  // A fresh filler moments later is the same backchannel race.
  assert.equal(q.enqueue(filler("filler:3"), 2000), false);
  assert.equal(q.enqueue(filler("filler:4"), 1000 + speech.FILLER_MIN_GAP_MS + 1), true);
});

test("speech queue: announcement goes next without clearing reply", () => {
  const q = new speech.SpeechQueue();
  q.enqueue({ id: "r#0", text: "First.", kind: "reply", group: "r" });
  q.enqueue({ id: "r#1", text: "Second.", kind: "reply", group: "r" });
  assert.equal(q.shift().text, "First."); // now playing
  q.enqueueNext({ id: "watch:1:done#0", text: "Claude finished.", kind: "announce", group: "watch:1:done" });
  assert.equal(q.shift().text, "Claude finished.");
  assert.equal(q.shift().text, "Second."); // reply tail preserved, not re-spoken
  const gen = q.generation;
  q.clear();
  assert.equal(q.generation, gen + 1);
});

test("provider lock: one voice per reply, CSRF is retryable", () => {
  const locks = new speech.ProviderLocks();
  assert.equal(locks.get("turn1"), undefined);
  assert.equal(locks.lock("turn1", "server"), "server");
  // Mid-reply CSRF failure must not flip the reply to device voice.
  assert.equal(locks.lock("turn1", "device"), "server");
  assert.equal(locks.lock("turn2", "device"), "device");
  assert.equal(speech.isCsrfError(403, "Invalid CSRF token"), true);
  assert.equal(speech.isCsrfError(403, "Forbidden"), false);
  assert.equal(speech.isCsrfError(500, "Invalid CSRF token"), false);
  // Fallback only when playback never started.
  assert.equal(speech.shouldFallback("never-started"), true);
  assert.equal(speech.shouldFallback("played"), false);
  assert.equal(speech.shouldFallback("interrupted"), false);
});

test("remainder: diverged final never re-speaks heard sentences", () => {
  assert.equal(
    speech.remainderToSpeak("All idle. Claude works.", "All idle. Claude wo", 9),
    "Claude works.");
  assert.equal(
    speech.remainderToSpeak("All idle. Claude works!", "All idle. Claude wo", 9),
    "Claude works!");
  // Final rewrote the spoken sentence: only unheard sentences speak.
  assert.equal(
    speech.remainderToSpeak("Everything is idle. Claude works.", "All idle. Claude wo", 9),
    "Everything is idle. Claude works.");
  assert.equal(speech.remainderToSpeak("Hi.", "", 0), "Hi.");
});

test("call captions: clean slate, history never seeds a new call", () => {
  const history = [
    { id: "m1", role: "user", content: "old question" },
    { id: "m2", role: "assistant", content: "old answer" },
  ];
  // Entry floor at last history message: nothing shows.
  assert.deepEqual(speech.callCaptions(history, "m2", "", false),
    { userCaption: "", assistantCaption: "" });
  // A pre-existing stream is not this call's caption.
  assert.equal(speech.callCaptions(history, "m2", "streaming old", true)
    .assistantCaption, "");
  const live = [...history,
    { id: "m3", role: "user", content: "new question" }];
  assert.deepEqual(speech.callCaptions(live, "m2", "new ans", true),
    { userCaption: "new question", assistantCaption: "new ans" });
  const done = [...live,
    { id: "m4", role: "assistant", content: "new answer" }];
  assert.deepEqual(speech.callCaptions(done, "m2", "", false),
    { userCaption: "new question", assistantCaption: "new answer" });
  // Empty session + unknown floor: blank, not history.
  assert.deepEqual(speech.callCaptions([], "", "", false),
    { userCaption: "", assistantCaption: "" });
  assert.deepEqual(speech.callCaptions(history, "gone", "", false),
    { userCaption: "", assistantCaption: "" });
  assert.deepEqual(speech.callCaptions(history, null, "x", false),
    { userCaption: "", assistantCaption: "" });
});

test("logo level smoothing + reduced motion", () => {
  assert.equal(speech.logoScale(0, false), 1);
  assert.ok(speech.logoScale(1, false) > 1.1);
  assert.equal(speech.logoScale(1, true), 1);
  const a = speech.smoothLevel(0, 1, 16);
  assert.ok(a > 0 && a < 0.5);
  assert.ok(speech.smoothLevel(a, 1, 500) > 0.95);
  assert.equal(speech.smoothLevel(0.5, 5, 16) <= 1, true);
});

test("voice wiring: single queue, provider lock, no rings, starfield", () => {
  const voice = read("src/pages/chat/atlas/useOperatorVoice.ts");
  // One module-level queue shared by every pane.
  assert.match(voice, /const speechQueue = new SpeechQueue\(\);/);
  assert.doesNotMatch(voice, /speechQueue = useRef/);
  // CSRF: refresh + retry before any device fallback.
  assert.match(voice, /refreshCsrfToken\(\)/);
  assert.match(voice, /isCsrfError\(asApiError\(e\)\.status/);
  // Provider lock: server-locked reply never mixes device voice.
  assert.match(voice, /providerLocks\.lock\(item\.group, "device"\)/);
  assert.match(voice, /not switching voices/);
  // Started playback never falls back (British-then-robot repeat).
  assert.match(voice, /started \|\| el\.currentTime > 0/);
  // Prefetch keyed by sentence id, not queue position.
  assert.match(voice, /prefetches\.get\(item\.id\)/); assert.match(voice, /peekMany\(2\)/);
  const conv = read("src/pages/chat/Conversation.tsx");
  assert.match(conv, /dedupeKey: `\$\{group\}@\$\{offset\}`/);
  assert.match(conv, /callCaptions\(/);
  assert.match(conv, /floorId: messages\[messages\.length - 1\]\?\.id/);
  assert.doesNotMatch(conv, /userCaption=\{\s*\[\.\.\.messages\]/);
  const call = read("src/pages/chat/atlas/VoiceCall.tsx");
  assert.doesNotMatch(call, /atlas-ring/);
  assert.match(call, /outputLevel\(\)/);
  assert.match(call, /prefers-reduced-motion: reduce/);
  assert.match(call, /requestAnimationFrame\(tick\)/);
  const css = read("src/styles/atlas-operator.css");
  assert.doesNotMatch(css, /\.atlas-ring/);
  assert.match(css, /\.atlas-call \{[^}]*radial-gradient\(1\.5px 1\.5px at 12% 18%/s);
});

test("agent-name correction: Jonas Clor -> ask Claude", () => {
  assert.equal(
    op.correctAgentNames("Jonas Clor to read the Codex and Atlas folder"),
    "ask Claude to read the Codex and Atlas folder");
  assert.equal(op.correctAgentNames("ask clor to check"),
    "ask Claude to check");
  assert.equal(op.correctAgentNames("tell claw to fix it"),
    "tell Claude to fix it");
  assert.equal(op.correctAgentNames("Jonas is coming for tea"),
    "Jonas is coming for tea");
  assert.equal(op.correctAgentNames("the cloud is grey"),
    "the cloud is grey");
});

test("CSRF stale-cookie recovery: refresh + retry once in api client", () => {
  const api = readFileSync("src/lib/api.ts", "utf8");
  assert.match(api, /export function refreshCsrf/);
  assert.match(api, /\/api\/auth\/me/);
  assert.match(api, /isCsrfError/);
  // Both JSON (STT) and blob (TTS) paths retry after refresh.
  assert.match(api, /reqOnce/);
  assert.match(api, /reqBlobOnce/);
  assert.match(api, /session security token went stale/);
  const voice = readFileSync(
    "src/pages/chat/atlas/useOperatorVoice.ts", "utf8");
  assert.match(voice, /correctAgentNames\(text\.trim\(\)\)/);
});

// --- Floating FAB / panel fit / wake default (bugs 5, 6, 9) ---
test("wake defaults ON; explicit off in settings payload respected", () => {
  assert.equal(op.DEFAULT_SETTINGS.wake_foreground, true);
  assert.equal(op.parseSettings(null).wake_foreground, true);
  assert.equal(op.parseSettings({}).wake_foreground, true);
  assert.equal(
    op.parseSettings({ wake_foreground: false }).wake_foreground, false);
  assert.match(op.WAKE_LIMITS, /On by default/);
  assert.match(op.WAKE_LIMITS, /first tap/);
});

test("wake guard: Atlas TTS / echo tail cannot self-wake", () => {
  assert.equal(op.wakeShouldFire("Atlas, hello", 5000, 0, false), true);
  assert.equal(op.wakeShouldFire("this is Atlas", 5000, 0, true), false);
  assert.equal(op.wakeShouldFire("Atlas", 5000, 6500, false), false);
  assert.equal(op.wakeShouldFire("atlasstack", 5000, 0, false), false);
});

test("FAB dock/snap/clamp incl. visual-viewport pan (keyboard)", () => {
  // iPad portrait, keyboard panned visual rect: origin x=0,y=380.
  const v = { x: 0, y: 380, w: 820, h: 560 };
  const docked = op.dockPosition({ edge: "right", offset: 1 }, v.w, v.h,
    op.FAB_SIZE, op.FAB_MARGIN, v);
  assert.equal(docked.x, 820 - 54 - 12);
  assert.ok(docked.y >= v.y + 12 && docked.y + 54 <= v.y + v.h - 12);
  // Drop left-of-centre snaps left; offset survives round-trip.
  const snap = op.snapDock(40, v.y + 200, v.w, v.h, op.FAB_SIZE, op.FAB_MARGIN, v);
  assert.equal(snap.edge, "left");
  const back = op.dockPosition(snap, v.w, v.h, op.FAB_SIZE, op.FAB_MARGIN, v);
  assert.equal(back.x, 12);
  assert.ok(Math.abs(back.y - (v.y + 200)) <= 1);
  // Wild drags clamp inside the visible rect, never off the left.
  const c = op.clampFabPos(-500, -500, v.w, v.h, op.FAB_SIZE, op.FAB_MARGIN, v);
  assert.deepEqual(c, { x: 12, y: v.y + 12 });
  assert.deepEqual(op.parseFabDock({ edge: "left", offset: 9 }),
    { edge: "left", offset: 1 });
  assert.deepEqual(op.parseFabDock("junk"), op.DEFAULT_FAB_DOCK);
  assert.equal(op.isFabDrag(3, 3), false);
  assert.equal(op.isFabDrag(10, 0), true);
});

test("panel position always inside visual rect (phone/iPad/desktop)", () => {
  for (const v of [
    { x: 0, y: 0, w: 390, h: 844 },
    { x: 0, y: 380, w: 820, h: 560 },   // iPad + keyboard pan
    { x: 120, y: 0, w: 700, h: 900 },   // pinch pan right
    { x: 0, y: 0, w: 1440, h: 900 },
  ]) {
    for (const edge of ["left", "right"]) {
      const fab = op.dockPosition({ edge, offset: 0.9 }, v.w, v.h,
        op.FAB_SIZE, op.FAB_MARGIN, v);
      const panel = { w: Math.min(410, v.w - 24), h: Math.min(640, v.h - 24) };
      const pos = op.panelPosition(fab, panel, v.w, v.h,
        op.FAB_SIZE, op.FAB_MARGIN, v);
      assert.ok(pos.x >= v.x + 12, `left clip ${JSON.stringify({ v, edge, pos })}`);
      assert.ok(pos.x + panel.w <= v.x + v.w - 12 + 0.001);
      assert.ok(pos.y >= v.y + 12);
      assert.ok(pos.y + panel.h <= v.y + v.h - 12 + 0.001);
    }
  }
});

test("operator CSS: vv-clamped panel, internal scroll, centred icons", () => {
  const css = read("src/styles/atlas-operator.css");
  assert.match(css, /\.atlas-overlay \{[^}]*max-height: calc\(var\(--vv-h/);
  assert.match(css, /\.atlas-overlay \{[^}]*overflow-y: auto/);
  assert.match(css, /\.atlas-panel-scrim \{[^}]*left: var\(--vv-left/);
  assert.match(css, /\.atlas-panel \{[^}]*min-width: 0/);
  assert.match(css, /\.atlas-fab \{[^}]*touch-action: none/);
  // Silent wake listening = plain logo: no rotating ring/spinner.
  assert.doesNotMatch(css, /atlas-fab-ring/);
  assert.doesNotMatch(css, /wake-listening \.atlas-fab-wave/);
  assert.match(css, /wake-capturing \.atlas-fab-wave/);
  assert.match(css, /wake-speaking \.atlas-fab-wave/);
  assert.match(css, /@keyframes atlas-fab-wave/);
  // Call orb: logo contained with padding inside circle barrier.
  assert.match(css, /\.atlas-orb-frame \{[^}]*border-radius: 50%/);
  assert.match(css, /\.atlas-orb-frame \{[^}]*overflow: hidden/);
  assert.match(css, /\.atlas-orb \{[^}]*object-fit: contain/);
  assert.doesNotMatch(css, /\.atlas-orb \{[^}]*object-fit: cover/);
  const chat = read("src/styles/chat.css");
  assert.match(chat, /\.chat-hbtn-ic \{[^}]*justify-content: center/);
  assert.match(chat, /\.chat-hbtn-ic \{[^}]*line-height: 0/);
  assert.match(chat, /\.chat-hbtn-ic svg \{[^}]*display: block/);
  const wake = read("src/pages/chat/atlas/wake.ts");
  assert.match(wake, /localStorage\.getItem\(WAKE_KEY\) !== "0"/);
  assert.match(wake, /pointerdown/); // gesture-armed, no load prompt
  assert.match(wake, /atlas:voice-phase/); // TTS self-trigger guard
  const app = read("src/App.tsx");
  assert.match(app, /<FloatingOverlay/); // dashboard-wide mount
  assert.match(app, /useWakeWord\(wakeOn && phase === "app"/);
  // Wake must NOT open the menu; it captures a command in place.
  assert.doesNotMatch(app, /useWakeWord\([^)]*setOverlayOpen/);
  assert.match(app, /atlas:operator-voice-command/);
  assert.match(wake, /"capturing"/);
  assert.match(wake, /"speaking"/);
});

// --- Wake command capture + filler timing (Dominic dogfood) ---
test("wake command extraction: one breath, wake-only, no wake", () => {
  assert.equal(op.wakeCommandFrom("Atlas, check what Claude is doing"),
    "check what Claude is doing");
  assert.equal(op.wakeCommandFrom("hey Atlas delegate this to Codex"),
    "delegate this to Codex");
  assert.equal(op.wakeCommandFrom("Atlas"), "");
  assert.equal(op.wakeCommandFrom("Atlas."), "");
  assert.equal(op.wakeCommandFrom("check Claude"), null);
  assert.equal(op.wakeCommandFrom("atlasstack is great"), null);
  assert.equal(op.stripWakePrefix("Atlas, check Claude"), "check Claude");
  assert.equal(op.stripWakePrefix("check Claude"), "check Claude");
});

test("filler: slow turns only, never greetings/acks", () => {
  assert.ok(op.FILLER_DELAY_MS >= 1200 && op.FILLER_DELAY_MS <= 1500);
  for (const t of ["hello", "Hello.", "hi", "hey", "thanks", "okay",
                   "good morning", "bro"])
    assert.equal(op.isTrivialUtterance(t), true, t);
  for (const t of ["check what Claude is doing", "hello, check Claude",
                   "delegate this to Codex and report back"])
    assert.equal(op.isTrivialUtterance(t), false, t);
  const voice = read("src/pages/chat/atlas/useOperatorVoice.ts");
  assert.match(voice, /FILLER_DELAY_MS/);
  assert.match(voice, /isTrivialUtterance\(clean\)/);
});

// --- Wake lifecycle + call-join race (2026-12-31) ---
test("wake: silence-end re-arms, every tap retries, no denied latch", () => {
  const wake = read("src/pages/chat/atlas/wake.ts");
  // not-allowed after listening = timer restart outside gesture:
  // re-arm, never latch blocked.
  assert.match(wake, /everListened/);
  assert.match(wake, /err === "not-allowed" && everListened/);
  // Every tap retries synchronously (no one-shot gesture).
  assert.doesNotMatch(wake, /if \(gestured\) return;/);
  assert.match(wake, /blocked = false;\s*\n\s*window\.clearTimeout\(restartTimer\);\s*\n\s*start\(\);/);
  // permissions.query: only granted honoured (Safari denied
  // pre-prompt must not latch).
  assert.doesNotMatch(wake, /st\.state === "denied"/);
  assert.match(wake, /st\.state === "granted"/);
  // aborted reschedules (Safari may never fire onend).
  assert.doesNotMatch(wake, /err === "aborted"\) return/);
  // Stale phase sources pruned by timestamp watchdog.
  assert.match(wake, /PHASE_STALE_MS = 45_000/);
  assert.match(wake, /setInterval\(applyPhases, 5_000\)/);
  // Call handoff events.
  assert.match(wake, /atlas:wake-stop/);
  assert.match(wake, /atlas:wake-resume/);
  const overlay = read("src/pages/chat/atlas/FloatingOverlay.tsx");
  assert.match(overlay, /not listening yet — tap anywhere/);
  assert.match(overlay, /tap anywhere to retry/);
  assert.doesNotMatch(overlay, /toggle wake off and on/);
});

test("call join: wake stops before mic, capture verified, end resumes", () => {
  const voice = read("src/pages/chat/atlas/useOperatorVoice.ts");
  // Synchronous wake-stop ahead of getUserMedia in openMic/startCall.
  assert.match(voice, /stopWakeForCall\(\);\s*\n\s*unlockSpeech\(\);/);
  assert.match(voice, /atlas:wake-stop/);
  assert.match(voice, /atlas:wake-resume/);
  // AudioContext resume awaited + running checked.
  assert.match(voice, /await Promise\.race\(\[\s*\n\s*ctx\.resume\(\)/);
  assert.match(voice, /ctx\.state !== "running"\) return false/);
  // Analyser/track verification + one fresh-stream recreate +
  // visible error when still silent.
  assert.match(voice, /verifyCapture/);
  assert.match(voice, /track\.readyState !== "live" \|\| !track\.enabled \|\| track\.muted/);
  assert.match(voice, /openMic\(true\)/);
  assert.match(voice, /isn't picking up sound/);
  // endCall resumes wake synchronously (force).
  assert.match(voice, /resumeWake\(true\)/);
  // Phase heartbeat + unmount idle broadcast.
  assert.match(voice, /15_000/);
  assert.match(voice, /phase: "idle", source: voiceSource\.current/);
  // Preview broadcasts idle on error/catch.
  const panel = read("src/pages/chat/atlas/OperatorPanel.tsx");
  assert.match(panel, /audio\.onerror = \(\) => phase\("idle"\)/);
  assert.match(panel, /source: "voice-preview"/);
});

test("chrome: brain pill capped, split/bell share tab height", () => {
  const opCss = read("src/styles/atlas-operator.css");
  assert.match(opCss, /\.atlas-brain-pill \{[^}]*max-width: min\(440px, 100%\)/);
  const css = read("src/styles/chat-responsive.css");
  assert.match(css, /\.chat-page \.chat-ctl \{[^}]*height: 32px/);
  assert.match(css, /\.chat-page \.chat-meta-right \{[^}]*max-width: min\(440px, 58%\)/);
  assert.match(css, /\.chat-page \.chat-ctl span \{ display: none; \}/);
});

test("wake capture merge: tail segment never drops command beginning", () => {
  // Dominic dogfood: interim heard the beginning, final only tail.
  assert.equal(
    op.mergeWakeCommand(
      "go and get Claude to review the atlas", "folder please"),
    "go and get Claude to review the atlas folder please");
  // Growing interim replaces; shorter revision never shrinks.
  assert.equal(op.mergeWakeCommand("go and get", "go and get Claude"),
    "go and get Claude");
  assert.equal(op.mergeWakeCommand("go and get Claude", "go and get"),
    "go and get Claude");
  // Overlap dedupes.
  assert.equal(
    op.mergeWakeCommand("review the atlas", "the atlas folder please"),
    "review the atlas folder please");
  assert.equal(op.mergeWakeCommand("", "check Claude"), "check Claude");
  assert.equal(op.mergeWakeCommand("check Claude", ""), "check Claude");
  const wake = read("src/pages/chat/atlas/wake.ts");
  assert.match(wake, /mergeWakeCommand\(pendingCommand, command\)/);
  assert.match(wake, /correctAgentNames\(command\.trim\(\)\)/);
  assert.match(wake, /recent\s*\.map/); // pre-roll reconstruction (merged, not joined)
});

test("spoken text: paths/markdown normalised, never slash-read", () => {
  const spoken = op.spokenText(
    "Here are your folders:\n" +
    "- `~` \u2192 `/root`\n" +
    "- `~/agent-workspace` (default/current) \u2192 `/root/agent-workspace`\n" +
    "- `~/atlas` \u2192 `/root/atlas`\n" +
    "- `/tmp` \u2192 `/tmp`\n" +
    "Which one do you want to work in?");
  assert.match(spoken, /home folder/);
  assert.match(spoken, /the agent workspace folder/);
  assert.match(spoken, /the atlas folder/);
  assert.match(spoken, /temp folder/);
  assert.doesNotMatch(spoken, /\/|~|\u2192|`/);
  assert.doesNotMatch(spoken, /slash/i);
  const chunks = op.sentenceChunks(
    "See `~/atlas` and `/tmp` for **details**.");
  assert.match(chunks.join(" "), /the atlas folder/);
  assert.match(chunks.join(" "), /temp folder/);
  assert.doesNotMatch(chunks.join(" "), /\/|~|\*/);
});

test("approval cards render inside the voice call", () => {
  const call = readFileSync(
    join(process.cwd(), "src/pages/chat/atlas/VoiceCall.tsx"), "utf8");
  const conv = readFileSync(
    join(process.cwd(), "src/pages/chat/Conversation.tsx"), "utf8");
  const card = readFileSync(
    join(process.cwd(), "src/pages/chat/ApprovalCard.tsx"), "utf8");
  const css = readFileSync(
    join(process.cwd(), "src/styles/atlas-operator.css"), "utf8");
  assert.match(call, /<ApprovalCard/);
  assert.match(call, /approval=\{approvals\[0\]\}/);
  assert.match(call, /more queued after this/);
  assert.match(call, /denyLabel="Decline"/);
  assert.match(call, /saying “yes” won’t approve/);
  assert.match(call, /Waiting for approval — tap a choice/);
  assert.match(conv, /approvals=\{visibleApprovals\}/);
  assert.match(conv, /onApprovalResolved=\{onApprovalResolved\}/);
  assert.doesNotMatch(conv, /waiting for your tap/);
  assert.match(card, /Allow once/);
  assert.match(card, /Don't ask again/);
  assert.match(card, /denyLabel = "Deny"/);
  assert.match(css, /\.atlas-call-approvals \.approval-btn \{[^}]*min-height: 44px/);
});

test("call logo is static, pulse ring carries amplitude", () => {
  const call = readFileSync(
    join(process.cwd(), "src/pages/chat/atlas/VoiceCall.tsx"), "utf8");
  const css = readFileSync(
    join(process.cwd(), "src/styles/atlas-operator.css"), "utf8");
  assert.doesNotMatch(call, /logoScale/);
  assert.doesNotMatch(call, /orb\.style\.transform/);
  assert.match(call, /setProperty\("--pulse"/);
  assert.match(call, /atlas-orb-pulse echo/);
  assert.match(css, /\.atlas-orb \{[^}]*transform: none/);
  assert.match(css, /\.atlas-orb-pulse \{[^}]*var\(--pulse\)/);
  assert.match(css, /rgba\(124, 92, 255/);
  assert.match(css, /rgba\(96, 140, 255/);
  // Approval card must not shrink/move the logo.
  assert.doesNotMatch(css, /has-approval \.atlas-orb/);
  // Reduced motion: still faint ring, no expansion.
  assert.match(css, /prefers-reduced-motion[\s\S]*\.atlas-orb-pulse/);
});

test("wake dedupe: repeated segments + art folder (2026-12-31)", () => {
  // Exact dogfood: said "atlas go and get Claude to read the
  // atlas folder and tell me what it does", heard duplicated.
  assert.equal(
    op.correctAgentNames(
      "get Claude get Claude Go and get Claude to read the art folder and tell me what it does"),
    "Go and get Claude to read the Atlas folder and tell me what it does");
  // Fragment then fuller revision: containment, not append.
  assert.equal(
    op.mergeWakeCommand(
      "get Claude", "go and get Claude to read the atlas folder"),
    "go and get Claude to read the Atlas folder".replace("Atlas", "atlas"));
  assert.equal(
    op.mergeWakeCommand(
      "go and get Claude to read the atlas folder", "get Claude"),
    "go and get Claude to read the atlas folder");
  assert.equal(
    op.dedupeRepeatedSegments("check Claude check Claude please"),
    "check Claude please");
  // Legit repeats / ordinary speech survive.
  assert.equal(op.dedupeRepeatedSegments("very very good"), "very very good");
  assert.equal(
    op.correctAgentNames("show me the art folder photos"),
    "show me the art folder photos");
  assert.equal(
    op.correctAgentNames("get Claude to read the art folder"),
    "get Claude to read the Atlas folder");
  // Wake recent-buffer merges segments, never joins raw revisions.
  const wake = readFileSync(
    join(process.cwd(), "src/pages/chat/atlas/wake.ts"), "utf8");
  assert.match(wake, /reduce\(\(acc, seg\) => mergeWakeCommand/);
  assert.doesNotMatch(wake, /recent\.map\(\(r\) => r\.text\)\.join/);
});

test("call capture: zero PCM recovers, never didn't-catch", () => {
  const voice = readFileSync(
    join(process.cwd(), "src/pages/chat/atlas/useOperatorVoice.ts"),
    "utf8");
  // Watchdog + backoff recovery + track/context interruption.
  assert.match(voice, /captureZeroSince/);
  assert.match(voice, /recoverCapture/);
  assert.match(voice, /\[0, 1200, 3000\]/);
  assert.match(voice, /track\.onmute/);
  assert.match(voice, /ctx\.onstatechange/);
  // Exact-zero utterance: no STT, mic error + recovery.
  assert.match(voice, /peak === 0/);
  assert.match(voice, /heardSpeech/);
  assert.match(voice, /couldn't make out the words/);
  // Another pane ending must not disable shared tracks.
  assert.match(voice, /activeCalls === 0/);
  // UI never claims Listening while capture is silent.
  const call = readFileSync(
    join(process.cwd(), "src/pages/chat/atlas/VoiceCall.tsx"), "utf8");
  assert.match(call, /captureSilent/);
  assert.match(call, /Mic not picking up/);
});

test("call mic handoff: wake aborts and acks before capture opens", () => {
  const wake = read("src/pages/chat/atlas/wake.ts");
  const voice = read("src/pages/chat/atlas/useOperatorVoice.ts");
  // Graceful stop() kept the mic; abort + ack is the release proof.
  assert.match(wake, /r\.abort \?\? r\.stop/);
  assert.match(wake, /atlas:wake-stopped/);
  assert.match(voice, /await stopWakeForCall\(\)/);
  // Capture context born in the Start tap, not after awaits.
  assert.match(voice, /tapCtx = new Ctx\(\)/);
  assert.match(voice, /startVadLoop\(stream, tapCtx\)/);
  // Disabled/muted shared stream is not reused as if live.
  assert.match(voice, /t\.enabled && !t\.muted/);
  // The tap opening the call does not start wake SR first.
  assert.match(wake, /data-atlas-call/);
  assert.match(read("src/pages/chat/Conversation.tsx"), /data-atlas-call/);
});

test("call stays open when first voice send materialises draft", () => {
  // Dominic 2026-12-31: joined call on a draft, said "hello", first
  // send created the real session and the id swap remounted
  // Conversation (key=session.id), resetting callOpen -> chat.
  const chat = read("src/pages/chat/Chat.tsx");
  const pane = read("src/pages/chat/PaneView.tsx");
  const conv = read("src/pages/chat/Conversation.tsx");
  const app = read("src/App.tsx");
  assert.match(chat, /conversationIdentity/);
  assert.match(chat, /conversationKey=\{identityFor\(paneId\)\}/);
  assert.match(pane, /key=\{p\.conversationKey \|\| s\.id\}/);
  assert.doesNotMatch(pane, /<Conversation\s+key=\{s\.id\}/);
  // Wake transcript while call open: in-place, no navigate/select.
  assert.match(conv, /atlas\.operator\.callOpenSid/);
  assert.match(chat, /callOpenSid[\s\S]*atlas:operator-voice-send/);
  assert.match(app, /callOpen[\s\S]*!ws\.visited\.includes\("chat"\)/);
});

test("minimised call PiP: drag/snap/persist, controls, call stays mounted", () => {
  const call = read("src/pages/chat/atlas/VoiceCall.tsx");
  const conv = read("src/pages/chat/Conversation.tsx");
  const css = read("src/styles/atlas-operator.css");
  assert.match(call, /atlas-call-pip/);
  assert.match(call, /Minimise call/);
  assert.match(call, /Expand Atlas call/);
  assert.match(call, /Turn speaker off/);
  assert.match(call, /Mute microphone/);
  assert.match(call, /End voice call/);
  // FAB-style drag: coalesced point, direct transform, threshold,
  // click suppression, nearest-edge snap, persisted dock.
  assert.match(call, /getCoalescedEvents/);
  assert.match(call, /isFabDrag\(dx, dy\)/);
  assert.match(call, /suppressPipClickUntil/);
  assert.match(call, /edge: d\.x \+ PIP_W \/ 2/);
  assert.match(call, /atlas\.operator\.callPip\.v1/);
  assert.match(css, /\.atlas-call-pip\.dragging/);
  assert.match(css, /touch-action: none/);
  // Speaker off silences current + future call speech.
  assert.match(conv, /callSpeakerOn/);
  assert.match(conv, /if \(!on\) voice\.stopSpeaking\(\)/);
});

test("PWA exit stops mic; return requires tap, never auto-reopens", () => {
  const wake = read("src/pages/chat/atlas/wake.ts");
  const voice = read("src/pages/chat/atlas/useOperatorVoice.ts");
  const conv = read("src/pages/chat/Conversation.tsx");
  for (const src of [wake, voice, conv]) {
    assert.match(src, /visibilitychange/);
    assert.match(src, /pagehide/);
    assert.match(src, /freeze/);
  }
  // Wake abort releases Safari's mic hold; return only re-arms.
  assert.match(wake, /onPageExit[\s\S]*stopRec\(true\)/);
  assert.match(wake, /needsGestureAfterAway = true/);
  assert.match(wake, /onPageReturn[\s\S]*setState\("armed"\)/);
  assert.doesNotMatch(wake, /else start\(\);/);
  // Call capture fully stops tracks and suspends output context.
  assert.match(voice, /function stopSharedMic\(\)/);
  assert.match(voice, /stream\?\.getTracks\(\)\.forEach[\s\S]*t\.stop\(\)/);
  assert.match(voice, /suspendForPageExit[\s\S]*stopSharedMic\(\)/);
  assert.match(voice, /outputCtx\.suspend\(\)/);
  assert.match(voice, /Microphone stopped because Atlas left the screen/);
  // Async mic opens racing app exit are discarded, not retained.
  assert.match(voice, /if \(document\.hidden\) \{[\s\S]*stream\.getTracks\(\)/);
  // Composer dictation aborts on exit too.
  assert.match(conv, /stopOnExit[\s\S]*rec\?\.abort/);
});
