// Stale-chunk recovery.
//
// The dashboard is redeployed under open tabs/PWAs: the shell in memory
// references Vite's hashed chunks from the PREVIOUS build, and a lazy
// page import (Chat is the big one) then 404s — Safari reports it as
// "Importing a module script failed." That is never a real page crash:
// a reload fetches the fresh shell + chunks and everything works. So
// detect that exact failure class and reload automatically, once per
// short window so a genuinely broken deploy cannot reload-loop.
const KEY = "atlas-chunk-reload-at";
const WINDOW_MS = 30_000;

const CHUNK_ERROR =
  /importing a module script failed|failed to fetch dynamically imported module|error loading dynamically imported module|chunkloaderror|loading chunk [\w-]+ failed/i;

export function isChunkLoadError(err: unknown): boolean {
  if (!err) return false;
  const msg = err instanceof Error ? `${err.name}: ${err.message}` : String(err);
  return CHUNK_ERROR.test(msg);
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
    event.preventDefault();
    reloadOnceForStaleChunk();
  });
  window.addEventListener("unhandledrejection", (event) => {
    if (isChunkLoadError(event.reason)) reloadOnceForStaleChunk();
  });
}
