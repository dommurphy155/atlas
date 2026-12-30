import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { api, asApiError, errorMessage } from "../../lib/api";
import type { Session, Tab } from "./types";
import {
  emptySlot, maxPanesForWidth, nextTabSeq, PANE_KEYS,
  type PaneKey, type Slot,
} from "./slotState";

export type TabsDeps = {
  tabs: Tab[];
  setTabs: Dispatch<SetStateAction<Tab[]>>;
  activeTab: string;
  setActiveTab: (id: string) => void;
  /* Extra panes beyond the main one (pane a = activeTab). Pane keys
     b/c/d map to extraPanes[0..2]; total panes = 1 + extraPanes.length. */
  extraPanes: string[];
  setExtraPanes: Dispatch<SetStateAction<string[]>>;
  focusedPane: PaneKey;
  setFocusedPane: (p: PaneKey) => void;
  setSplitPicker: (v: boolean) => void;
  slotRef: MutableRefObject<Record<PaneKey, Slot>>;
  setSlot: (key: PaneKey) => Dispatch<SetStateAction<Slot>>;
  unsubscribe: (sid: string) => void;
  loadInto: (s: Session, slot: PaneKey) => Promise<void>;
  loadIntoGuarded: (s: Session, slot: PaneKey) => boolean;
  toast: (msg: string, tone?: "ok" | "warn" | "bad") => void;
  withReauth: <T>(fn: (password: string) => Promise<T>, promptTitle: string) => Promise<T>;
  termSinks: MutableRefObject<Map<string, (d: string) => void>>;
};

/* Module-level so the guard survives re-renders (useTabs runs per render). */
const closingTerminals = new Set<string>();

