// Lane I QA: Config nested [object Object], docs route, cache bounds,
// overview/harness stale-while-revalidate windows.
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

globalThis.window = { location: { pathname: "/" } };
globalThis.document = { cookie: "atlas_csrf=test-token" };
globalThis.location = { pathname: "/", reload() {} };
globalThis.sessionStorage = { setItem() {}, getItem: () => null };

let now = 1_000_000;
Date.now = () => now;

function bundle(entry) {
  const out = join(mkdtempSync(join(tmpdir(), "atlas-lane-i-")), "out.mjs");
  execFileSync(
    join(process.cwd(), "node_modules", ".bin", "esbuild"),
    [join(process.cwd(), entry), "--bundle", "--format=esm",
     "--outfile=" + out],
    { stdio: "pipe" },
  );
  return import(pathToFileURL(out).href);
}

const { flattenResolved, formatResolvedValue } =
  await bundle("src/lib/resolvedConfig.ts");
const { api, invalidateApiCache, apiCacheSize, API_CACHE_MAX_ENTRIES } =
  await bundle("src/lib/api.ts");

test("resolved local nested object flattens, never [object Object]", () => {
  const rows = flattenResolved({
    provider: "local",
    requires_key: false,
    local: {
      active_source: "custom",
      custom: { base_url: "http://127.0.0.1:1234", model: "m",
                has_api_key: true },
      managed: { base_url: "", model: "", has_api_key: false },
      env_overrides: { active: false, vars: {}, warning: "" },
    },
  }, { local: "Local models" });
  const text = rows.map((r) => `${r.label}=${r.value}`).join("\n");
  assert.ok(!text.includes("[object Object]"), text);
  assert.ok(text.includes("Local models · custom · base url=http://127.0.0.1:1234"));
  assert.ok(text.includes("Local models · active source=custom"));
  assert.ok(text.includes("requires key=no"));
  assert.ok(text.includes("Local models · managed · model=—"));
  assert.equal(formatResolvedValue([1, true, "x"]), "1, yes, x");
  assert.equal(formatResolvedValue(null), "—");
});

test("docs links are the in-dashboard route, no personal tunnel", () => {
  for (const f of ["src/components/Sidebar.tsx", "src/pages/Overview.tsx"]) {
    const src = readFileSync(join(process.cwd(), f), "utf8");
    assert.ok(!src.includes("ngrok-free.dev"), f);
    assert.ok(!/DOCS_URL\s*=\s*"https?:/.test(src), f);
  }
  const sidebar = readFileSync(
    join(process.cwd(), "src/components/Sidebar.tsx"), "utf8");
  assert.ok(sidebar.includes('DOCS_URL = "#/docs"'));
});

let calls = [];
globalThis.fetch = async (url) => {
  calls.push(url);
  return {
    ok: true, status: 200, statusText: "",
    headers: { get: (n) =>
      n.toLowerCase() === "content-type" ? "application/json" : null },
    text: async () => JSON.stringify({ ok: true, sessions: [] }),
  };
};
const tick = () => new Promise((r) => setTimeout(r, 0));

test("api cache is hard-bounded across many session details", async () => {
  invalidateApiCache();
  calls = [];
  for (let i = 0; i < API_CACHE_MAX_ENTRIES + 40; i++)
    await api.chatSession(`s${i}`);
  assert.ok(apiCacheSize() <= API_CACHE_MAX_ENTRIES,
            `size ${apiCacheSize()}`);
});

test("overview serves stale past the old 4s window instead of skeleton", async () => {
  invalidateApiCache();
  calls = [];
  await api.overview();
  assert.equal(calls.length, 1);
  now += 30_000; // remount half a minute later: stale paint + revalidate
  await api.overview();
  await tick(); await tick();
  assert.equal(calls.length, 2); // background revalidation happened
});

test("harness shallow detection caches; deep always fetches", async () => {
  invalidateApiCache();
  calls = [];
  await api.harnesses(false);
  await api.harnesses(false);
  assert.equal(calls.length, 1);
  now += 20_000; // stale window: instant stale + background refresh
  await api.harnesses(false);
  await tick(); await tick();
  assert.equal(calls.length, 2);
  await api.harnesses(true);
  await api.harnesses(true);
  assert.equal(calls.length, 4); // deep is never cache-served
});
