// Chat-socket behavior tests: the pong wrapper must survive re-renders
// (the old render-time `handler.current = onFrame` clobbered it, so
// awaitingPong never cleared and healthy sockets closed ~every 50s).
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

// esbuild alias: route "react" (and relative imports of usePolling,
// which calls useContext) to our fake. The relative-import alias is
// only a textual pre-pass for this one known path.
import { readFileSync, writeFileSync } from "node:fs";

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

test("pong wrapper survives re-renders with a new callback", async () => {
  globalThis.WebSocket = FakeWebSocket;
  globalThis.window = {
    location: { protocol: "http:", host: "localhost:8080", hash: "", pathname: "/" },
  };
  fakeReact.__reset();
  const { useChatSocket } = await compileHook("pages/chat/useChatSocket.ts");

  const seenA = [];
  const seenB = [];
  const cbA = (f) => seenA.push(f);
  const cbB = (f) => seenB.push(f);

  fakeReact.__beginRender();
  useChatSocket(cbA);
  fakeReact.__beginRender();
  useChatSocket(cbA); // re-render, same callback

  const ws = FakeWebSocket.instances.at(-1);
  assert.ok(ws, "socket created");

  // A pong arrives: wrapper must clear awaitingPong (internal), then
  // dispatch to the LATEST callback. After a re-render with cbB, the
  // next pong must reach cbB (not be swallowed by a stale wrapper,
  // and not crash by dispatching through a clobbered slot).
  fakeReact.__beginRender();
  useChatSocket(cbB);
  ws.deliver({ t: "pong" });
  ws.deliver({ t: "status", sid: "s1", status: "active" });
  assert.equal(seenB.length, 2, "latest callback receives frames after re-render");
  assert.equal(seenA.length, 0, "stale callback not called");

  // Unmount must clear the 25s ping interval, or the test process
  // never exits (the hook's cleanup does clearInterval — verify by
  // process liveness in the runner; here we just run it).
  fakeReact.__unmount();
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
  fakeReact.__beginRender();
  useLiveSocket((topic) => topics.push(topic));

  const first = FakeWebSocket.instances.at(-1);
  assert.ok(first, "live socket created");
  first.onopen?.();
  assert.deepEqual(first.sent, [{ t: "subscribe", sid: "__topics__", after: 0 }]);

  // Transient close schedules a reconnect (real timer, jittered backoff
  // min 250ms). Wait for the second socket to appear.
  first.onclose?.({ code: 1006 });
  const deadline = Date.now() + 3000;
  while (FakeWebSocket.instances.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 50));
  }
  assert.equal(FakeWebSocket.instances.length, 2, "reconnect created a new socket");

  fakeReact.__unmount();
});
