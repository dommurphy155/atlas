"use strict";

/**
 * Self-contained install: extract bundled repo archive, create venv, pip install.
 * No network. No GitHub. No git required.
 */

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { spawn } = require("child_process");
const paths = require("./paths");

const BUNDLED_ARCHIVE = path.join(__dirname, "..", "app", "atlas-repo.tar.gz");
const BUNDLED_SHA256 = path.join(__dirname, "..", "app", "atlas-repo.sha256");
const ASSETS_DIR = path.join(__dirname, "..", "assets");

function runCapture(cmd, args, timeoutMs = 600000, opts = {}) {
  return new Promise((resolve) => {
    const child = spawn(cmd, args, {
      encoding: "utf8",
      timeout: timeoutMs,
      shell: false,
      windowsHide: true,
      ...opts,
    });
    let stdout = "",
      stderr = "";
    child.stdout &&
      child.stdout.on("data", (d) => {
        stdout += d;
      });
    child.stderr &&
      child.stderr.on("data", (d) => {
        stderr += d;
      });
    child.on("error", (err) =>
      resolve({ code: -1, stdout, stderr: stderr + err.message }),
    );
    child.on("close", (code) => resolve({ code, stdout, stderr }));
  });
}

function acquireLock() {
  fs.mkdirSync(paths.ATLAS_HOME, { recursive: true });
  try {
    fs.writeFileSync(paths.LOCK_FILE, `${process.pid}.${Date.now()}`, {
      encoding: "utf8",
      flag: "wx",
      mode: 0o600,
    });
  } catch (err) {
    if (err.code === "EEXIST") {
      // Reclaim a lock left by a process that died without releasing it.
      // A crashed install must not brick every future invocation.
      const stale = isStaleLock();
      if (stale) {
        try {
          fs.unlinkSync(paths.LOCK_FILE);
        } catch (_) {}
        return acquireLock();
      }
      throw new Error(
        `another atlas operation is in progress (lock: ${paths.LOCK_FILE})`,
      );
    }
    throw err;
  }
  return () => {
    try {
      fs.unlinkSync(paths.LOCK_FILE);
    } catch (_) {}
  };
}

/** True when the lock exists but its owning process is gone (or it is old). */
function isStaleLock() {
  try {
    const raw = fs.readFileSync(paths.LOCK_FILE, "utf8").trim();
    const pid = parseInt(raw.split(".")[0], 10);
    if (Number.isFinite(pid) && pid > 0) {
      try {
        process.kill(pid, 0); // throws ESRCH when the process is gone
        return false;
      } catch (e) {
        if (e.code === "ESRCH") return true;
        if (e.code === "EPERM") return false; // alive, owned by another user
      }
    }
    // Unparseable: fall back to age.
    const ageMs = Date.now() - fs.statSync(paths.LOCK_FILE).mtimeMs;
    return ageMs > 15 * 60 * 1000;
  } catch (_) {
    return false;
  }
}

async function findPythonAsync() {
  const candidates =
    process.platform === "win32"
      ? ["python", "python3", "py"]
      : ["python3", "python"];
  for (const name of candidates) {
    const r = await runCapture(
      name,
      [
        "-c",
        'import sys; print("OK" if sys.version_info >= (3,10) else "OLD"); print(sys.executable)',
      ],
      10000,
    ).catch(() => null);
    if (r && r.code === 0) {
      const lines = String(r.stdout || "")
        .trim()
        .split(/\r?\n/);
      if (lines[0] === "OK" && lines[1]) return lines[1].trim();
    }
  }
  return null;
}

/** Verify the bundled archive against the shipped SHA-256 manifest.
 *  `manifestPath` is injectable for tests; production uses the shipped one. */
function verifyBundledArchive(buf, manifestPath = BUNDLED_SHA256) {
  const sha256 = crypto.createHash("sha256").update(buf).digest("hex");
  if (fs.existsSync(manifestPath)) {
    const expected = fs.readFileSync(manifestPath, "utf8").trim().split(/\s+/)[0];
    if (expected && expected !== sha256) {
      throw new Error(
        `bundled archive checksum mismatch (expected ${expected.slice(0, 12)}…, got ${sha256.slice(0, 12)}…) — refusing to extract`,
      );
    }
  }
  return sha256;
}

async function extractBundled(installRoot) {
  if (!fs.existsSync(BUNDLED_ARCHIVE)) {
    throw new Error(`bundled archive missing: ${BUNDLED_ARCHIVE}`);
  }
  const buf = fs.readFileSync(BUNDLED_ARCHIVE);
  const sha256 = verifyBundledArchive(buf);
  const tmp = path.join(paths.ATLAS_HOME, "downloads");
  fs.mkdirSync(tmp, { recursive: true });
  const extractDir = path.join(tmp, `extract-${process.pid}`);
  fs.rmSync(extractDir, { recursive: true, force: true });
  fs.mkdirSync(extractDir, { recursive: true });
  try {
    const tar = await runCapture(
      "tar",
      ["-xzf", BUNDLED_ARCHIVE, "-C", extractDir],
      120000,
    );
    if (tar.code !== 0) throw new Error(`tar extraction failed: ${tar.stderr}`);
    try {
      fs.chmodSync(extractDir, 0o755);
    } catch (_) {}

    // Archive has atlas/ prefix from git archive.
    const entries = fs.readdirSync(extractDir);
    const root =
      entries.length === 1 ? path.join(extractDir, entries[0]) : extractDir;
    fs.mkdirSync(path.dirname(installRoot), { recursive: true });
    fs.renameSync(root, installRoot);
    return sha256;
  } finally {
    // Never leak the staging dir: a failed extract previously left
    // extract-<pid> behind and could confuse the next run.
    try {
      fs.rmSync(extractDir, { recursive: true, force: true });
    } catch (_) {}
  }
}

