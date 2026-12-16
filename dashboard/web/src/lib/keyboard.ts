/* Pure keyboard helpers shared by palette / nav / session list.
   Kept DOM-free so node tests can pin the ranking + roving maths. */

export type PaletteCandidate = {
  id: string;
  label: string;
  action: string;
  /** Leaf label, e.g. "Models & Routing" (label carries group context). */
  sectionLabel?: string;
  /** Group label, e.g. "System Settings". */
  destinationLabel?: string;
};

function matchScore(c: PaletteCandidate, needle: string): number | null {
  const fields = [
    c.sectionLabel || "",
    c.destinationLabel || "",
    c.label,
    c.id,
  ].map((s) => s.toLowerCase());
  if (fields.some((f) => f === needle)) return 0; // exact page/group/id
  if (fields.some((f) => f.startsWith(needle))) return 1;
  // Word-boundary prefix ("settings" in "System Settings · …").
  if (fields.some((f) => f.split(/[^a-z0-9]+/).some((w) => w.startsWith(needle))))
    return 2;
  if (fields.some((f) => f.includes(needle))) return 3;
  return null;
}

/**
 * Rank palette results: best textual match first, and a PAGE always
 * outranks an ACTION at the same match quality. Typing "chat" + Enter
 * must open Chat (not create a session) and "settings" + Enter must
 * open System Settings (not run doctor); typing "doctor" still finds
 * the action because no page matches it. Empty query: pages first,
 * actions after — Enter on a fresh palette never executes anything.
 */
export function rankPalette<T extends PaletteCandidate>(
  items: T[],
  query: string,
): T[] {
  const needle = query.trim().toLowerCase();
  const scored = items
    .map((item, order) => ({
      item,
      order,
      score: needle ? matchScore(item, needle) : 0,
    }))
    .filter((x) => x.score !== null);
  scored.sort((a, b) => {
    if (a.score !== b.score) return (a.score ?? 99) - (b.score ?? 99);
    const aAction = a.item.action ? 1 : 0;
    const bAction = b.item.action ? 1 : 0;
    if (aAction !== bAction) return aAction - bAction;
    return a.order - b.order;
  });
  return scored.map((x) => x.item);
}

/** Next index for roving-tabindex lists; -1 when the key is not ours. */
export function rovingIndex(
  key: string,
  current: number,
  count: number,
  orientation: "vertical" | "horizontal" = "vertical",
): number {
  if (count <= 0) return -1;
  const nextKey = orientation === "vertical" ? "ArrowDown" : "ArrowRight";
  const prevKey = orientation === "vertical" ? "ArrowUp" : "ArrowLeft";
  if (key === nextKey) return current < 0 ? 0 : (current + 1) % count;
  if (key === prevKey)
    return current < 0 ? count - 1 : (current - 1 + count) % count;
  if (key === "Home") return 0;
  if (key === "End") return count - 1;
  return -1;
}

const FOCUSABLE =
  'button:not(:disabled), input:not(:disabled), select:not(:disabled), ' +
  'textarea:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])';

export function focusablesIn(container: HTMLElement | null): HTMLElement[] {
  if (!container) return [];
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
    (el) => el.offsetParent !== null || el === document.activeElement,
  );
}

/**
 * Focus trap for aria-modal dialogs: Tab/Shift+Tab wrap inside, and if
 * focus somehow sits outside (body after a re-render, a disabled
 * control) Tab pulls it back in instead of wandering the page behind
 * the scrim. Returns true when the event was consumed.
 */
export function trapTab(
  e: KeyboardEvent,
  container: HTMLElement | null,
): boolean {
  if (e.key !== "Tab" || !container) return false;
  const items = focusablesIn(container);
  if (!items.length) {
    e.preventDefault();
    container.focus?.();
    return true;
  }
  const idx = items.indexOf(document.activeElement as HTMLElement);
  if (idx === -1) {
    e.preventDefault();
    (e.shiftKey ? items[items.length - 1] : items[0]).focus();
    return true;
  }
  if (e.shiftKey && idx === 0) {
    e.preventDefault();
    items[items.length - 1].focus();
    return true;
  }
  if (!e.shiftKey && idx === items.length - 1) {
    e.preventDefault();
    items[0].focus();
    return true;
  }
  return false;
}
