// SWR/ETag client cache (lib/api.ts): dedupe, fresh hits, stale-while-
// revalidate with If-None-Match, etag-only auth reads, mutation
// invalidation, refresh bypass, clone isolation.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

globalThis.window = { location: { pathname: "/" } };
globalThis.document = { cookie: "atlas_csrf=test-token" };
globalThis.location = { pathname: "/", reload() {} };
globalThis.sessionStorage = { setItem() {}, getItem: () => null };

let now = 1_000_000;
Date.now = () => now;

const out = join(mkdtempSync(join(tmpdir(), "atlas-cache-test-")), "api.mjs");
execFileSync(
  join(process.cwd(), "node_modules", ".bin", "esbuild"),
  [join(process.cwd(), "src/lib/api.ts"), "--bundle", "--format=esm",
   "--outfile=" + out],
  { stdio: "pipe" },
);
const { api, invalidateApiCache } = await import(pathToFileURL(out).href);

let calls = [];
let handler = null;
globalThis.fetch = async (url, opts = {}) => {
  calls.push({ url, opts });
  return handler(url, opts);
};

function jsonRes(body, { status = 200, etag = null } = {}) {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: "",
    headers: {
      get: (name) =>
        name.toLowerCase() === "etag" ? etag
        : name.toLowerCase() === "content-type" ? "application/json"
        : null,
    },
    text: async () => (body === undefined ? "" : JSON.stringify(body)),
  };
}

function reset(h) {
  calls = [];
  handler = h;
  invalidateApiCache();
  now = 1_000_000;
}
const tick = () => new Promise((r) => setTimeout(r, 0));

test("concurrent identical GETs dedupe; fresh TTL hit skips network", async () => {
  reset(async () => jsonRes({ providers: ["a"] }, { etag: "\"p1\"" }));
  const [a, b] = await Promise.all([api.modelProviders(), api.modelProviders()]);
  assert.deepEqual(a, { providers: ["a"] });
  assert.deepEqual(b, { providers: ["a"] });
  assert.equal(calls.length, 1);
  now += 5_000; // inside 15s TTL
  await api.modelProviders();
  assert.equal(calls.length, 1);
});

test("stale overview serves instantly, revalidates with ETag, next read is new", async () => {
  let version = 1;
  reset(async (url, opts) => {
    if (opts.headers?.["if-none-match"] === "\"ov2\"")
      return jsonRes(undefined, { status: 304, etag: "\"ov2\"" });
    return jsonRes({ v: version }, { etag: "\"ov" + version + "\"" });
  });
  assert.deepEqual(await api.overview(), { v: 1 });
  version = 2;
  now += 2_500; // past 2s TTL, inside stale window
  assert.deepEqual(await api.overview(), { v: 1 }); // stale, no wait
  await tick(); await tick(); // background revalidation lands
  assert.equal(calls.length, 2);
  assert.equal(calls[1].opts.headers["if-none-match"], "\"ov1\"");
  assert.deepEqual(await api.overview(), { v: 2 });
  assert.equal(calls.length, 2); // fresh again
});

test("auth me is etag-only: always revalidates, 304 reuses cached body", async () => {
  reset(async (url, opts) => {
    if (opts.headers?.["if-none-match"] === "\"me1\"")
      return jsonRes(undefined, { status: 304, etag: "\"me1\"" });
    return jsonRes({ username: "admin", csrf_token: "t" }, { etag: "\"me1\"" });
  });
  assert.equal((await api.me()).username, "admin");
  now += 100; // well inside any TTL — still must revalidate
  assert.equal((await api.me()).username, "admin");
  assert.equal(calls.length, 2);
  assert.equal(calls[1].opts.headers["if-none-match"], "\"me1\"");
});

test("model switch mutation invalidates providers + overview", async () => {
  reset(async (url, opts) => {
    if ((opts.method || "GET") !== "GET") return jsonRes({ ok: true });
    return jsonRes({ providers: [] }, { etag: "\"p1\"" });
  });
  await api.modelProviders();
  await api.modelProviders();
  assert.equal(calls.length, 1);
  await api.switchModel("openrouter", "m", "");
  await api.modelProviders();
  assert.equal(calls.length, 3); // POST + refetch, no stale serve
});

test("catalogue refresh=true bypasses cache; plain catalogue caches", async () => {
  reset(async () => jsonRes({ models: [] }, { etag: "\"c1\"" }));
  await api.catalogue("openrouter", false, true);
  await api.catalogue("openrouter", false, true);
  assert.equal(calls.length, 1);
  await api.catalogue("openrouter", true, true);
  assert.equal(calls.length, 2);
});

test("returned copies are clones: caller mutation cannot poison cache", async () => {
  reset(async () => jsonRes({ providers: ["a"] }, { etag: "\"p1\"" }));
  const first = await api.modelProviders();
  first.providers.push("poison");
  const second = await api.modelProviders();
  assert.deepEqual(second, { providers: ["a"] });
});

test("transient failure past stale window serves last good copy", async () => {
  let fail = false;
  reset(async () => {
    if (fail) throw new TypeError("network down");
    return jsonRes({ v: 1 }, { etag: "\"ov1\"" });
  });
  assert.deepEqual(await api.overview(), { v: 1 });
  fail = true;
  now += 60_000; // past ttl+stale: foreground revalidation fails
  assert.deepEqual(await api.overview(), { v: 1 });
});
