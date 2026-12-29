// Web Push subscription sync for the dashboard PWA.
//
// The page-level Notification constructor only fires while a tab is
// open (and does not exist on iOS at all). A push subscription is what
// lets the server reach the device with the app closed: the browser's
// push service wakes the service worker, which shows the notification
// (see the "push" handler in public/sw.js).
//
// Rules:
//  - Never prompt here. Permission is requested by notify.ts in context
//    (toggle flip / first long turn); this module only syncs a
//    subscription once permission is already granted.
//  - Respect the same on/off preference as page notifications
//    (localStorage atlas.chat.notify.v1, owned by pages/chat/notify.ts).
//  - Idempotent: safe to call on every load. If the server's VAPID key
//    ever differs from the existing subscription's, re-subscribe — a
//    subscription bound to a stale key can never receive a push.

import { api } from "../lib/api";

const PREF_KEY = "atlas.chat.notify.v1";

export function pushSupported(): boolean {
  return (
    typeof window !== "undefined" &&
    "serviceWorker" in navigator &&
    "PushManager" in window &&
    "Notification" in window
  );
}

function prefEnabled(): boolean {
  try {
    return localStorage.getItem(PREF_KEY) !== "off";
  } catch {
    return true;
  }
}

function urlBase64ToUint8Array(base64: string): Uint8Array {
  const padding = "=".repeat((4 - (base64.length % 4)) % 4);
  const raw = atob((base64 + padding).replace(/-/g, "+").replace(/_/g, "/"));
  const out = new Uint8Array(raw.length);
  for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
  return out;
}

function sameKey(a: ArrayBuffer | null, b: Uint8Array): boolean {
  if (!a) return false;
  const bytes = new Uint8Array(a);
  return bytes.length === b.length && bytes.every((v, i) => v === b[i]);
}

let syncing: Promise<boolean> | null = null;

/** Ensure this device has a push subscription registered server-side.
 *  Returns true when subscribed. Never throws. */
export function ensurePushSubscription(): Promise<boolean> {
  if (syncing) return syncing;
  syncing = (async () => {
    try {
      if (!pushSupported() || !prefEnabled()) return false;
      if (window.Notification.permission !== "granted") return false;
      const registration = await navigator.serviceWorker.ready;
      const { public_key } = await api.chatPushKey();
      const key = urlBase64ToUint8Array(public_key);
      let subscription = await registration.pushManager.getSubscription();
      if (subscription && !sameKey(subscription.options.applicationServerKey, key)) {
        await subscription.unsubscribe().catch(() => false);
        subscription = null;
      }
      if (!subscription) {
        subscription = await registration.pushManager.subscribe({
          userVisibleOnly: true,
          applicationServerKey: key.buffer as ArrayBuffer,
        });
      }
      await api.chatPushSubscribe(subscription.toJSON());
      return true;
    } catch {
      // Push is best-effort: a browser without a push service, a
      // logged-out session, or plain HTTP must never break the app.
      return false;
    } finally {
      syncing = null;
    }
  })();
  return syncing;
}

/** Drop this device's subscription locally and server-side. */
export async function disablePushSubscription(): Promise<void> {
  try {
    if (!pushSupported()) return;
    const registration = await navigator.serviceWorker.ready;
    const subscription = await registration.pushManager.getSubscription();
    if (!subscription) return;
    await api.chatPushUnsubscribe(subscription.endpoint).catch(() => null);
    await subscription.unsubscribe().catch(() => false);
  } catch {
    /* best-effort */
  }
}
