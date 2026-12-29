import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { api, asApiError, errorMessage } from "../../lib/api";
import type { Session, Tab } from "./types";
import { emptySlot, nextTabSeq, type Slot } from "./slotState";

export type TabsDeps = {
  tabs: Tab[];
  setTabs: Dispatch<SetStateAction<Tab[]>>;
  activeTab: string;
  setActiveTab: (id: string) => void;
  split: boolean;
  splitId: string;
  setSplitId: (id: string) => void;
  setSplit: (v: boolean) => void;
  focusedPane: "a" | "b";
  setFocusedPane: (p: "a" | "b") => void;
  setSplitPicker: (v: boolean) => void;
  sessions: Session[];
  slotRef: MutableRefObject<{ a: Slot; b: Slot }>;
  setSlotA: Dispatch<SetStateAction<Slot>>;
  setSlotB: Dispatch<SetStateAction<Slot>>;
  unsubscribe: (sid: string) => void;
  loadInto: (s: Session, slot: "a" | "b") => Promise<void>;
  loadIntoGuarded: (s: Session, slot: "a" | "b") => boolean;
  toast: (msg: string, tone?: "ok" | "warn" | "bad") => void;
  withReauth: <T>(fn: (password: string) => Promise<T>, promptTitle: string) => Promise<T>;
  termSinks: MutableRefObject<Map<string, (d: string) => void>>;
};

/* Module-level so the guard survives re-renders (useTabs runs per render). */
const closingTerminals = new Set<string>();

export function useTabs(d: TabsDeps) {
  const {
    tabs, setTabs, activeTab, setActiveTab, split, splitId, setSplitId,
    setSplit, focusedPane, setFocusedPane, setSplitPicker, sessions,
    slotRef, setSlotA, setSlotB, unsubscribe, loadInto, loadIntoGuarded,
    toast, withReauth, termSinks,
  } = d;
  function ensureTab(s: Session) {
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

  /* Clicking a session targets the FOCUSED pane. With split off that is
     always the left pane; with split on, the pane you last clicked into.
     `setFocusedPane` is called on pane click, so row clicks never surprise. */
  async function selectSession(s: Session) {
    // Guard FIRST: if this session already occupies the other pane, abort
    // entirely - no activeTab/splitId writes. (The evaluator reproduced the
    // old corruption: toast shown, but splitId was still overwritten and
    // the persisted split was silently lost on reload.)
    const targetSlot = split ? focusedPane : "a";
    if (!loadIntoGuarded(s, targetSlot)) return;
    ensureTab(s);
    if (!split || focusedPane === "a") setActiveTab(s.id);
    await loadInto(s, targetSlot);
    if (split && focusedPane === "b") setSplitId(s.id);
  }


  function removeTabLocal(id: string) {
    unsubscribe(id);
    setTabs((prev) => prev.filter((x) => x.id !== id));
    if (split && splitId === id) {
      closeSplit();
    }
    if (activeTab === id) {
      setActiveTab("");
      if (slotRef.current.a.sid === id) setSlotA(emptySlot());
      if (slotRef.current.b.sid === id) {
        setSlotB(emptySlot());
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

  /* Split model (rebuilt): ONE split concept, chat sessions only.
     - Entry: the "Split view" button (or a session row's "Open right" action)
       opens a picker inline; choosing a session loads it into the right pane.
       No click-history rituals, no hidden double-click gesture.
     - Panes: left is the active tab, right is splitId. A session can never
       occupy both (loadIntoGuarded). Focused pane receives row clicks.
     - Divider: draggable + keyboard (arrow keys on the separator).
     - Persistence: localStorage (tabs, splitId, ratio, focused pane). */
  function openSplitWith(right: Session) {
    const leftId = activeTab;
    const left = sessions.find((x) => x.id === leftId) || sessions[0];
    if (!left) {
      toast("Open a conversation first, then split.", "warn");
      return;
    }
    if (right.id === left.id) {
      toast(`"${right.title}" is already the left pane. Pick another session.`, "warn");
      setSplitPicker(false);
      return;
    }
    ensureTab(right);
    setActiveTab(left.id);
    setSplitId(right.id);
    setSplit(true);
    setFocusedPane("b");
    void loadInto(left, "a");
    void loadInto(right, "b");
  }

  function closeSplit() {
    if (slotRef.current.b.sid) unsubscribe(slotRef.current.b.sid);
    setSplit(false);
    setSplitId("");
    setSlotB(emptySlot());
    setFocusedPane("a");
  }

  function toggleSplit() {
    if (split) {
      closeSplit();
      return;
    }
    // No second session available -> say so instead of a silent dead click.
    const leftId = activeTab;
    const candidates = sessions.filter((x) => x.id !== leftId);
    if (!candidates.length) {
      toast("Open a second conversation to split the view.", "warn");
      return;
    }
    setSplitPicker(true);
  }


  return { ensureTab, selectSession, removeTabLocal, closeTab, openSplitWith, closeSplit, toggleSplit };
}
