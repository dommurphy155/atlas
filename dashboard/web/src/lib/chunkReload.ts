// Stale-chunk recovery.
//
// The dashboard is redeployed under open tabs/PWAs: the shell in memory
// references Vite's hashed chunks from the PREVIOUS build, and a lazy
// page import (Chat is the big one) then 404s — Safari reports it as
// "Importing a module script failed." That is never a real page crash:
// a reload fetches the fresh shell + chunks and everything works. So
// detect that exact failure class and reload automatically, once per
// short window so a genuinely broken deploy cannot reload-loop.
//
// The subtle failure (2026-12-30, Dominic's iPad): Vite's preload
// helper dispatches "vite:preloadError" and, when a listener calls
// preventDefault(), SWALLOWS the import error — the dynamic import
// promise resolves to `undefined` instead of rejecting. React.lazy
// then stores that undefined as its result and crashes reading
// `_result.default`, which matches no chunk-error text and left the
// PWA on a crash card whose "Reload" button only reset the boundary
// (re-crashing instantly). Defences, in order:
//   1. safeLazy() validates every lazy module and converts an
//      undefined/default-less result into a recognised chunk error.
//   2. The preload handler only preventDefault()s when a reload was
//      actually triggered; otherwise the real error propagates.
//   3. isChunkLoadError() also recognises the _result.default crash
//      shape, so even an unwrapped lazy recovers via the boundary.
//   4. The boundary's reload button does a real page reload for
//      chunk errors (PaneBoundary.tsx).
//   5. The service worker precaches every hashed JS/CSS asset, so a
//      previous shell's lazy chunks survive the next deploy in the
//      kept previous cache instead of 404ing at all.
import { lazy, type ComponentType } from "react";

const KEY = "atlas-chunk-reload-at";
const WINDOW_MS = 30_000;

const CHUNK_ERROR =
  /importing a module script failed|failed to fetch dynamically imported module|error loading dynamically imported module|chunkloaderror|loading chunk [\w-]+ failed|unable to preload|stale chunk|_result\.default|undefined is not an object \(evaluating '[^']*\.default'\)|cannot read properties of undefined \(reading 'default'\)/i;

export function isChunkLoadError(err: unknown): boolean {
  if (!err) return false;
  const msg = err instanceof Error ? `${err.name}: ${err.message}` : String(err);
  return CHUNK_ERROR.test(msg);
}

export function staleChunkError(): Error {
  return new Error(
    "ChunkLoadError: stale chunk — lazy module resolved without a default export (previous deploy's chunk is gone)",
  );
}

/** React.lazy that can never hand React an undefined module. A stale
 *  chunk either rejects (normal) or resolves undefined (Vite preload
 *  swallow); both become a recognised chunk error the boundary turns
 *  into one auto-reload for the fresh build. */
export function safeLazy<T extends ComponentType<any>>(
  load: () => Promise<{ default: T }>,
): ReturnType<typeof lazy<T>> {
  return lazy(async () => {
    let mod: { default: T } | undefined;
    try {
      mod = await load();
    } catch (err) {
      if (isChunkLoadError(err)) throw staleChunkError();
      throw err;
    }
    if (!mod || typeof mod.default !== "function") throw staleChunkError();
    return mod;
  });
}

/** Reload if we have not already auto-reloaded for this recently.
 *  Returns true when a reload was triggered. */
export function reloadOnceForStaleChunk(): boolean {
  try {
    const last = Number(sessionStorage.getItem(KEY) || 0);
    if (Date.now() - last < WINDOW_MS) return false;
    sessionStorage.setItem(KEY, String(Date.now()));
  } catch {
    /* storage unavailable: still reload — the boundary is the fallback */
  }
  window.location.reload();
  return true;
}

/** Global nets for chunk failures that never reach a React boundary:
 *  Vite's preload error event and unhandled dynamic-import rejections. */
export function installChunkReloadHandlers(): void {
  window.addEventListener("vite:preloadError", (event) => {
    // Only swallow the error when a reload is actually on its way.
    // preventDefault() without a reload makes Vite resolve the import
    // as undefined, which is exactly the _result.default crash.
    if (reloadOnceForStaleChunk()) event.preventDefault();
  });
  window.addEventListener("unhandledrejection", (event) => {
    if (isChunkLoadError(event.reason)) reloadOnceForStaleChunk();
  });
}
