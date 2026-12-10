#!/usr/bin/env node
"use strict";

/**
 * Atlas npm CLI entry point (self-contained distribution).
 *
 * On first run, extracts the bundled repo archive (app/atlas-repo.tar.gz)
 * into ~/.atlas/install/<version>/, creates a venv, and installs deps.
 * Then forwards all arguments to the original Atlas Python CLI untouched.
 *
 * No GitHub. No clone. No shell string construction.
 */

const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const paths = require("../lib/paths");

const VERSION = require("../package.json").version;

function fail(message, code = 1) {
  console.error(`atlas: ${message}`);
  process.exit(code);
}

async function ensureInstalled() {
  const active = paths.readActive();
  if (active) {
    const root = paths.activeInstallRoot();
    if (root && fs.existsSync(paths.pythonCli(root))) {
      // Interrupted bootstrap repair: an existing-but-broken venv (pip
      // died halfway) must re-bootstrap exactly like a missing one.
      // Existence-only probing bricked retries forever; venvHealthy
      // actually imports the deps (mirrors setup/core.py).
      const install = require("../lib/install");
      if (!(await install.venvHealthy(root))) {
        // Hold the install lock so concurrent first-run/repair
        // invocations cannot race pip into the same broken venv.
        const release = install.acquireLock();
        try {
          if (!(await install.venvHealthy(root))) {
            await install.bootstrapVenv(root);
          }
        } finally {
          release();
        }
      }
      return { root, fresh: false };
    }
  }
  // First run (or a version bump): extract bundled archive + bootstrap venv.
  // runSetup is async — it MUST be awaited or we check for a root that does
  // not exist yet and abort while the install continues in the background.
  await require("../lib/install").runSetup([]);
  const root = paths.activeInstallRoot();
  if (!root) fail("installation failed");
  return { root, fresh: true };
}

function forwardToPython(installRoot, args) {
  const py = paths.venvPython(installRoot);
  const cli = paths.pythonCli(installRoot);

  if (!fs.existsSync(py)) fail(`venv python not found: ${py}`, 1);
  if (!fs.existsSync(cli)) fail(`Atlas CLI not found: ${cli}`, 1);

  const env = Object.assign({}, process.env, {
    ATLAS_DATA_DIR: paths.DATA_DIR,
    ATLAS_ENV_FILE: path.join(paths.DATA_DIR, ".env"),
    // Marks the Python side as npm-installed so it can skip the CLI-shim
    // step (npm already registered `atlas` globally). GitHub installs never
    // set this, so their behaviour is unchanged.
    ATLAS_NPM_INSTALL: "1",
  });

  const child = spawn(py, [cli, ...args], {
    stdio: "inherit",
    cwd: installRoot,
    env,
    shell: false,
    windowsHide: true,
  });
  child.on("error", (err) =>
    fail(`failed to launch Atlas CLI: ${err.message}`, 1),
  );
  child.on("exit", (code, signal) => {
    if (signal) process.kill(process.pid, signal);
    else process.exit(code == null ? 1 : code);
  });
}

async function main() {
  const args = process.argv.slice(2);

  // Only --version is answered by the shim. Help must come from the Python
  // CLI so the full menu (Proxy Lifecycle / Insight / Keys / Dashboard /
  // Misc, fuzzy + cross-platform notes) is what the user sees — but on a
  // fresh install we still bootstrap first, so fall through when not yet
  // installed.
  if (args[0] === "--version" || args[0] === "-v") {
    console.log(VERSION);
    return;
  }

  // --help/-h without a full bootstrap when already installed: answer
  // from Python immediately. On a fresh install there is no Python CLI
  // to ask yet, so fall through to ensureInstalled() below.
  if ((args[0] === "--help" || args[0] === "-h" || args[0] === "help") && paths.readActive()) {
    const root = paths.activeInstallRoot();
    if (root && fs.existsSync(paths.pythonCli(root)) && fs.existsSync(paths.venvPython(root))) {
      forwardToPython(root, args);
      return;
    }
  }

  // npm-managed lifecycle intercepted before forwarding.
  if (args[0] === "uninstall") {
    await require("../lib/uninstall").runUninstall(args.slice(1));
    return;
  }
  if (args[0] === "update") {
    await require("../lib/update").runUpdate(args.slice(1));
    return;
  }

  // Everything else (install, start, stop, status, dashboard, ...) forwards
  // to the original Python CLI. First run auto-extracts.
  const { root, fresh } = await ensureInstalled();

  // Fresh npm install with no arguments: continue into the setup wizard.
  // Already installed: no arguments means the full CLI help menu, which the
  // Python CLI prints itself.
  const forwarded = fresh && args.length === 0 ? ["install"] : args;
  forwardToPython(root, forwarded);
}

main().catch((err) => fail(err && err.message ? err.message : String(err)));