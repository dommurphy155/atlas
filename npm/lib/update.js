"use strict";

/**
 * Update / rollback.
 *
 * The npm package ships its own source archive, so "update" means: install the
 * version bundled in THIS package alongside any existing one, bootstrap its
 * venv, verify the CLI runs, then atomically flip the active-version pointer.
 * Never overwrites the active install in place. Never starts services.
 */

const fs = require("fs");
const path = require("path");
const { spawn } = require("child_process");
const paths = require("./paths");
const { extractBundled, bootstrapVenv } = require("./install");

function acquireLock() {
  fs.mkdirSync(paths.ATLAS_HOME, { recursive: true });
  try {
    fs.writeFileSync(paths.LOCK_FILE, `${process.pid}.${Date.now()}`, {
      encoding: "utf8",
      flag: "wx",
      mode: 0o600,
    });
  } catch (err) {
    if (err.code !== "EEXIST") throw err;
    // Reclaim a lock whose owner is gone; a crashed run must not brick us.
    let stale = false;
    try {
      const pid = parseInt(
        fs.readFileSync(paths.LOCK_FILE, "utf8").trim().split(".")[0],
        10,
      );
      if (Number.isFinite(pid) && pid > 0) {
        try {
          process.kill(pid, 0);
        } catch (e) {
          stale = e.code === "ESRCH";
        }
      } else {
        stale = Date.now() - fs.statSync(paths.LOCK_FILE).mtimeMs > 900000;
      }
    } catch (_) {
      stale = false;
    }
    if (!stale)
      throw new Error(
        `another atlas operation is in progress (lock: ${paths.LOCK_FILE})`,
      );
    try {
      fs.unlinkSync(paths.LOCK_FILE);
    } catch (_) {}
    return acquireLock();
  }
  return () => {
    try {
      fs.unlinkSync(paths.LOCK_FILE);
    } catch (_) {}
  };
}

/** Resolve true when `py cli --version` exits 0. */
function cliWorks(installRoot) {
  const py = paths.venvPython(installRoot);
  const cli = paths.pythonCli(installRoot);
  return new Promise((resolve) => {
    const child = spawn(py, [cli, "--version"], {
      stdio: "ignore",
      cwd: installRoot,
      shell: false,
      windowsHide: true,
    });
    child.on("error", () => resolve(false));
    child.on("close", (code) => resolve(code === 0));
  });
}

async function runRollback() {
  const active = paths.readActive();
  if (!active) throw new Error("no active installation to roll back");
  const previous = active.previous;
  if (!previous) throw new Error(`no previous version recorded (active: ${active.version})`);
  const prevRoot = path.join(paths.INSTALL_DIR, previous);
  if (!fs.existsSync(paths.pythonCli(prevRoot))) {
    throw new Error(`previous version ${previous} not found at ${prevRoot}`);
  }
  if (!(await cliWorks(prevRoot))) {
    throw new Error(`previous version ${previous} failed its version check; aborting rollback`);
  }
  paths.writeActive({
    version: previous,
    sha256: active.sha256 || "",
    installedAt: new Date().toISOString(),
    previous: active.version,
  });
  console.log(`atlas update: rolled back to ${previous}`);
  console.log("atlas update: run `atlas restart` to activate.");
}

async function runUpdate(args = []) {
  const release = require("../package.json").version;

  // Flag handling: --rollback flips back to the recorded previous
  // version; anything else is rejected loudly instead of silently ignored.
  const unknown = args.filter((a) => a !== "--rollback" && a !== "--check");
  if (unknown.length) {
    throw new Error(`unknown update option(s): ${unknown.join(" ")} (supported: --rollback, --check)`);
  }
  if (args.includes("--rollback")) {
    const lock = acquireLock();
    try {
      await runRollback();
    } finally {
      lock();
    }
    return;
  }

  const active = paths.readActive();

  if (active && active.version === release) {
    // Same-version interrupted install: repair the venv instead of
    // no-op claiming success (the documented repair entry point).
    const installRoot = path.join(paths.INSTALL_DIR, release);
    const { venvHealthy, bootstrapVenv } = require("./install");
    if (fs.existsSync(installRoot) && !(await venvHealthy(installRoot))) {
      const repairLock = acquireLock();
      try {
        console.log(`atlas update: repairing broken venv at ${installRoot}`);
        await bootstrapVenv(installRoot);
        if (!(await cliWorks(installRoot)))
          throw new Error("repaired version failed its version check");
        console.log(`atlas update: repaired ${release}`);
      } finally {
        repairLock();
      }
    } else {
      console.log(`atlas update: already at ${release}`);
    }
    return;
  }
  if (args.includes("--check")) {
    console.log(`atlas update: ${release} available (active: ${active ? active.version : "none"})`);
    return;
  }

  const releaseLock = acquireLock();
  try {
    console.log(
      `atlas update: ${active ? active.version : "none"} -> ${release}`,
    );
    const installRoot = path.join(paths.INSTALL_DIR, release);
    let sha256;
    if (fs.existsSync(installRoot)) {
      // Partial install from an interrupted earlier attempt: repair its
      // venv instead of bricking every retry with "already exists".
      // Health = deps import, not merely an interpreter file existing.
      console.log(`atlas update: repairing partial install at ${installRoot}`);
      sha256 = active && active.sha256 ? active.sha256 : "";
      const { venvHealthy } = require("./install");
      if (!(await venvHealthy(installRoot))) {
        await bootstrapVenv(installRoot);
      }
    } else {
      sha256 = await extractBundled(installRoot);
      await bootstrapVenv(installRoot);
    }

    if (!(await cliWorks(installRoot)))
      throw new Error("new version failed its version check; aborting update");

    paths.writeActive({
      version: release,
      sha256,
      installedAt: new Date().toISOString(),
      previous: active ? active.version : null,
    });

    console.log(`atlas update: now at ${release}`);
    if (active)
      console.log(
        `atlas update: previous version kept at ${path.join(paths.INSTALL_DIR, active.version)}`,
      );
    console.log("atlas update: run `atlas restart` to activate.");
  } catch (err) {
    console.error(`atlas update: ${err.message}`);
    if (process.env.ATLAS_DEBUG) console.error(err.stack);
    throw err;
  } finally {
    releaseLock();
  }
}

module.exports = { runUpdate };