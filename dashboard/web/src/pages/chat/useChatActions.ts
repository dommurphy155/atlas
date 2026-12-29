import { useCallback } from "react";
import { createDraft, emptySlot, type Slot } from "./slotState";
import type { Tab } from "./types";

/* New-chat actions extracted from Chat.tsx so the workspace
   component stays composition/render only.

   A new chat is a local DRAFT, not a session: it opens a tab with the
   greeting + composer but creates no backend row and no Sessions-list
   entry. The real session is created by useSend on the first message
   (see slotState drafts). Abandoned drafts leave nothing behind. */
type ChatActionsDeps = {
  activeAgent: string;
  displayOf: (agent: string) => string;
  setTabs: (f: (prev: Tab[]) => Tab[]) => void;
  setActiveTab: (id: string) => void;
  setSlotA: (s: Slot) => void;
};

export function useChatActions(deps: ChatActionsDeps) {
  const { activeAgent, displayOf, setTabs, setActiveTab, setSlotA } = deps;

  const newSession = useCallback(async (agentOverride?: string) => {
    const agent = agentOverride || activeAgent;
    if (!agent) return;
    const draft = createDraft(agent, displayOf(agent));
    setTabs((prev) => [
      { kind: "agent", id: draft.id, agent, label: draft.title, status: "idle" },
      ...prev,
    ]);
    setActiveTab(draft.id);
    setSlotA({ ...emptySlot(), sid: draft.id });
  }, [activeAgent, displayOf, setTabs, setActiveTab, setSlotA]);

  /* No password reauth once logged in (operator decision): terminal
     open/close and session delete run on session + CSRF alone. Kept as
     a pass-through so callers keep one shape. */
  const withReauth = useCallback(async <T,>(
    fn: (password: string) => Promise<T>,
    _promptTitle: string,
  ): Promise<T> => fn(""), []);

  return { newSession, withReauth };
}
