"use strict";

/**
 * Prebuild: archive the Atlas repo into npm/app/atlas-repo.tar.gz.
 * The npm package bundles this archive (app/). At install time,
 * bin/atlas.js extracts it to ~/.atlas/install/<version>/.
 *
 * Clean-tree guarantee: the archive contains ONLY git-tracked files
 * (git ls-files) PLUS the freshly built dashboard/web/dist. Untracked
 * local material (.claude/, .coverage, caches, QA screenshots, keys,
 * data/) can never leak — the previous filesystem-tar fallback shipped
 * exactly those to every npm consumer (27MB dirty-tree bundle).
 *
 * Reproducible: sorted entries, mtime pinned to HEAD commit time,
 * zeroed owners, gzip -n. Two builds of the same commit are byte-stable
 * (modulo the built frontend assets, which are content-hashed by Vite).
 *
 * Run automatically via package.json "prepack"/"prepublishOnly".
 * Node built-ins only.
 */

const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { spawnSync } = require("child_process");

const REPO = path.resolve(__dirname, "..", "..");
const OUT_DIR = path.join(__dirname, "..", "app");
const OUT = path.join(OUT_DIR, "atlas-repo.tar.gz");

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
  const npmCmd = process.platform === "win32" ? "npm.cmd" : "npm";
  // Fresh-checkout insurance: never ship a tarball whose dashboard 404s.
  const inst = spawnSync(npmCmd, ["install"], { cwd: web, stdio: "inherit" });
  if (inst.status !== 0) throw new Error("dashboard/web npm install failed; refusing to pack without a frontend");
  const built = spawnSync(npmCmd, ["run", "build"], { cwd: web, stdio: "inherit" });
  if (built.status !== 0 || !fs.existsSync(distIndex)) {
    throw new Error("dashboard/web build failed or dist/index.html missing; refusing to pack");
  }
  console.log("prebuild: dashboard frontend built");
}

function main() {
  buildFrontend();
  fs.mkdirSync(OUT_DIR, { recursive: true });
  if (fs.existsSync(OUT)) fs.unlinkSync(OUT);

  // Tracked files only (working tree state of TRACKED files is what
  // ships — git ls-files lists paths; tar reads current contents).
  // Explicitly refuse the npm/ subtree itself and local-only dirs even
  // if they somehow become tracked.
  const tracked = run("git", ["-C", REPO, "ls-files"])
    .split(/\r?\n/)
    .filter(Boolean)
    .filter((p) =>
      !p.startsWith("npm/") &&
      !p.startsWith("dashboard/ai_complaints/shots/") &&
      !p.startsWith("data/") &&
      !p.startsWith(".claude/"));

  // Built frontend (untracked by design, required at runtime).
  const distFiles = [];
  const distDir = path.join(REPO, "dashboard", "web", "dist");
  (function walk(dir, rel) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const r = rel ? `${rel}/${entry.name}` : entry.name;
      if (entry.isDirectory()) walk(path.join(dir, entry.name), r);
      else distFiles.push(`dashboard/web/dist/${r}`);
    }
  })(distDir, "");
  if (!distFiles.some((p) => p.endsWith("dist/index.html"))) {
    throw new Error("dashboard/web/dist/index.html missing after build; refusing to pack");
  }

  let mtime = "@0";
  try {
    const d = run("git", ["-C", REPO, "log", "-1", "--format=%ct"]).trim();
    if (/^\d+$/.test(d)) mtime = "@" + d;
  } catch (_) { /* keep @0 */ }

  const allFiles = [...tracked, ...distFiles].sort();
  const tarStream = spawnSync(
    "tar",
    [
      "-cf", "-", "-C", REPO,
      "--sort=name", `--mtime=${mtime}`,
      "--owner=0", "--group=0", "--numeric-owner",
      "--transform", "s,^,atlas/,",
      ...allFiles,
    ],
    { encoding: null, maxBuffer: 256 * 1024 * 1024 },
  );
  if (tarStream.status !== 0) {
    throw new Error(`tar failed (${tarStream.status}): ${tarStream.stderr?.toString() || ""}`);
  }
  const gz = spawnSync("gzip", ["-n", "-c"], {
    input: tarStream.stdout, maxBuffer: 256 * 1024 * 1024,
  });
  if (gz.status !== 0) throw new Error(`gzip failed (${gz.status})`);
  fs.writeFileSync(OUT, gz.stdout);

  const size = fs.statSync(OUT).size;
  console.log(`prebuild: wrote ${OUT} (${(size / 1024 / 1024).toFixed(2)} MB, ${allFiles.length} files)`);

  // SHA-256 manifest: install.js verifies the archive against this before
  // extraction, so a corrupted/truncated download fails loudly instead of
  // half-extracting. Written next to the archive; shipped in the package.
  const sha256 = crypto.createHash("sha256").update(fs.readFileSync(OUT)).digest("hex");
  fs.writeFileSync(path.join(OUT_DIR, "atlas-repo.sha256"), `${sha256}  atlas-repo.tar.gz\n`, "utf8");
  console.log(`prebuild: sha256 ${sha256}`);
}

main();
