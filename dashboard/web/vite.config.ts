import { defineConfig, type Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";
import { join } from "node:path";

/* Stamp dist/sw.js with a per-build id. The worker's VERSION used to
   be bumped by hand, so most deploys shipped a byte-identical sw.js:
   the browser saw no update, no updatefound fired, and a resident
   PWA kept running the stale shell indefinitely. Hashing the bundle
   file names makes every real change a new worker (and a fresh
   shell cache) with no manual step to forget. */
function stampServiceWorker(): Plugin {
  let outDir = "dist";
  let buildId = "";
  let precacheAssets: string[] = [];
  return {
    name: "atlas-stamp-sw",
    apply: "build",
    configResolved(config) {
      outDir = config.build.outDir;
    },
    generateBundle(_options, bundle) {
      buildId = createHash("sha256")
        .update(Object.keys(bundle).sort().join("\n"))
        .digest("hex")
        .slice(0, 12);
      // Every hashed JS/CSS chunk, so the worker precaches the whole
      // build — a resident PWA on the previous shell can then lazy-load
      // its (now replaced) chunks from the kept previous cache instead
      // of 404ing into a React.lazy _result.default crash.
      precacheAssets = Object.keys(bundle)
        .filter((name) => /^assets\/.+\.(?:js|css)$/.test(name))
        .sort()
        .map((name) => `./${name}`);
    },
    closeBundle() {
      const swPath = join(outDir, "sw.js");
      const sw = readFileSync(swPath, "utf8");
      if (!sw.includes("__BUILD_ID__"))
        throw new Error("sw.js is missing the __BUILD_ID__ stamp placeholder");
      if (!sw.includes("__PRECACHE_ASSETS__"))
        throw new Error("sw.js is missing the __PRECACHE_ASSETS__ stamp placeholder");
      writeFileSync(
        swPath,
        sw
          .replaceAll("__BUILD_ID__", buildId)
          .replaceAll("__PRECACHE_ASSETS__", JSON.stringify(precacheAssets)),
      );
    },
  };
}

// Relative base so the same bundle works at the domain root (direct :8080)
// and under a reverse-proxy subpath (/atlas/). Absolute "/assets/..." would
// 404 in one of those two placements.
export default defineConfig({
  base: "./",
  plugins: [react(), stampServiceWorker()],
  server: {
    port: 5173,
    proxy: {
      "/api": "http://127.0.0.1:8090",
    },
  },
});
