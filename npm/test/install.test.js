"use strict";
/**
 * Unit tests for the npm installer layer.
 * Run: npm --prefix npm test   (also gated in CI + release)
 *
 * Covers the brick-forever regression: venvHealthy must probe by
 * IMPORTING deps (specific -c payload), not by interpreter existence —
 * an interrupted pip install left a venv python behind and every retry
 * then considered the half-built tree healthy. The fake python asserts
 * it received the deps-import payload, so an existence-only probe (or a
 * wrong-payload probe) fails these tests.
 */
const { test } = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("crypto");
const fs = require("fs");
const os = require("os");
const path = require("path");

const paths = require("../lib/paths");
const install = require("../lib/install");
const PROBE = "import fastapi, uvicorn, httpx, orjson";

function fakeInstallRoot({ mode }) {
  // mode: "healthy" | "broken" | "wrongpayload-ok"
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-npm-test-"));
  const py = paths.venvPython(root);
  fs.mkdirSync(path.dirname(py), { recursive: true });
  let script;
  if (mode === "healthy") {
    script = `#!/bin/sh\ncase "$*" in *"fastapi"*) exit 0;; *) exit 1;; esac\n`;
  } else if (mode === "broken") {
    script = '#!/bin/sh\nexit 1\n';
  } else {
    // Answers ANY invocation → would pass an existence-only check.
    script = '#!/bin/sh\nexit 0\n';
  }
  fs.writeFileSync(py, script, { mode: 0o755 });
  return root;
}

test("venvHealthy: missing venv python is unhealthy", async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-npm-test-"));
  assert.equal(await install.venvHealthy(root), false);
});

test("venvHealthy: deps-import probe passes only for the real payload", async (t) => {
  if (process.platform === "win32") return t.skip("posix fake python");
  assert.equal(await install.venvHealthy(fakeInstallRoot({ mode: "healthy" })), true);
});

test("venvHealthy: broken deps unhealthy despite python existing (brick regression)", async (t) => {
  if (process.platform === "win32") return t.skip("posix fake python");
  const root = fakeInstallRoot({ mode: "broken" });
  assert.ok(fs.existsSync(paths.venvPython(root)));
  assert.equal(await install.venvHealthy(root), false);
});

test("verifyBundledArchive: mismatch against manifest throws, match returns digest", () => {
  const buf = Buffer.from("atlas payload");
  const sha = crypto.createHash("sha256").update(buf).digest("hex");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "atlas-npm-manifest-"));
  const good = path.join(dir, "good.sha256");
  const bad = path.join(dir, "bad.sha256");
  fs.writeFileSync(good, `${sha}  atlas-repo.tar.gz\n`);
  fs.writeFileSync(bad, `${"0".repeat(64)}  atlas-repo.tar.gz\n`);
  // Match: returns the digest.
  assert.equal(install.verifyBundledArchive(buf, good), sha);
  // Mismatch: refuses (the corrupted-download guard).
  assert.throws(() => install.verifyBundledArchive(buf, bad), /checksum mismatch/);
  // Tampered buffer against the good manifest also refuses.
  assert.throws(
    () => install.verifyBundledArchive(Buffer.from("atlas payload!"), good),
    /checksum mismatch/,
  );
});

test("paths.venvPython is platform-shaped", () => {
  const p = paths.venvPython("/x/install/1.0");
  if (process.platform === "win32") {
    assert.match(p, /Scripts[\\/]python\.exe$/);
  } else {
    assert.match(p, /bin\/python$/);
  }
});

test("findPythonAsync resolves a >=3.10 interpreter", async () => {
  const py = await install.findPythonAsync();
  assert.ok(py, "expected a python3.10+ on PATH in the test env");
  assert.ok(fs.existsSync(py));
});

test("probe payload is the deps import (guards existence-only regression)", () => {
  // The brick regression returns if venvHealthy degrades to an
  // existence check. Pin the payload string the probe must send.
  const src = fs.readFileSync(path.join(__dirname, "..", "lib", "install.js"), "utf8");
  assert.ok(src.includes(PROBE), "venvHealthy must send the deps-import probe");
});
