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
    if (root && fs.existsSync(paths.pythonCli(root))) return root;
  }
  // First run (or a version bump): extract bundled archive + bootstrap venv.
  // runSetup is async — it MUST be awaited or we check for a root that does
  // not exist yet and abort while the install continues in the background.
  await require("../lib/install").runSetup([]);
  const root = paths.activeInstallRoot();
  if (!root) fail("installation failed");
  return root;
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

function usage() {
  console.log(
    [
      `atlas ${VERSION}`,
      "",
      "Usage: atlas <command>",
      "",
      "  install              Extract bundled Atlas + create venv",
      "  update               Install the bundled version, keep the old one",
      "  start|stop|restart|status",
      "  dashboard <cmd>      start|stop|restart|status|setup-token|change-password|change-port",
      "  import-key           Append a single API key",
      "  import-key-file      Append keys from a file",
      "  uninstall            Remove Atlas data (~/.atlas)",
      "",
    ].join("\n"),
  );
}

async function main() {
  const args = process.argv.slice(2);

  // Answer from the shim itself — never triggers an install.
  if (args[0] === "--version" || args[0] === "-v") {
    console.log(VERSION);
    return;
  }
  if (args[0] === "-h" || args[0] === "--help" || args[0] === "help") {
    usage();
    return;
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
  const root = await ensureInstalled();

  // Bare `atlas` on a fresh npm install must land in the setup wizard, not
  // the help menu — npm already did the extraction, so continue into install.
  const forwarded = args.length === 0 ? ["install"] : args;
  forwardToPython(root, forwarded);
}

main().catch((err) => fail(err && err.message ? err.message : String(err)));