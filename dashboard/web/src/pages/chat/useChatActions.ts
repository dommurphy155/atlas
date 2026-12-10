import { useCallback } from "react";
import { api, errorMessage, asApiError } from "../../lib/api";
import { useToast } from "../../components/Toast";
import { emptySlot, nextTabSeq, type Slot } from "./slotState";
import type { Session } from "./types";

/* Session-creation and re-auth actions extracted from Chat.tsx so the
   workspace component stays composition/render only. Behaviour is
   unchanged: paint-first optimistic tab, swap-in on create, and
   403-password-confirmation retry-once via the prompt queue. */
type ChatActionsDeps = {
  activeAgent: string;
  displayOf: (agent: string) => string;
  setTabs: (f: (prev: import("./types").Tab[]) => import("./types").Tab[]) => void;
  setActiveTab: (id: string) => void;
  setSlotA: (s: Slot) => void;
  setBusy: (b: boolean) => void;
  setSessions: (f: (prev: Session[]) => Session[]) => void;
  loadInto: (s: Session, slot: "a" | "b") => Promise<void>;
  settlePrompt: (v: string) => void;
  ask: (opts: {
    title: string; label?: string; placeholder?: string;
    secret?: boolean; confirmOnly?: boolean; confirm?: string;
  }) => Promise<string>;
  lastMutationAt: { current: number };
};

export function useChatActions(deps: ChatActionsDeps) {
  const toast = useToast();
  const {
    activeAgent, displayOf, setTabs, setActiveTab, setSlotA, setBusy,
    setSessions, loadInto, settlePrompt, ask, lastMutationAt,
  } = deps;

  const newSession = useCallback(async (agentOverride?: string) => {
    const agent = agentOverride || activeAgent;
    if (!agent) return;
    // Paint first, load behind. The tab and its spinner are on screen in the
    // same frame as the click; a slow agent CLI must never feel like a freeze.
    const localId = `pending-${Date.now()}`;
    const label = `New ${displayOf(agent)} session`;
    setTabs((prev) => [
      { kind: "agent", id: localId, agent, label, status: "active" },
      ...prev,
    ]);
    setActiveTab(localId);
    setSlotA({
      ...emptySlot(),
      sid: localId,
      busy: true,
      activity: "Starting…",
    });
    setBusy(true);
    try {
      const r = await api.chatNewSession(agent);
      const s: Session = { ...r.session, display: displayOf(agent) };
      lastMutationAt.current = Date.now();
      setSessions((prev) => [s, ...prev]);
      // Swap the placeholder tab for the real session, keeping its position.
      setTabs((prev) =>
        prev.map((t) =>
          t.id === localId
            ? {
                kind: "agent",
                id: s.id,
                agent: s.agent,
                label: s.title || `${s.agent}-${nextTabSeq()}`,
                status: s.status,
              }
            : t,
        ),
      );
      setActiveTab(s.id);
      await loadInto(s, "a");
    } catch (e: unknown) {
      setTabs((prev) => prev.filter((t) => t.id !== localId));
      setSlotA(emptySlot());
      setActiveTab("");
      settlePrompt("");
      toast(`Could not create session: ${errorMessage(e)}`, "bad");
    } finally {
      setBusy(false);
    }
  }, [activeAgent, displayOf, setTabs, setActiveTab, setSlotA, setBusy,
      setSessions, loadInto, settlePrompt, lastMutationAt, toast]);

  /* Terminal open/close and session delete are step-up gated server-side
     (a recent password verification satisfies it). When the 15-minute window
     has lapsed the API answers 403 "password confirmation required" — prompt
     for the password here and retry once, instead of dead-ending on a toast. */
  const withReauth = useCallback(async <T,>(
    fn: (password: string) => Promise<T>,
    promptTitle: string,
  ): Promise<T> => {
    try {
      return await fn("");
    } catch (e: unknown) {
      const apiErr = asApiError(e);
      if (apiErr.status !== 403 || !/password confirmation/i.test(apiErr.message)) throw apiErr;
      const pw = await ask({
        title: promptTitle,
        label: "Confirm your password to continue.",
        secret: true,
        confirm: "Confirm",
      });
      if (!pw) throw new Error("cancelled");
      return fn(pw);
    }
  }, [ask]);

  return { newSession, withReauth };
}
