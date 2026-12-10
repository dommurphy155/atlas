"use strict";

/**
 * Phase 5 — uninstall.
 *
 * Distinguishes:
 *   - removing the npm package (user runs `npm uninstall -g atlas-proxy`)
 *   - removing Atlas application data (~/.atlas, keys, DB, logs)
 *
 * Requires explicit confirmation before deleting user data.
 */

const fs = require("fs");
const path = require("path");
const readline = require("readline");
const paths = require("./paths");
const { runCapture } = require("./install");

function confirm(question) {
  return new Promise((resolve) => {
    const rl = readline.createInterface({
      input: process.stdin,
      output: process.stdout,
    });
    rl.question(question, (answer) => {
      rl.close();
      resolve(/^y(es)?$/i.test(answer.trim()));
    });
  });
}

async function runUninstall(args = []) {
  // Honour the Python CLI's --dry-run (previously ignored here: the shim
  // prompted and deleted even with --dry-run). Unknown flags fail loudly.
  const unknown = args.filter((a) => a !== "--dry-run" && a !== "--yes" && a !== "-y");
  if (unknown.length) {
    console.error(
      `atlas uninstall: unknown option(s): ${unknown.join(" ")} (supported: --dry-run, --yes)`,
    );
    process.exit(2);
  }
  const dryRun = args.includes("--dry-run");
  const forceYes = args.includes("--yes") || args.includes("-y");

  const active = paths.readActive();
  const installRoot = active
    ? path.join(paths.INSTALL_DIR, active.version)
    : null;

  console.log("atlas uninstall: this removes Atlas application data.");
  console.log(`  install dir: ${paths.INSTALL_DIR}`);
  console.log(
    `  data dir:    ${paths.DATA_DIR}  (keys, .env, dashboard DB, logs)`,
  );
  if (!installRoot) {
    console.log(
      "atlas uninstall: no active installation found; nothing to do.",
    );
    return;
  }
  if (dryRun) {
    console.log("atlas uninstall: --dry-run, nothing will be deleted.");
    console.log(`  would remove: ${paths.ATLAS_HOME}`);
    return;
  }

  // Best-effort stop via existing CLI. Never throws.
  const py = paths.venvPython(installRoot);
  const cli = paths.pythonCli(installRoot);
  if (fs.existsSync(py) && fs.existsSync(cli)) {
    console.log("atlas uninstall: stopping proxy (best effort)...");
    await runCapture(py, [cli, "stop"], 30000, { cwd: installRoot });
  }

  const yes = forceYes
    ? true
    : await confirm('  Type "yes" to delete all Atlas data: ');
  if (!yes) {
    console.log("atlas uninstall: cancelled; data preserved.");
    return;
  }

  // Hold the install lock while deleting so a concurrent install cannot
  // resurrect files under a deleting ~/.atlas.
  const { acquireLock } = require("./install");
  const releaseLock = acquireLock();
  try {
    fs.rmSync(paths.ATLAS_HOME, { recursive: true, force: true });
  } catch (err) {
    console.error(
      `atlas uninstall: failed to remove ${paths.ATLAS_HOME}: ${err.message}`,
    );
    releaseLock();
    process.exit(1);
  }
  releaseLock();

  console.log("atlas uninstall: removed ~/.atlas");
  console.log(
    "atlas uninstall: run `npm uninstall -g atlas-proxy` to remove the npm shim.",
  );
}

module.exports = { runUninstall };
