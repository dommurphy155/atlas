import { useCallback } from "react";
import { asApiError } from "../../lib/api";
import { createDraft, emptySlot, type Slot } from "./slotState";
import type { Tab } from "./types";

/* New-chat and re-auth actions extracted from Chat.tsx so the workspace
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
  ask: (opts: {
    title: string; label?: string; placeholder?: string;
    secret?: boolean; confirmOnly?: boolean; confirm?: string;
  }) => Promise<string>;
};

export function useChatActions(deps: ChatActionsDeps) {
  const { activeAgent, displayOf, setTabs, setActiveTab, setSlotA, ask } = deps;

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
