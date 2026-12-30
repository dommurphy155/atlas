// Persisted chat workspace (tabs / split panes) normalisation.
//
// localStorage is untrusted input: it can hold state written by an
// older build, a half-migrated shape, or a tab whose id never existed
// (e.g. a terminal row from the API without an id, persisted, then
// restored on refresh). Restoring it verbatim crashed Chat with
// "undefined is not an object (evaluating 'i.id.startsWith')" and
// trapped the user on the error boundary — every refresh re-read the
// same poisoned state. So: validate every field, drop/repair
// malformed entries, keep every valid tab/pane, and never throw.
import type { Tab } from "./types";
import { PANE_KEYS, type PaneKey } from "./slotState";

export type ChatState = {
  tabs: Tab[];
  activeTab: string;
  /* Extra pane session ids (panes b/c/d). Legacy split/splitId from
     the two-pane build migrates into a one-entry list on read. */
  panes: string[];
  ratio: number;
  focused: PaneKey;
};

export const EMPTY_CHAT_STATE: ChatState = {
  tabs: [],
  activeTab: "",
  panes: [],
  ratio: 0.5,
  focused: "a",
};

const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

const asString = (v: unknown): string => (typeof v === "string" ? v : "");

/* A usable tab/session id: non-empty string, not an unsent draft or a
   legacy pending placeholder (those resolve to nothing after reload). */
export function isRestorableId(id: unknown): id is string {
  return (
    typeof id === "string" &&
    id.length > 0 &&
    !id.startsWith("draft-") &&
    !id.startsWith("pending-")
  );
}

function normaliseTab(raw: unknown): Tab | null {
  if (!isRecord(raw)) return null;
  const { kind, id } = raw;
  if (kind !== "agent" && kind !== "terminal") return null;
  if (!isRestorableId(id)) return null;
  const status = asString(raw.status) || undefined;
  if (kind === "terminal") {
    return {
      kind,
      id,
      agent: "",
      label: asString(raw.label) || "Terminal",
      status,
      cwd: asString(raw.cwd) || undefined,
      forSession: asString(raw.forSession) || undefined,
    };
  }
  const agent = asString(raw.agent);
  if (!agent) return null; // agent tab without an agent can never load
  return {
    kind,
    id,
    agent,
    label: asString(raw.label) || agent,
    status,
  };
}

/* Turn whatever was persisted (any build, any shape) into a workspace
   Chat can render. Valid tabs/panes survive in order; malformed,
   duplicate, draft and dangling entries are dropped; the active tab
   and focused pane are repaired to point at something real. */
export function normaliseChatState(raw: unknown): ChatState {
  if (!isRecord(raw) || !Array.isArray(raw.tabs)) return { ...EMPTY_CHAT_STATE };

  const tabs: Tab[] = [];
  const seen = new Set<string>();
  for (const entry of raw.tabs) {
    const tab = normaliseTab(entry);
    if (!tab || seen.has(tab.id)) continue;
    seen.add(tab.id);
    tabs.push(tab);
  }

  const activeTab =
    typeof raw.activeTab === "string" && seen.has(raw.activeTab)
      ? raw.activeTab
      : tabs[0]?.id || "";

  const rawPanes: unknown[] = Array.isArray(raw.panes)
    ? raw.panes
    : raw.split && typeof raw.splitId === "string"
      ? [raw.splitId]
      : [];
  const panes: string[] = [];
  for (const id of rawPanes) {
    if (!isRestorableId(id)) continue;
    if (id === activeTab || !seen.has(id) || panes.includes(id)) continue;
    panes.push(id);
    if (panes.length >= 3) break;
  }

  const ratio =
    typeof raw.ratio === "number" &&
    Number.isFinite(raw.ratio) &&
    raw.ratio >= 0.15 &&
    raw.ratio <= 0.85
      ? raw.ratio
      : 0.5;

  const focused =
    typeof raw.focused === "string" &&
    (PANE_KEYS as string[]).includes(raw.focused) &&
    PANE_KEYS.indexOf(raw.focused as PaneKey) <= panes.length
      ? (raw.focused as PaneKey)
      : "a";

  return { tabs, activeTab, panes, ratio, focused };
}

export function parseChatState(raw: string | null): ChatState {
  if (!raw) return { ...EMPTY_CHAT_STATE };
  try {
    return normaliseChatState(JSON.parse(raw));
  } catch {
    return { ...EMPTY_CHAT_STATE };
  }
}
