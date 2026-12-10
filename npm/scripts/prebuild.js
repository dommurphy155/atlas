"use strict";

/**
 * Prebuild: archive the Atlas repo (excluding npm/, data, .venv, secrets)
 * into npm/app/atlas-repo.tar.gz. The npm package bundles this archive.
 * At install time, bin/atlas.js extracts it to ~/.atlas/install/<version>/.
 *
 * Run automatically via package.json "prepack"/"prepublishOnly".
 * Node built-ins only.
 */

const fs = require("fs");
const path = require("path");
const { spawnSync } = require("child_process");

const REPO = path.resolve(__dirname, "..", "..");
const OUT_DIR = path.join(__dirname, "..", "app");
const OUT = path.join(OUT_DIR, "atlas-repo.tar.gz");

const EXCLUDES = [
  "npm",
  ".git",
  ".venv",
  "data",
  ".env",
  ".env.*",
  "*.bak",
  "*.bak2",
  "__pycache__",
  "*.pyc",
  ".pytest_cache",
  ".cache",
  "artifacts",
  "*.log",
  "*.pid",
  "node_modules",
  ".freebuff",
  "cli_harness_plan",
  "dashboard/chat-workspace/plan",
];

function run(cmd, args, opts = {}) {
  const r = spawnSync(cmd, args, { encoding: "utf8", ...opts });
  if (r.status !== 0) {
    throw new Error(`${cmd} failed (${r.status}): ${r.stderr || r.stdout}`);
  }
  return r.stdout;
}

function buildFrontend() {
  const web = path.join(REPO, "dashboard", "web");
  const distIndex = path.join(web, "dist", "index.html");
  if (fs.existsSync(distIndex)) return; // already built (CI/dev checkout)
  const { spawnSync: sp } = require("child_process");
  const npmCmd = process.platform === "win32" ? "npm.cmd" : "npm";
  // Fresh-checkout insurance: never ship a tarball whose dashboard 404s.
  const inst = sp(npmCmd, ["install"], { cwd: web, stdio: "inherit" });
  if (inst.status !== 0) throw new Error("dashboard/web npm install failed; refusing to pack without a frontend");
  const built = sp(npmCmd, ["run", "build"], { cwd: web, stdio: "inherit" });
  if (built.status !== 0 || !fs.existsSync(distIndex)) {
    throw new Error("dashboard/web build failed or dist/index.html missing; refusing to pack");
  }
  console.log("prebuild: dashboard frontend built");
}

function main() {
  buildFrontend();
  fs.mkdirSync(OUT_DIR, { recursive: true });
  if (fs.existsSync(OUT)) fs.unlinkSync(OUT);

  // Use git archive for a clean, reproducible tarball of tracked files only.
  // Falls back to tar with excludes if git is unavailable.
  let made = false;
  try {
    run("git", ["-C", REPO, "rev-parse", "--git-dir"]);
    // Archive HEAD, then we will note that npm/ is excluded via pathspec.
    const tar = spawnSync(
      "git",
      [
        "-C",
        REPO,
        "archive",
        "--format=tar.gz",
        "--prefix=atlas/",
        "-o",
        OUT,
        "HEAD",
        "dashboard/web/dist",
        ":(exclude)npm",
        ":(exclude)cli_harness_plan",
        ":(exclude)data",
        ":(exclude).env",
        ":(exclude).env.*",
        ":(exclude)*.bak",
        ":(exclude)*.bak2",
        ":(exclude)__pycache__",
        ":(exclude)*.pyc",
        ":(exclude).pytest_cache",
        ":(exclude).cache",
        ":(exclude)artifacts",
        ":(exclude)dashboard/chat-workspace/plan",
      ],
      { encoding: "utf8" },
    );
    if (tar.status === 0) {
      // git archive HEAD cannot include gitignored dashboard/web/dist/.
      // Verify and fall back to the filesystem tar (which includes it).
      const { spawnSync: _sp } = require("child_process");
      const listing = _sp("tar", ["-tzf", OUT], { encoding: "utf8" });
      const hasDist = listing.status === 0 && listing.stdout.includes("dashboard/web/dist/index.html");
      if (hasDist) made = true;
      else console.log("prebuild: git-archive tarball lacks built frontend; using filesystem tar");
    }
  } catch (_) {
    /* fall through */
  }

  if (!made) {
    // Fallback: tar with excludes (requires tar, present on Win10+/mac/linux).
    // REPRODUCIBLE flags: --sort=name (stable order), --mtime pinned to the
    // HEAD commit date (not wall-clock at build time), owner/group zeroed,
    // numeric-owner (no uid/gid variance across builders). Without these
    // every build produced different bytes — the shipped SHA-256 verified
    // integrity of THAT build but two builds of the same commit differed,
    // making published-tarball audits meaningless.
    let mtime = "@0";
    try {
      const d = run("git", ["-C", REPO, "log", "-1", "--format=%ct"]).trim();
      if (/^\d+$/.test(d)) mtime = "@" + d;
    } catch (_) { /* keep @0 */ }
    const excludeArgs = EXCLUDES.flatMap((p) => ["--exclude=" + p]);
    const { spawnSync: _sp2 } = require("child_process");
    const tarStream = _sp2("tar", [
      "-cf", "-", "-C", REPO, ...excludeArgs,
      "--sort=name", `--mtime=${mtime}`,
      "--owner=0", "--group=0", "--numeric-owner", ".",
    ], { encoding: null, maxBuffer: 256 * 1024 * 1024 });
    if (tarStream.status !== 0) throw new Error(`tar failed (${tarStream.status})`);
    const gz = _sp2("gzip", ["-n", "-c"], { input: tarStream.stdout, maxBuffer: 256 * 1024 * 1024 });
    if (gz.status !== 0) throw new Error(`gzip failed (${gz.status})`);
    fs.writeFileSync(OUT, gz.stdout);
  }

  const size = fs.statSync(OUT).size;
  console.log(`prebuild: wrote ${OUT} (${(size / 1024 / 1024).toFixed(2)} MB)`);

  // SHA-256 manifest: install.js verifies the archive against this before
  // extraction, so a corrupted/truncated download fails loudly instead of
  // half-extracting. Written next to the archive; shipped in the package.
  const crypto = require("crypto");
  const sha256 = crypto.createHash("sha256").update(fs.readFileSync(OUT)).digest("hex");
  fs.writeFileSync(path.join(OUT_DIR, "atlas-repo.sha256"), `${sha256}  atlas-repo.tar.gz\n`, "utf8");
  console.log(`prebuild: sha256 ${sha256}`);
}

main();