export function useTabs(d: TabsDeps) {
  const {
    tabs, setTabs, activeTab, setActiveTab, extraPanes, setExtraPanes,
    focusedPane, setFocusedPane, setSplitPicker,
    slotRef, setSlot, unsubscribe, loadInto, loadIntoGuarded,
    toast, withReauth, termSinks,
  } = d;

  const paneIds = [activeTab, ...extraPanes].filter(Boolean);
  const paneCount = Math.max(1, paneIds.length);

  function ensureTab(s: Session) {
    if (!s || typeof s.id !== "string" || !s.id) return;
    setTabs((prev) => {
      if (prev.find((t) => t.id === s.id)) return prev;
      return [
        ...prev,
        {
          kind: "agent",
          id: s.id,
          agent: s.agent,
          label: s.title || `${s.agent}-${nextTabSeq()}`,
          status: s.status,
        },
      ];
    });
  }

  /* Clicking a session targets the FOCUSED pane. With one pane that is
     always pane a; with several, the pane you last clicked into. A
     session already open in another pane just focuses that pane
     (loadIntoGuarded), whatever agent it belongs to. */
  async function selectSession(s: Session) {
    const targetSlot = paneCount > 1 ? focusedPane : "a";
    if (!loadIntoGuarded(s, targetSlot)) return;
    ensureTab(s);
    if (targetSlot === "a") setActiveTab(s.id);
    else {
      const idx = PANE_KEYS.indexOf(targetSlot) - 1;
      setExtraPanes((prev) => prev.map((id, i) => (i === idx ? s.id : id)));
    }
    await loadInto(s, targetSlot);
  }

  /* Remove the pane at `index` (0 = main). Remaining panes shift left
     with their slot contents, so a stream never lands in the wrong
     conversation; closing the main pane promotes the next one. */
  function closePaneAt(index: number) {
    if (paneCount <= 1) return;
    const ids = [activeTab, ...extraPanes];
    const removed = ids[index];
    if (removed) unsubscribe(removed);
    const nextIds = ids.filter((_, i) => i !== index);
    const slots = PANE_KEYS.map((k) => slotRef.current[k]);
    const nextSlots = slots.filter((_, i) => i !== index);
    PANE_KEYS.forEach((k, i) => setSlot(k)(nextSlots[i] ?? emptySlot()));
    setActiveTab(nextIds[0] || "");
    setExtraPanes(nextIds.slice(1));
    setFocusedPane(PANE_KEYS[Math.min(index, nextIds.length - 1)] || "a");
  }

  function closePane(key: PaneKey) {
    closePaneAt(PANE_KEYS.indexOf(key));
  }

  /* Rearrange: swap a pane with its neighbour (slots move with ids). */
  function movePane(key: PaneKey, dir: -1 | 1) {
    const i = PANE_KEYS.indexOf(key);
    const j = i + dir;
    if (j < 0 || j >= paneCount) return;
    const ids = [activeTab, ...extraPanes];
    [ids[i], ids[j]] = [ids[j], ids[i]];
    const a = slotRef.current[PANE_KEYS[i]];
    const b = slotRef.current[PANE_KEYS[j]];
    setSlot(PANE_KEYS[i])(b);
    setSlot(PANE_KEYS[j])(a);
    setActiveTab(ids[0] || "");
    setExtraPanes(ids.slice(1));
    setFocusedPane(PANE_KEYS[j]);
  }

  function removeTabLocal(id: string) {
    unsubscribe(id);
    setTabs((prev) => prev.filter((x) => x.id !== id));
    const idx = [activeTab, ...extraPanes].indexOf(id);
    if (idx > 0) {
      closePaneAt(idx);
      return;
    }
    if (activeTab === id) {
      if (extraPanes.length) {
        closePaneAt(0);
      } else {
        setActiveTab("");
        if (slotRef.current.a.sid === id) setSlot("a")(emptySlot());
      }
    }
  }

  // One close in flight per terminal: double-clicking the × used to fire
  // two DELETEs and stack two identical error toasts.
  function closeTab(id: string) {
    const t = tabs.find((x) => x.id === id);
    if (t?.kind !== "terminal") {
      removeTabLocal(id);
      return;
    }
    if (closingTerminals.has(id)) return;
    closingTerminals.add(id);
    void (async () => {
      try {
        await withReauth(
          (password) => api.chatDeleteTerminal(id, password),
          "Close terminal",
        );
        termSinks.current.delete(id);
        removeTabLocal(id);
      } catch (e: unknown) {
        // 404 = the PTY is already gone server-side. Terminal tabs are
        // persisted in localStorage but PTYs are in-memory, so after a
        // dashboard restart a restored tab points at nothing — closing it
        // must succeed locally, not toast forever and trap the tab.
        if (asApiError(e).status === 404) {
          termSinks.current.delete(id);
          removeTabLocal(id);
          return;
        }
        // User dismissed the password prompt — not an error.
        if (errorMessage(e) === "cancelled") return;
        toast(`Could not close terminal: ${errorMessage(e)}`, "bad");
      } finally {
        closingTerminals.delete(id);
      }
    })();
  }

  /* Split model: up to four panes, any agents mixed. The main pane is
     the active tab; added panes are extraPanes. Adding NEVER looks the
     main session up in the current agent's list — that was the
     cross-agent bug: switch pill to Hermes, pick its session, and the
     "left pane" fallback resolved to that same Hermes session, so it
     refused with "already the left pane". The only refusal now is a
     session genuinely already open in a pane, or the screen cap. */
  function addPane(session: Session) {
    setSplitPicker(false);
    if (paneIds.includes(session.id)) {
      const idx = paneIds.indexOf(session.id);
      setFocusedPane(PANE_KEYS[idx] || "a");
      toast(`"${session.title}" is already open in a pane.`, "warn");
      return;
    }
    const cap = maxPanesForWidth(window.innerWidth);
    if (paneCount >= cap) {
      toast(
        cap < 4
          ? `${cap} panes max on this screen — widen or rotate for more.`
          : "Four panes max — close one to add another.",
        "warn",
      );
      return;
    }
    ensureTab(session);
    const key = PANE_KEYS[paneCount];
    setExtraPanes((prev) => [...prev, session.id]);
    setFocusedPane(key);
    void loadInto(session, key);
  }

  /* Split View button: open the picker to add a pane (switch agent
     pills while it is open to pick from another agent). At the cap,
     say so instead of a silent dead click. Closing panes is the × on
     each pane bar. */
  function toggleSplit() {
    const cap = maxPanesForWidth(window.innerWidth);
    if (paneCount >= cap) {
      toast(
        cap < 4
          ? `${cap} panes max on this screen — widen or rotate for more.`
          : "Four panes max — close one to add another.",
        "warn",
      );
      return;
    }
    if (!activeTab) {
      toast("Open a conversation first, then split.", "warn");
      return;
    }
    setSplitPicker(true);
  }

  return {
    ensureTab, selectSession, removeTabLocal, closeTab,
    addPane, closePane, movePane, toggleSplit, paneCount,
  };
}
