import { useCallback } from "react";
import { api, errorMessage } from "../../lib/api";
import { Session, Tab } from "./types";
import { Slot, nextTabSeq } from "./slotState";

/* Title helper: first prompt becomes the session name (single-spaced,
   capped) so the sidebar reads like a conversation list. */
export function titleFromPrompt(prompt: string): string {
  return prompt.replace(/\s+/g, " ").trim().slice(0, 48) || "New session";
}

type SendDeps = {
  slotRef: { current: Record<"a" | "b", Slot> };
  setSlotA: (f: (prev: Slot) => Slot) => void;
  setSlotB: (f: (prev: Slot) => Slot) => void;
  sessions: Session[];
  setSessions: (f: (prev: Session[]) => Session[]) => void;
  setTabs: (f: (prev: Tab[]) => Tab[]) => void;
  setActiveTab: (id: string) => void;
  displayOf: (agent: string) => string;
  unsubscribe: (sid: string) => void;
  loadInto: (s: Session, slot: "a" | "b") => Promise<void>;
  loadSessions: (agent: string) => Promise<void>;
  activeAgent: string;
  lastMutationAt: { current: number };
  toast: (msg: string, kind?: "bad" | "ok") => void;
};

/* sendInto: optimistic bubble -> API send -> title adoption / history-row
   adoption follow-up. Extracted from Chat.tsx; behaviour unchanged. */
export function useSend(deps: SendDeps) {
  const {
    slotRef, setSlotA, setSlotB, sessions, setSessions, setTabs,
    setActiveTab, displayOf, unsubscribe, loadInto, loadSessions,
    activeAgent, lastMutationAt, toast,
  } = deps;

  const sendInto = useCallback(async (text: string, slot: "a" | "b") => {
      const cur = slotRef.current[slot];
      const sid = cur.sid;
      if (!sid) return;
      const set = slot === "a" ? setSlotA : setSlotB;
      // The optimistic bubble carries its own id so a failed send can remove
      // exactly this message from exactly this slot, even if the user switched
      // panes while the request was in flight.
      const localId = `u-${Date.now()}`;
      set((prev) => ({
        ...prev,
        messages: [
          ...prev.messages,
          {
            id: localId,
            session_id: sid,
            role: "user",
            content: text,
            ts: Date.now() / 1000,
          },
        ],
        streaming: "",
        activity: "Thinking…",
        busy: true,
      }));
      const titleFromPrompt = (prompt: string) =>
        prompt.replace(/\s+/g, " ").trim().slice(0, 48) || "New session";

      try {
        const r = await api.chatSend(sid, text);

        // A session created from the default title should adopt its first
        // prompt as a name, so the sidebar reads like a conversation list
        // instead of "claude session" repeated twenty times. Discovered rows
        // are not ours to rename, so only owned sessions get this treatment.
        const owned = sessions.find((x) => x.id === sid);
        if (owned && owned.source !== "history") {
          const isDefault =
            !owned.title || owned.title === `${owned.agent} session`;
          if (isDefault) {
            const title = titleFromPrompt(text);
            setSessions((prev) =>
              prev.map((x) => (x.id === sid ? { ...x, title } : x)),
            );
            setTabs((prev) =>
              prev.map((x) => (x.id === sid ? { ...x, label: title } : x)),
            );
            api.chatRename(sid, title).catch(() => {});
          }
        }

        if (r?.adopted && r.session_id && r.session_id !== sid) {
          // The backend adopted this history row; follow it to the owned id so
          // live status frames land on a session the UI is actually showing.
          const detail = await api.chatSession(r.session_id).catch(() => null);
          const adopted = detail?.session;
          if (adopted) {
            const title = titleFromPrompt(text);
            const isDefault =
              !adopted.title || adopted.title === `${adopted.agent} session`;
            if (isDefault) api.chatRename(adopted.id, title).catch(() => {});
            const s: Session = {
              ...adopted,
              title: isDefault ? title : adopted.title,
              display: displayOf(adopted.agent),
            };
            // The discovered row and its tab are the same conversation: replace
            // them with the owned row instead of leaving both in the list.
            lastMutationAt.current = Date.now();
            unsubscribe(sid);
            setSessions((prev) => [
              s,
              ...prev.filter((x) => x.id !== s.id && x.id !== sid),
            ]);
            setTabs((prev) => [
              ...prev.filter((t) => t.id !== sid && t.id !== s.id),
              {
                kind: "agent",
                id: s.id,
                agent: s.agent,
                label: s.title || `${s.agent}-${nextTabSeq()}`,
                status: s.status,
              },
            ]);
            setActiveTab(s.id);
            await loadInto(s, slot);
          } else {
            await loadSessions(activeAgent);
          }
        }
      } catch (e: unknown) {
        set((prev) => ({
          ...prev,
          messages: prev.messages.filter((m) => m.id !== localId),
          busy: false,
          activity: "",
          streaming: "",
        }));
        setSessions((prev) =>
          prev.map((s) => (s.id === sid ? { ...s, status: "failed" } : s)),
        );
        toast(`Send failed: ${errorMessage(e)}`, "bad");
      }
  }, [slotRef, setSlotA, setSlotB, sessions, setSessions, setTabs, setActiveTab, displayOf, unsubscribe, loadInto, loadSessions, activeAgent, lastMutationAt, toast]);

  return { sendInto };
}
