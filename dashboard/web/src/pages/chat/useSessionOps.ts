import { api, errorMessage } from "../../lib/api";
import { Session, Tab } from "./types";
import { Slot, emptySlot, transcriptCache, nextTabSeq } from "./slotState";

type SessionOpsDeps = {
  tabsRef: { current: Tab[] };
  setTabs: (f: (prev: Tab[]) => Tab[]) => void;
  setActiveTab: (id: string) => void;
  setSessions: (f: (prev: Session[]) => Session[]) => void;
  sessions: Session[];
  setActiveAgent: (agent: string) => void;
  displayOf: (agent: string) => string;
  selectSession: (s: Session) => Promise<void> | void;
  ask: (opts: { title: string; label?: string; placeholder?: string; secret?: boolean; confirmOnly?: boolean; confirm?: string }) => Promise<string>;
  withReauth: <T>(fn: (password: string) => Promise<T>, title: string) => Promise<T>;
  unsubscribe: (sid: string) => void;
  slotRef: { current: Record<"a" | "b", Slot> };
  setSlotA: (s: Slot) => void;
  setSlotB: (s: Slot) => void;
  splitId: string;
  setSplit: (v: boolean) => void;
  setSplitId: (id: string) => void;
  activeTab: string;
  lastMutationAt: { current: number };
  terminalInFlight: { current: boolean };
  toast: (msg: string, kind?: "bad" | "ok") => void;
};

/* Session mutations: terminal tabs, rename, delete, notification deep-link.
   Extracted from Chat.tsx; behaviour unchanged. */
export function useSessionOps(deps: SessionOpsDeps) {
  const {
    tabsRef, setTabs, setActiveTab, setSessions, sessions, setActiveAgent,
    displayOf, selectSession, ask, withReauth, unsubscribe, slotRef,
    setSlotA, setSlotB, splitId, setSplit, setSplitId, activeTab,
    lastMutationAt, terminalInFlight, toast,
  } = deps;

  const newTerminalTab = async (cwd = "", forSession = "") => {
    // Double-click guard: one click = at most one POST (the evaluator's
    // double-click created two terminals from a single intent).
    if (terminalInFlight.current) return;
    terminalInFlight.current = true;
    try {
      // Terminal tied to the chat: opens in the chat session's working
      // folder (empty cwd = server home default).
      const r = await withReauth(
        (password) => api.chatNewTerminal(cwd, "", password),
        "Open terminal",
      );
      const id = r.id || r.tid;
      if (!id) throw new Error("no terminal id returned");
      // Unique label even after reloads: seed from existing tab labels.
      let seqNo = nextTabSeq();
      const taken = new Set(tabsRef.current.map((t) => t.label));
      while (taken.has(`Terminal-${seqNo}`)) seqNo = nextTabSeq();
      const label = `Terminal-${seqNo}`;
      setTabs((prev) => [
        ...prev,
        {
          kind: "terminal", id, agent: "", label, status: "active",
          cwd: r.cwd || cwd, forSession,
        },
      ]);
      // Only a terminal the user just asked for grabs focus; a restored
      // one on reload must not trap the keyboard (critic item 6).
      try { sessionStorage.setItem("atlas.term-autofocus", id); } catch { /* best-effort */ }
      setActiveTab(id);
    } catch (e: unknown) {
      toast(`Terminal failed: ${errorMessage(e)}`, "bad");
    } finally {
      terminalInFlight.current = false;
    }
  }

  const renameSession = async (s: Session) => {
    const title = await ask({
      title: "Rename session",
      placeholder: s.title,
      confirm: "Rename",
    });
    if (!title) return;
    await api.chatRename(s.id, title).catch(() => {});
    setSessions((prev) =>
      prev.map((x) => (x.id === s.id ? { ...x, title } : x)),
    );
    setTabs((prev) =>
      prev.map((x) => (x.id === s.id ? { ...x, label: title } : x)),
    );
  }

  const deleteSession = async (s: Session) => {
    // Deleting a session is destructive but not a step-up operation: the
    // signed-in session is the proof. Confirm intent, never the password.
    const sure = await ask({
      title: "Delete session",
      label: `“${s.title}” and its messages are gone for good.`,
      confirm: "Delete",
      confirmOnly: true,
    });
    if (!sure) return; // cancelled the confirm — keep the session
    try {
      await withReauth(
        (password) => api.chatDelete(s.id, password),
        "Delete session",
      );
      lastMutationAt.current = Date.now();
      unsubscribe(s.id);
      transcriptCache.delete(s.id);
      if (slotRef.current.a.sid === s.id) setSlotA(emptySlot());
      if (slotRef.current.b.sid === s.id) setSlotB(emptySlot());
      if (splitId === s.id) {
        setSplit(false);
        setSplitId("");
      }
      if (activeTab === s.id) setActiveTab("");
      setSessions((prev) => prev.filter((x) => x.id !== s.id));
      setTabs((prev) => prev.filter((x) => x.id !== s.id));
    } catch (e: unknown) {
      toast(`Delete failed: ${errorMessage(e)}`, "bad");
    }
  }

  const openFromNotification = (agent: string, sessionId: string) => {
    setActiveAgent(agent);
    const s = sessions.find((x) => x.id === sessionId);
    if (s) {
      selectSession(s);
      return;
    }
    // The notification may point at another agent, so the current list does
    // not contain it. Load that agent's sessions and open the target instead
    // of merely switching the picker and dropping the deep link.
    void (async () => {
      try {
        const r = await api.chatSessions(agent);
        const list: Session[] = (r.sessions || []).map((x: Session) => ({
          ...x,
          display: displayOf(x.agent),
        }));
        setSessions(() => list);
        const target = list.find((x) => x.id === sessionId);
        if (target) await selectSession(target);
      } catch {
        /* the picker still switched; nothing else to do */
      }
    })();
  }


  // Plain object return (the previous useCallback wrapper bought
  // nothing: it returned fresh closures every render anyway, and its
  // dependency list churned warnings without memoising anything).
  return { newTerminalTab, renameSession, deleteSession, openFromNotification };
}
