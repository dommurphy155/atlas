// Browser notifications for finished turns and approval requests.
//
// Rules (deliberately conservative):
//  - Only when the tab is hidden — a visible tab already shows the result.
//  - Only for turns that ran longer than LONG_TURN_MS, or approvals.
//  - Permission is never requested on load: it is requested when the user
//    flips the toggle on, or the first time a turn runs long while the
//    tab is visible (so the prompt is seen in context).
//  - Toggle persists in localStorage; default on (but inert until the
//    browser grants permission).

export const LONG_TURN_MS = 20_000;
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
}

export async function requestNotifyPermission(): Promise<string> {
  if (typeof window === "undefined" || !("Notification" in window)) return "unsupported";
  if (window.Notification.permission !== "default") return window.Notification.permission;
  try {
    return await window.Notification.requestPermission();
  } catch {
    return window.Notification.permission;
  }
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
  try {
    const n = new window.Notification(title, { body, tag });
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

export function turnFinished(sid: string, title: string, status: string): void {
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
  fire(
    status === "failed" ? "Turn failed" : "Turn finished",
    title || "Atlas chat",
    `atlas-turn-${sid}`,
  );
}

export function approvalNeeded(sid: string, title: string, approvalId: string): void {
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
  fire("Approval needed", title || "Atlas chat is waiting for approval",
       `atlas-approval-${sid}-${approvalId}`);
}
