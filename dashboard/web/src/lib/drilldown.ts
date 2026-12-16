/* Cross-page drill-down: Overview error → Live request → Logs → Key.
   Pages stay mounted (hidden panes), so a plain prop cannot carry the
   target. The sender stashes a one-shot intent and fires an event; the
   destination consumes it on the event or on mount, whichever is later. */

export interface DrillIntent {
  page: string;
  /** Stamped by drillTo; stale intents must not fire on a later mount. */
  ts?: number;
  /** Free-text filter for the destination (request id, model, key). */
  q?: string;
  /** Open this request's inspector when it appears in Live. */
  requestId?: string;
  /** Log level filter for Logs. */
  level?: string;
  /** Show only failed requests in Live. */
  failedOnly?: boolean;
}

const KEY = "atlas.drilldown";
export const DRILL_EVENT = "atlas:drilldown";

export function drillTo(intent: DrillIntent, go: (p: string) => void): void {
  intent = { ...intent, ts: Date.now() };
  try {
    sessionStorage.setItem(KEY, JSON.stringify(intent));
  } catch {
    /* event below still carries it for mounted panes */
  }
  go(intent.page);
  window.dispatchEvent(
    new window.CustomEvent<DrillIntent>(DRILL_EVENT, { detail: intent }),
  );
}

/** Consume the pending intent if it targets `page`; otherwise leave it. */
export function takeDrill(page: string): DrillIntent | null {
  try {
    const raw = sessionStorage.getItem(KEY);
    if (!raw) return null;
    const intent = JSON.parse(raw) as DrillIntent;
    if (intent.page !== page) return null;
    // One-shot means one-shot: an intent stashed before a reload or
    // a long detour is stale state, not a fresh instruction.
    if (intent.ts && Date.now() - intent.ts > 30_000) {
      sessionStorage.removeItem(KEY);
      return null;
    }
    sessionStorage.removeItem(KEY);
    return intent;
  } catch {
    return null;
  }
}

/** Subscribe a mounted page to drill intents aimed at it. */
export function onDrill(
  page: string,
  handler: (intent: DrillIntent) => void,
): () => void {
  const pending = takeDrill(page);
  if (pending) handler(pending);
  const listener = (e: Event) => {
    const intent = (e as CustomEvent<DrillIntent>).detail;
    if (intent?.page === page) {
      takeDrill(page);
      handler(intent);
    }
  };
  window.addEventListener(DRILL_EVENT, listener);
  return () => window.removeEventListener(DRILL_EVENT, listener);
}
