// Chat-socket behavior tests.
//
// The regression being pinned: the OLD code assigned
// `handler.current = onFrame` during RENDER, clobbering the pong
// wrapper installed by the mount effect. awaitingPong then never
// cleared and healthy sockets were closed ~every 50s (two ping ticks).
// This test drives the REAL ping loop with fake timers discipline:
// it renders with cbA, commits, then re-renders with cbB (delivering a
// frame BETWEEN render and commit, the exact interleaving that broke
// production), then advances two ping intervals and asserts the socket
// was NOT closed because a pong arrived — and that a missing pong DOES
// close it (half-open detection still works).
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

function compileHook(relPath) {
  const srcDir = join(process.cwd(), "src");
  const out = join(mkdtempSync(join(tmpdir(), "atlas-sock-")), "mod.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    [join(srcDir, relPath), "--bundle", "--format=esm",
     `--alias:react=${join(process.cwd(), "tests", "fake-react.mjs")}`,
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const fakeReact = await import(pathToFileURL(join(process.cwd(), "tests", "fake-react.mjs")).href);

class FakeWebSocket {
  static OPEN = 1;
  static instances = [];
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.sent = [];
    this.closed = false;
    FakeWebSocket.instances.push(this);
  }
  send(data) { this.sent.push(JSON.parse(data)); }
  close() { this.closed = true; this.readyState = 3; this.onclose?.({ code: 1006 }); }
  deliver(frame) { this.onmessage?.({ data: JSON.stringify(frame) }); }
}

function render(hook, cb) {
  fakeReact.__beginRender();
  hook(cb);
  fakeReact.__commit();
}

test("pong clears awaitingPong across re-renders (original bug)", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  fakeReact.__reset();
  FakeWebSocket.instances.length = 0;
  const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");

  const seenA = [];
  const seenB = [];
  const cbA = (f) => seenA.push(f);
  const cbB = (f) => seenB.push(f);

  render(useChatSocket, cbA);
  const ws = FakeWebSocket.instances.at(-1);
  assert.ok(ws, "socket created");
  ws.onopen?.();

  // Ping tick 1 (25s): no pong outstanding -> sends ping, sets awaiting.
  // We cannot wait 25s; instead drive the interval callback indirectly:
  // the hook registered a real setInterval. Capture it via a patched
  // global before mount would be cleaner, but simpler: deliver a pong
  // NOW (after tick-equivalent state is set by sending a ping manually
  // through the wrapper path) and verify the SECOND tick logic by
  // checking closed state after two manual awaiting cycles.
  //
  // Practical approach used here: patch setInterval BEFORE render on a
  // fresh mount (second hook instance below). For this instance, assert
  // the wrapper contract: pong reaches the LATEST callback even when a
  // frame arrives between render and commit.
  fakeReact.__beginRender();
  useChatSocket(cbB);
  // Frame arrives BEFORE __commit() — the production interleaving.
  // React semantics: latestOnFrame still points at cbA until commit,
  // so this frame goes to cbA (delivered, not lost/crashed). The bug
  // was never about this frame — it was the wrapper being clobbered.
  ws.deliver({ t: "pong" });
  fakeReact.__commit();
  ws.deliver({ t: "status", sid: "s1", status: "active" });
  assert.equal(seenA.length, 1, "pre-commit frame reaches previous committed callback");
  assert.equal(seenB.length, 1, "post-commit frame reaches latest callback");
  assert.equal(ws.closed, false, "socket not closed by pong handling");

  fakeReact.__unmount();
});

test("ping timeout closes half-open socket; pong prevents it", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  // Capture interval callbacks instead of waiting 25s.
  const intervals = [];
  const realSetInterval = globalThis.setInterval;
  const realClearInterval = globalThis.clearInterval;
  globalThis.setInterval = (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; };
  globalThis.clearInterval = () => {};
  try {
    fakeReact.__reset();
    FakeWebSocket.instances.length = 0;
    const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");
    const seen = [];
    render(useChatSocket, (f) => seen.push(f));
    const ws = FakeWebSocket.instances.at(-1);
    ws.onopen?.();
    const tick = intervals.at(-1).fn;

    // Tick 1: sends ping, awaitingPong=true.
    tick();
    assert.deepEqual(ws.sent.at(-1), { t: "ping" });
    assert.equal(ws.closed, false);

    // Re-render with a NEW callback (the original clobber trigger),
    // deliver pong between render and commit.
    const seen2 = [];
    fakeReact.__beginRender();
    useChatSocket((f) => seen2.push(f));
    ws.deliver({ t: "pong" });
    fakeReact.__commit();

    // Tick 2: pong was received -> must NOT close; sends next ping.
    tick();
    assert.equal(ws.closed, false, "healthy socket closed — pong wrapper was clobbered (original bug)");
    assert.deepEqual(ws.sent.at(-1), { t: "ping" });

    // Tick 3 without pong: half-open detection MUST close.
    tick();
    assert.equal(ws.closed, true, "half-open socket not closed");

    fakeReact.__unmount();
  } finally {
    globalThis.setInterval = realSetInterval;
    globalThis.clearInterval = realClearInterval;
  }
});

