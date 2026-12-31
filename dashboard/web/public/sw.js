/* Atlas dashboard service worker — app-shell caching only.
 *
 * Rules:
 *  - /api/* (auth included) is NETWORK-ONLY. API/auth responses are
 *    never read from or written to any cache.
 *  - Navigations are network-first: the HTML shell references Vite's
 *    hashed bundles, so a cached shell must never shadow a fresh one
 *    while online. Offline, the last cached shell (then offline.html)
 *    is served.
 *  - Hashed /assets/* (JS/CSS/fonts) are immutable: cache-first.
 *  - Other same-origin static files (icons, manifest): stale-while-
 *    revalidate.
 *  - Bump VERSION to invalidate every cache; activate deletes the old
 *    ones. skipWaiting + clients.claim so a new worker takes over
 *    immediately instead of trapping tabs on a stale shell — the page
 *    is told via registration update events and offers a reload, it is
 *    never force-reloaded mid-chat.
 *
 * All URLs are relative to the worker's own location, so the same
 * build works at the domain root and under a reverse-proxy subpath
 * (/atlas/): scope is wherever sw.js is served from.
 */
"use strict";

const VERSION = "atlas-shell-__BUILD_ID__"; // stamped per build (vite.config.ts)
const CACHE = VERSION;

const PRECACHE = [
  "./",
  "./index.html",
  "./offline.html",
  "./manifest.webmanifest?v=4",
  "./icons/icon-192.png?v=4",
  "./icons/icon-512.png?v=4",
  "./icons/maskable-512.png?v=4",
  "./icons/apple-touch-icon.png?v=4",
  "./favicon.ico?v=4",
  "./icons/favicon-32.png?v=4",
  // Every hashed JS/CSS chunk of this build (stamped by vite.config.ts).
  // Without this, a resident PWA running the previous shell lazy-loads
  // e.g. Chat-<oldhash>.js after a deploy, the server 404s it (the file
  // was replaced), and React.lazy crashes on _result.default. Precaching
  // means the kept previous cache actually contains the previous
  // build's chunks, visited or not.
  ...__PRECACHE_ASSETS__,
];

const SHELL_URL = new URL("./index.html", self.location.href).href;
const OFFLINE_URL = new URL("./offline.html", self.location.href).href;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(PRECACHE))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) => {
        // Keep the current shell AND the previous one. A tab/PWA still
        // running the previous build lazy-loads its hashed chunks by
        // name; deleting that cache on activate (while the server has
        // already replaced the files) is exactly what produced
        // "Importing a module script failed" in open tabs. The page
        // also auto-reloads on that error now — this stops it needing
        // to. Older shells beyond the previous one are pruned.
        // CacheStorage keys come back in creation order: keep this
        // shell plus the most recent previous one, prune the rest.
        const shells = keys.filter(
          (key) => key.startsWith("atlas-shell-") && key !== CACHE,
        );
        const keep = new Set([CACHE, ...shells.slice(-1)]);
        return Promise.all(
          keys
            .filter((key) => key.startsWith("atlas-") && !keep.has(key))
            .map((key) => caches.delete(key)),
        );
      })
      .then(() => self.clients.claim()),
  );
});

function isApiPath(pathname) {
  // Matches /api/... at the root and /atlas/api/... under a subpath.
  return pathname.includes("/api/") || pathname.endsWith("/api");
}

function cacheable(response) {
  return response && response.ok && response.type === "basic";
}

async function networkFirstShell(request) {
  const cache = await caches.open(CACHE);
  try {
    const response = await fetch(request);
    if (cacheable(response)) {
      // Keep the canonical shell copy fresh for offline navigations.
      cache.put(SHELL_URL, response.clone());
    }
    return response;
  } catch {
    const shell = await cache.match(SHELL_URL);
    if (shell) return shell;
    const offline = await cache.match(OFFLINE_URL);
    if (offline) return offline;
    throw new Error("offline and no cached shell");
  }
}

