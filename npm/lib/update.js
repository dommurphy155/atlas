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

async function runUpdate(args = []) {
  const release = require("../package.json").version;
  const active = paths.readActive();

  if (active && active.version === release) {
    console.log(`atlas update: already at ${release}`);
    return;
  }

  const releaseLock = acquireLock();
  try {
    console.log(
      `atlas update: ${active ? active.version : "none"} -> ${release}`,
    );
    const installRoot = path.join(paths.INSTALL_DIR, release);
    if (fs.existsSync(installRoot))
      throw new Error(`install dir already exists: ${installRoot}`);

    const sha256 = await extractBundled(installRoot);
    await bootstrapVenv(installRoot);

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