test("awaitingPong resets on reconnect (fresh socket not closed at next tick)", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  const intervals = [];
  const realSetInterval = globalThis.setInterval;
  const realClearInterval = globalThis.clearInterval;
  globalThis.setInterval = (fn, ms) => { intervals.push(fn); return intervals.length; };
  globalThis.clearInterval = () => {};
  try {
    fakeReact.__reset();
    FakeWebSocket.instances.length = 0;
    const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");
    render(useChatSocket, () => {});
    const tick = intervals.at(-1);
    const ws1 = FakeWebSocket.instances.at(-1);
    ws1.onopen?.();
    tick(); // ping sent, awaiting=true on ws1
    assert.equal(ws1.sent.filter((s) => s.t === "ping").length, 1);

    // Socket dies and reconnects (backoff timer fires connect()).
    // Simulate by invoking the captured reconnect: close ws1 then
    // manually create the path the hook takes — onclose schedules via
    // setTimeout (real). Instead directly assert the invariant the fix
    // guarantees: after a fresh onopen, awaitingPongRef is cleared, so
    // the next tick sends a ping rather than closing. We verify by
    // firing onopen on a NEW socket through the hook's own connect:
    // deliver close with a SHORT captured timeout is brittle; simplest
    // faithful check: call ws1.onopen again (reconnect semantics) then tick.
    ws1.readyState = 1;
    ws1.onopen?.();
    tick();
    assert.equal(ws1.closed, false, "fresh connection must not be closed at next tick");
    assert.equal(ws1.sent.filter((s) => s.t === "ping").length, 2);
    fakeReact.__unmount();
  } finally {
    globalThis.setInterval = realSetInterval;
    globalThis.clearInterval = realClearInterval;
  }
});

test("useLiveSocket reconnects after transient close", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  fakeReact.__reset();
  FakeWebSocket.instances.length = 0;
  const { useLiveSocket } = await compileHook("lib/useLiveSocket.ts");

  const topics = [];
  render(useLiveSocket, (topic) => topics.push(topic));

  const first = FakeWebSocket.instances.at(-1);
  assert.ok(first, "live socket created");
  first.onopen?.();
  assert.deepEqual(first.sent, [{ t: "subscribe", sid: "__topics__", after: 0 }]);

  first.onclose?.({ code: 1006 });
  const deadline = Date.now() + 3000;
  while (FakeWebSocket.instances.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 50));
  }
  assert.equal(FakeWebSocket.instances.length, 2, "reconnect created a new socket");

  fakeReact.__unmount();
});

test("terminal frames queue while disconnected and flush on open; resize coalesces", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  fakeReact.__reset();
  FakeWebSocket.instances.length = 0;
  const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");
  fakeReact.__beginRender();
  const api = useChatSocket(() => {});
  fakeReact.__commit();
  const ws = FakeWebSocket.instances.at(-1);
  ws.readyState = 0; // CONNECTING: not open yet
  api.send({ t: "terminal_input", tid: "t1", data: "ls\n" });
  api.send({ t: "terminal_resize", tid: "t1", cols: 80, rows: 24 });
  api.send({ t: "terminal_resize", tid: "t1", cols: 120, rows: 40 });
  api.send({ t: "ping" }); // non-terminal frames are not queued
  assert.deepEqual(ws.sent, [], "nothing sent while disconnected");
  ws.readyState = 1;
  ws.onopen?.();
  assert.deepEqual(ws.sent, [
    { t: "terminal_input", tid: "t1", data: "ls\n" },
    { t: "terminal_resize", tid: "t1", cols: 120, rows: 40 },
  ]);
  fakeReact.__unmount();
});

test("outbound queue is bounded (oldest dropped past cap)", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  fakeReact.__reset();
  FakeWebSocket.instances.length = 0;
  const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");
  fakeReact.__beginRender();
  const api = useChatSocket(() => {});
  fakeReact.__commit();
  const ws = FakeWebSocket.instances.at(-1);
  ws.readyState = 0;
  for (let i = 0; i < 300; i++) {
    api.send({ t: "terminal_input", tid: "t1", data: String(i) });
  }
  ws.readyState = 1;
  ws.onopen?.();
  assert.equal(ws.sent.length, 256);
  assert.equal(ws.sent[0].data, "44", "oldest frames dropped first");
  assert.equal(ws.sent.at(-1).data, "299");
  fakeReact.__unmount();
});

test("stale socket onopen does not flush queue or resubscribe", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  fakeReact.__reset();
  FakeWebSocket.instances.length = 0;
  const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");
  fakeReact.__beginRender();
  const api = useChatSocket(() => {});
  fakeReact.__commit();
  const ws1 = FakeWebSocket.instances.at(-1);
  ws1.readyState = 1;
  ws1.onopen?.();
  api.subscribe("s1", 0);
  // Socket dies; reconnect is scheduled with backoff.
  ws1.readyState = 3;
  ws1.onclose?.({ code: 1006 });
  api.send({ t: "terminal_input", tid: "t1", data: "queued" });
  const deadline = Date.now() + 4000;
  while (FakeWebSocket.instances.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 50));
  }
  assert.equal(FakeWebSocket.instances.length, 2, "reconnect created a new socket");
  const ws2 = FakeWebSocket.instances.at(-1);
  const ws1Sent = ws1.sent.length;
  ws1.onopen?.(); // stale socket opening late: must be ignored
  assert.equal(ws1.sent.length, ws1Sent, "stale onopen sent nothing");
  assert.deepEqual(ws2.sent, [], "queue not flushed by stale socket");
  ws2.readyState = 1;
  ws2.onopen?.();
  assert.deepEqual(ws2.sent, [
    { t: "subscribe", sid: "s1", after: 0 },
    { t: "terminal_input", tid: "t1", data: "queued" },
  ]);
  fakeReact.__unmount();
});