async function cacheFirst(request) {
  const cache = await caches.open(CACHE);
  // Match across shells: a still-open previous build asks for its own
  // hashed chunks, which live in the previous shell cache we kept.
  const hit = await caches.match(request);
  if (hit) return hit;
  const response = await fetch(request);
  if (cacheable(response)) cache.put(request, response.clone());
  return response;
}

async function staleWhileRevalidate(request) {
  const cache = await caches.open(CACHE);
  const hit = await cache.match(request);
  const network = fetch(request)
    .then((response) => {
      if (cacheable(response)) cache.put(request, response.clone());
      return response;
    })
    .catch(() => hit);
  return hit || network;
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // API + auth: network-only, never cached. Returning without
  // respondWith lets the browser do its normal network fetch.
  if (isApiPath(url.pathname)) return;

  if (request.mode === "navigate") {
    event.respondWith(networkFirstShell(request));
    return;
  }

  // Vite hashed bundles + self-hosted fonts: immutable, cache-first.
  if (url.pathname.includes("/assets/")) {
    event.respondWith(cacheFirst(request));
    return;
  }

  if (/\.(?:png|jpe?g|svg|webp|ico|webmanifest|woff2?)$/.test(url.pathname)) {
    event.respondWith(staleWhileRevalidate(request));
  }
  // Anything else: plain network.
});

/* Web Push: the server POSTs an encrypted payload to the browser's
 * push service, which wakes this worker even with the app closed.
 * Payload is {title, body, tag, url} JSON from push.py. The tag
 * matches the page-level notification for the same event, so a hidden
 * tab + push collapse into a single banner instead of doubling. */
/* Foreground presence (page heartbeat, see pwa/register.ts) plus a
 * clients check: a push banner while Dominic is looking at the app
 * is noise — the result is already on screen. Banners are for
 * background/closed only. Duplicate pushes (same tag inside 10s,
 * e.g. page + server double-fire) collapse to one. */
let lastPresence = null;
let lastPush = { tag: "", at: 0 };
self.addEventListener("message", (event) => {
  const d = event.data || {};
  if (d.type === "atlas-presence") {
    lastPresence = {
      visible: !!d.visible,
      focused: !!d.focused,
      at: Date.now(),
    };
  }
});

async function appInForeground() {
  if (lastPresence && Date.now() - lastPresence.at < 20_000 &&
      lastPresence.visible && lastPresence.focused)
    return true;
  try {
    const clients = await self.clients.matchAll({
      type: "window",
      includeUncontrolled: true,
    });
    return clients.some((c) =>
      c.visibilityState === "visible" &&
      (c.focused === undefined || c.focused));
  } catch {
    return false;
  }
}

self.addEventListener("push", (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch {
    data = { body: event.data ? event.data.text() : "" };
  }
  const title = data.title || "Atlas";
  const tag = data.tag || "atlas";
  event.waitUntil((async () => {
    if (await appInForeground()) return;
    const now = Date.now();
    if (lastPush.tag === tag && now - lastPush.at < 10_000) return;
    lastPush = { tag, at: now };
    await self.registration.showNotification(title, {
      body: data.body || "",
      tag,
      renotify: data.renotify !== false,
      timestamp: data.timestamp || Date.now(),
      icon: "./icons/icon-192.png?v=4",
      badge: "./icons/icon-192.png?v=4",
      data: { url: data.url || "./#chat" },
    });
  })());
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = new URL(
    (event.notification.data && event.notification.data.url) || "./#chat",
    self.registration.scope,
  ).href;
  event.waitUntil(
    self.clients
      .matchAll({ type: "window", includeUncontrolled: true })
      .then((clients) => {
        for (const client of clients) {
          if (client.url.startsWith(self.registration.scope) && "focus" in client) {
            // Already open: focus it and land on Chat. Navigating a
            // client we control is allowed; fall back to focus-only.
            if ("navigate" in client) {
              return client.navigate(target).then((c) => (c || client).focus());
            }
            return client.focus();
          }
        }
        return self.clients.openWindow(target);
      }),
  );
});