async function bootstrapVenv(installRoot) {
  const python = await findPythonAsync();
  if (!python)
    throw new Error("Python 3.10+ not found. Install Python and re-run.");
  const venvDir = path.join(installRoot, ".venv");
  const venv = await runCapture(python, ["-m", "venv", venvDir], 180000);
  if (venv.code !== 0) throw new Error(`venv creation failed: ${venv.stderr}`);
  const venvPy = paths.venvPython(installRoot);
  await runCapture(
    venvPy,
    ["-m", "pip", "install", "--quiet", "--upgrade", "pip"],
    180000,
  );
  const req = path.join(installRoot, "requirements.txt");
  const tuiReq = path.join(installRoot, "requirements-tui.txt");
  const pip = await runCapture(
    venvPy,
    ["-m", "pip", "install", "--quiet", "--no-input", "-r", req, "-r", tuiReq],
    600000,
  );
  if (pip.code !== 0) throw new Error(`pip install failed: ${pip.stderr}`);
}

/**
 * True only when the venv exists AND its dependencies actually import.
 *
 * The old recovery check tested interpreter existence alone: an
 * interrupted `pip install` left a venv python behind and every retry
 * then considered the install healthy — half-built forever, fixed only
 * by manual deletion. This probes (like setup/core.py's
 * deps_importable) whether the runtime deps import; false means
 * "re-bootstrap", whatever the venv state. Cheap (~100ms) and only run
 * on ensure/repair paths, never per-invocation hot path beyond the
 * shim's existing existence checks.
 */
async function venvHealthy(installRoot) {
  const py = paths.venvPython(installRoot);
  if (!fs.existsSync(py)) return false;
  const probe = await runCapture(
    py,
    ["-c", "import fastapi, uvicorn, httpx, orjson, textual"],
    30000,
    { cwd: installRoot },
  );
  return probe.code === 0;
}

/**
 * Seed bundled assets into the data directory.
 *
 * The GitHub install keeps data/proxy_data/prompt_override.txt in the repo,
 * but prebuild excludes data/ from the npm archive (it holds keys and runtime
 * state). The system prompt therefore ships in assets/ and is copied into the
 * npm data dir on install. Never overwrites — a user-edited prompt survives
 * upgrades.
 */
function seedAssets() {
  if (!fs.existsSync(ASSETS_DIR)) return [];
  const seeded = [];
  for (const name of fs.readdirSync(ASSETS_DIR)) {
    const src = path.join(ASSETS_DIR, name);
    if (!fs.statSync(src).isFile()) continue;
    const dst = path.join(paths.DATA_DIR, "proxy_data", name);
    if (fs.existsSync(dst)) continue;
    fs.mkdirSync(path.dirname(dst), { recursive: true });
    fs.copyFileSync(src, dst);
    seeded.push(name);
  }
  return seeded;
}

async function runSetup(args = []) {
  const release = require("../package.json").version;
  const releaseLock = acquireLock();
  try {
    console.log(`atlas: installing Atlas ${release} (bundled)`);
    const installRoot = path.join(paths.INSTALL_DIR, release);
    if (fs.existsSync(installRoot)) {
      // Already extracted; repair unless the venv genuinely works.
      // (Existence-only probing bricked retries after interrupted pip.)
      if (!(await venvHealthy(installRoot))) await bootstrapVenv(installRoot);
    } else {
      const sha256 = await extractBundled(installRoot);
      await bootstrapVenv(installRoot);
      paths.writeActive({
        version: release,
        sha256,
        installedAt: new Date().toISOString(),
      });
    }
    // Covers the "already extracted but never activated" case too.
    if (!paths.readActive()) {
      paths.writeActive({
        version: release,
        installedAt: new Date().toISOString(),
      });
    }
    paths.ensureDataDir();
    const seeded = seedAssets();
    console.log(`atlas: installed at ${installRoot}`);
    if (seeded.length)
      console.log(`atlas: seeded ${seeded.join(", ")} into ${paths.DATA_DIR}`);
    return installRoot;
  } catch (err) {
    console.error(`atlas: ${err.message}`);
    if (process.env.ATLAS_DEBUG) console.error(err.stack);
    // Throw, never process.exit: callers await us and the finally block
    // below must run so the lock is released.
    throw err;
  } finally {
    releaseLock();
  }
}

module.exports = {
  runSetup,
  runCapture,
  findPythonAsync,
  extractBundled,
  bootstrapVenv,
  venvHealthy,
  seedAssets,
  verifyBundledArchive,
  acquireLock,
};
