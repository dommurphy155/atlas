// Browser notifications for finished turns and approval requests.
//
// Two delivery paths, same preference + permission:
//  - Page-level (this module): tab open but hidden. Only for turns that
//    ran longer than LONG_TURN_MS, or approvals. A visible tab already
//    shows the result, so it stays quiet.
//  - Web Push (pwa/push.ts + server): app closed entirely. The server
//    pushes turn-finished/approval events to subscribed devices.
// Permission is never requested on load: it is requested when the user
// flips the toggle on, or the first time a turn runs long while the
// tab is visible (so the prompt is seen in context). Granting it also
// registers the push subscription. Toggle persists in localStorage;
// default on (but inert until the browser grants permission).

import {
  disablePushSubscription,
  ensurePushSubscription,
} from "../../pwa/push";

export const LONG_TURN_MS = 20_000;

// Notification titles name the agent, not the app: iOS renders
// "from Atlas" itself, so "Claude Code finished" + snippet reads
// cleanly. Keep in sync with runtime.py AGENT_LABELS.
const AGENT_LABELS: Record<string, string> = {
  atlas: "Atlas",
  claude: "Claude Code",
  codex: "Codex",
  hermes: "Hermes",
  opencode: "OpenCode",
  pi: "Pi",
  room: "Multi-Chat",
};

export function agentLabel(agent: string): string {
  return AGENT_LABELS[(agent || "").toLowerCase()] || "Atlas";
}
const KEY = "atlas.chat.notify.v1";
const ASKED_KEY = "atlas.chat.notify.asked.v1";

export function notifyEnabled(): boolean {
  try {
    return localStorage.getItem(KEY) !== "off";
  } catch {
    return true;
  }
}

export function setNotifyEnabled(on: boolean): void {
  try {
    localStorage.setItem(KEY, on ? "on" : "off");
  } catch {
    /* storage blocked: toggle still applies via permission state */
  }
  if (on) void requestNotifyPermission();
  else void disablePushSubscription();
}

export async function requestNotifyPermission(): Promise<string> {
  if (typeof window === "undefined" || !("Notification" in window)) return "unsupported";
  let permission = window.Notification.permission;
  if (permission === "default") {
    try {
      permission = await window.Notification.requestPermission();
    } catch {
      permission = window.Notification.permission;
    }
  }
  // Granted: register for closed-app push too, not just page-level.
  if (permission === "granted") void ensurePushSubscription();
  return permission;
}

/** Pure decision, unit-tested: should this event notify right now? */
export function shouldNotify(opts: {
  enabled: boolean;
  permission: string;
  hidden: boolean;
  kind: "turn" | "approval";
  durationMs?: number;
}): boolean {
  if (!opts.enabled || opts.permission !== "granted" || !opts.hidden) {
    return false;
  }
  if (opts.kind === "approval") return true;
  return (opts.durationMs ?? 0) > LONG_TURN_MS;
}

function fire(title: string, body: string, tag: string): void {
  // Prefer the service worker: iOS PWAs have no Notification
  // constructor, registration.showNotification is the only route.
  // Same tag as the server push, so page + push collapse into one.
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.ready
      .then((registration) =>
        registration.showNotification(title, {
          body,
          tag,
          renotify: true,
          timestamp: Date.now(),
          icon: "icons/icon-192.png?v=5",
          data: { url: "./#chat" },
        } as NotificationOptions))
      .catch(() => fireViaConstructor(title, body, tag));
    return;
  }
  fireViaConstructor(title, body, tag);
}

function fireViaConstructor(title: string, body: string, tag: string): void {
  try {
    const n = new window.Notification(title, { body, tag, renotify: true } as NotificationOptions);
    n.onclick = () => {
      window.focus();
      n.close();
    };
  } catch {
    /* Notification constructor can throw on some mobile browsers */
  }
}

// Turn start times for turns that began while this tab was open; a
// replayed status frame for a turn we never saw start must not notify.
const turnStarts = new Map<string, number>();
const notifiedApprovals = new Set<string>();

export function turnStarted(sid: string, title: string): void {
  if (!sid || turnStarts.has(sid)) return;
  turnStarts.set(sid, Date.now());
  // First long turn, tab visible: ask for permission in context.
  window.setTimeout(() => {
    if (!turnStarts.has(sid) || document.hidden || !notifyEnabled()) return;
    if (typeof window === "undefined" || !("Notification" in window) ||
        window.Notification.permission !== "default") return;
    try {
      if (localStorage.getItem(ASKED_KEY)) return;
      localStorage.setItem(ASKED_KEY, "1");
    } catch {
      /* fall through and ask */
    }
    void title;
    void requestNotifyPermission();
  }, LONG_TURN_MS);
}

export function turnFinished(
  sid: string,
  title: string,
  status: string,
  agent = "",
): void {
  const started = turnStarts.get(sid);
  turnStarts.delete(sid);
  if (started === undefined) return;
  const durationMs = Date.now() - started;
  if (!shouldNotify({
    enabled: notifyEnabled(),
    permission: typeof window === "undefined" || !("Notification" in window)
      ? "unsupported"
      : window.Notification.permission,
    hidden: document.hidden,
    kind: "turn",
    durationMs,
  })) return;
  const label = agentLabel(agent);
  fire(
    status === "failed" ? `${label} failed` : `${label} finished`,
    title || (status === "failed" ? "Tap to see what went wrong" : "Tap to view the result"),
    `atlas-turn-${sid}`,
  );
}

export function approvalNeeded(
  sid: string,
  title: string,
  approvalId: string,
  agent = "",
): void {
  if (!approvalId || notifiedApprovals.has(approvalId)) return;
  notifiedApprovals.add(approvalId);
  if (notifiedApprovals.size > 200) {
    const drop = notifiedApprovals.size - 150;
    let n = 0;
    for (const id of notifiedApprovals) {
      if (n++ >= drop) break;
      notifiedApprovals.delete(id);
    }
  }
  if (!shouldNotify({
    enabled: notifyEnabled(),
    permission: typeof window === "undefined" || !("Notification" in window)
      ? "unsupported"
      : window.Notification.permission,
    hidden: document.hidden,
    kind: "approval",
  })) return;
  fire(`${agentLabel(agent)} needs approval`,
       title || "Tap to review the request",
       `atlas-approval-${sid}-${approvalId}`);
}
