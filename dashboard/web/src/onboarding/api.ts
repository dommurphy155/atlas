/* Onboarding backend client + localStorage fallback.
 *
 * Contract (dashboard/api/routers/onboarding.py; everything here still
 * degrades gracefully if the endpoint is absent, e.g. an older backend):
 *   GET  /api/onboarding -> { onboarding_complete: boolean,
 *                             selected_agents: string[],
 *                             selected_providers: string[], …catalogues }
 *   POST /api/onboarding/selections -> { agents, providers }
 *   POST /api/onboarding/complete   -> { agents, providers, skipped };
 *                           skipped completes with whatever (possibly
 *                           empty) selection exists, otherwise
 *                           completion requires >=1 agent + provider.
 *                           Extra fields are rejected (extra="forbid").
 *
 * A missing/failing endpoint never blocks the dashboard: the gate falls
 * back to localStorage, and completion is always recorded locally first.
 * This deliberately does NOT use lib/api's req(): its 401 handler reloads
 * the page, which must never fire from a best-effort onboarding probe. */
import { BASE, csrfToken } from "../lib/api";

export interface OnboardingSelections {
  agents: string[];
  providers: string[];
}

export interface OnboardingRemote extends OnboardingSelections {
  /** true/false when the backend answered; null when there is no usable
   *  onboarding endpoint (404, network error, timeout, bad payload). */
  completed: boolean | null;
}

const LS_DONE = "atlas.onboarding.completed";
const LS_SELECTIONS = "atlas.onboarding.selections";
const TIMEOUT_MS = 3500;

export function localCompleted(): boolean {
  try {
    return localStorage.getItem(LS_DONE) === "1";
  } catch {
    return false;
  }
}

export function localSelections(): OnboardingSelections {
  try {
    const raw = JSON.parse(localStorage.getItem(LS_SELECTIONS) || "{}");
    return {
      agents: asIdList(raw?.agents),
      providers: asIdList(raw?.providers),
    };
  } catch {
    return { agents: [], providers: [] };
  }
}

export function markLocalComplete(sel: OnboardingSelections): void {
  try {
    localStorage.setItem(LS_DONE, "1");
    localStorage.setItem(LS_SELECTIONS, JSON.stringify(sel));
  } catch {
    /* best-effort: private mode / quota must not trap the user */
  }
}

export function saveLocalSelections(sel: OnboardingSelections): void {
  try {
    localStorage.setItem(LS_SELECTIONS, JSON.stringify(sel));
  } catch {
    /* best-effort */
  }
}

function asIdList(v: unknown): string[] {
  if (!Array.isArray(v)) return [];
  return v
    .map((x) =>
      typeof x === "string"
        ? x
        : x && typeof x === "object"
          ? String((x as { id?: unknown; name?: unknown }).id ??
                 (x as { name?: unknown }).name ?? "")
          : "",
    )
    .filter(Boolean);
}

async function call(path: string, init: RequestInit = {}): Promise<unknown> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    const method = (init.method || "GET").toUpperCase();
    const headers: Record<string, string> = {};
    if (method !== "GET") headers["x-csrf-token"] = csrfToken();
    if (init.body) headers["content-type"] = "application/json";
    const res = await fetch(`${BASE}/api${path}`, {
      ...init,
      headers,
      credentials: "include",
      signal: controller.signal,
      // Completion POSTs fire as the overlay closes; keepalive lets the
      // request finish even if the user immediately navigates away.
      keepalive: method !== "GET",
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const raw = await res.text();
    return raw ? JSON.parse(raw) : {};
  } finally {
    clearTimeout(timeout);
  }
}

/** Probe the backend. Never throws; completed=null means "no endpoint,
 *  use localStorage". Reads the real payload (onboarding_complete +
 *  selected_*); the agents/providers catalogue arrays in the same payload
 *  are NOT selections, so they are only consulted via their `selected`
 *  flags when selected_* are absent. */
export async function fetchOnboarding(): Promise<OnboardingRemote> {
  try {
    const body = (await call("/onboarding")) as Record<string, unknown>;
    const flag = ["onboarding_complete", "completed", "complete"]
      .map((k) => body?.[k])
      .find((v) => typeof v === "boolean");
    if (typeof flag !== "boolean")
      return { completed: null, agents: [], providers: [] };
    const fromCatalogue = (v: unknown): string[] =>
      Array.isArray(v)
        ? v
            .filter(
              (x) =>
                x && typeof x === "object" &&
                (x as { selected?: unknown }).selected === true,
            )
            .map((x) => String((x as { id?: unknown }).id ?? ""))
            .filter(Boolean)
        : [];
    const agents = asIdList(body.selected_agents);
    const providers = asIdList(body.selected_providers);
    return {
      completed: flag,
      agents: agents.length ? agents : fromCatalogue(body.agents),
      providers: providers.length
        ? providers
        : fromCatalogue(body.providers),
    };
  } catch {
    return { completed: null, agents: [], providers: [] };
  }
}

function post(path: string, body: Record<string, unknown>): void {
  void call(path, {
    method: "POST",
    body: JSON.stringify(body),
  }).catch(() => undefined);
}

/** Fire-and-forget: selections are also carried by the completion POST,
 *  so a missing backend loses nothing. */
export function postSelections(sel: OnboardingSelections): void {
  post("/onboarding/selections", {
    agents: sel.agents,
    providers: sel.providers,
  });
}

/** Fire-and-forget: localStorage is written by the caller first, so a
 *  missing backend never re-shows onboarding on this browser. Skip goes
 *  through /complete with skipped:true so the backend completes even
 *  with empty selections (deselect-everything then Skip); Finish sends
 *  its selections with skipped:false. An empty side also forces
 *  skipped:true — Finish can't be reached empty (both steps disable
 *  Continue), so that only covers syncing a local skip-completion the
 *  backend doesn't know about yet, which must not 400 and re-show. */
export function postComplete(
  sel: OnboardingSelections,
  skipped: boolean,
): void {
  post("/onboarding/complete", {
    agents: sel.agents,
    providers: sel.providers,
    skipped: skipped || !sel.agents.length || !sel.providers.length,
  });
}
