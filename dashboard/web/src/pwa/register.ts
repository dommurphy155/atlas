// Service-worker registration (production only — a caching worker in
// dev would fight Vite HMR). sw.js sits next to index.html, so its
// scope is the mount point itself: "/" at the root, "/atlas/" under
// the reverse-proxy subpath.
//
// Update flow: the worker skipWaiting()s and claims clients, so it
// never traps a tab on a stale shell. When a new worker finishes
// installing over an existing controller we dispatch
// "atlas-sw-update"; PwaPrompt offers a reload. We never reload
// automatically — a chat turn may be in flight.

import { ensurePushSubscription } from "./push";

export const SW_UPDATE_EVENT = "atlas-sw-update";

export function registerServiceWorker(): void {
  if (!import.meta.env.PROD) return;
  if (!("serviceWorker" in navigator)) return;

  const register = () => {
    navigator.serviceWorker
      .register("sw.js", { scope: "./", updateViaCache: "none" })
      .then((registration) => {
        // A resident PWA/tab never navigates, so the browser's
        // navigation-time update check never runs and deploys were
        // invisible until force-close. Check on return-to-foreground
        // and periodically while visible; updateViaCache:"none" makes
        // each check hit the network for sw.js.
        const checkForUpdate = () => {
          if (document.visibilityState === "visible")
            void registration.update().catch(() => {});
        };
        document.addEventListener("visibilitychange", checkForUpdate);
        window.addEventListener("focus", checkForUpdate);
        window.setInterval(checkForUpdate, 600_000);
        // Presence heartbeat: lets the worker suppress push banners
        // while Dominic is looking at the app (foreground PWA gets
        // the in-app result; iOS banner only when background/closed).
        const presence = () => {
          const target = navigator.serviceWorker.controller ||
            registration.active;
          target?.postMessage({
            type: "atlas-presence",
            visible: document.visibilityState === "visible",
            focused: document.hasFocus(),
          });
        };
        document.addEventListener("visibilitychange", presence);
        window.addEventListener("focus", presence);
        window.addEventListener("blur", presence);
        window.setInterval(presence, 15_000);
        presence();
        // New worker claimed this page: surface the reload offer even
        // if updatefound was missed (e.g. installed while backgrounded).
        let hadController = !!navigator.serviceWorker.controller;
        navigator.serviceWorker.addEventListener("controllerchange", () => {
          if (hadController) window.dispatchEvent(new Event(SW_UPDATE_EVENT));
          hadController = true;
        });
        registration.addEventListener("updatefound", () => {
          const worker = registration.installing;
          if (!worker) return;
          worker.addEventListener("statechange", () => {
            // "installed" with an existing controller = an update is
            // ready (first install has no controller and stays quiet).
            if (worker.state === "installed" && navigator.serviceWorker.controller) {
              window.dispatchEvent(new Event(SW_UPDATE_EVENT));
            }
          });
        });
      })
      .catch(() => {
        // Registration failure (e.g. plain-HTTP LAN origin) must never
        // break the dashboard; the app works without the worker.
      });
    // Closed-app notifications: if permission was already granted and
    // the preference is on, make sure this device's push subscription
    // is registered server-side (idempotent, never prompts).
    void ensurePushSubscription();
  };

  if (document.readyState === "complete") register();
  else window.addEventListener("load", register, { once: true });
}
