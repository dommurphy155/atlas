import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { api, errorMessage } from "../../lib/api";
import type { ChatEvent, Message, Session } from "./types";
import { emptySlot, loading, transcriptCache, type Slot } from "./slotState";

export type SlotOpsDeps = {
  setSlotA: Dispatch<SetStateAction<Slot>>;
  setSlotB: Dispatch<SetStateAction<Slot>>;
  setPaneErrors: Dispatch<SetStateAction<Partial<Record<"a" | "b", string>>>>;
  slotRef: MutableRefObject<{ a: Slot; b: Slot }>;
  subscribe: (sid: string, after?: number) => void;
  unsubscribe: (sid: string) => void;
  toast: (msg: string, tone?: "ok" | "warn" | "bad") => void;
  setFocusedPane: (pane: "a" | "b") => void;
};

export function useSlotOps(d: SlotOpsDeps) {
  const { setSlotA, setSlotB, setPaneErrors, slotRef, subscribe, unsubscribe, toast, setFocusedPane } = d;
  async function fetchTranscript(s: Session) {
    // Discovered transcripts live on disk, not in Atlas's DB, so the backend
    // needs the agent name to find them. `source` is what the list carries;
    // `history` only appears on a detail response.
    const r = await api.chatSession(
      s.id,
      s.history || s.source === "history" ? s.agent : "",
    );
    const data = {
      messages: (r.messages || []) as Message[],
      events: (r.events || []) as ChatEvent[],
    };
    transcriptCache.set(s.id, data);
    loading.delete(s.id);
    return data;
  }

  function prefetch(s: Session) {
    if (loading.has(s.id)) return;
    loading.add(s.id);
    void fetchTranscript(s).catch(() => loading.delete(s.id));
  }

  function loadIntoGuarded(s: Session, slot: "a" | "b"): boolean {
    // One session can never occupy both panes: the normal row-click path
    // used to duplicate it (silent split corruption). Refuse loudly.
    const other = slot === "a" ? slotRef.current.b : slotRef.current.a;
    if (other.sid === s.id) {
      toast(`"${s.title}" is already open in the other pane.`, "warn");
      setFocusedPane(slot);
      return false;
    }
    return true;
  }

  async function loadInto(s: Session, slot: "a" | "b") {
    if (!loadIntoGuarded(s, slot)) return;
    const set = slot === "a" ? setSlotA : setSlotB;
    const prevSid = slotRef.current[slot].sid;
    if (prevSid && prevSid !== s.id) {
      // Detach the previous occupant so reconnects stop resubscribing it
      // (wanted-map hygiene) and its frames stop arriving.
      unsubscribe(prevSid);
    }
    setPaneErrors((prev) => ({ ...prev, [slot]: "" }));
    // Paint the cached transcript immediately, then refresh in place — one
    // request, never the duplicate the old prefetch-then-fetch path made.
    const cached = transcriptCache.get(s.id);
    set({
      ...emptySlot(),
      sid: s.id,
      busy: s.status === "active",
      messages: cached?.messages ?? [],
      events: cached?.events ?? [],
    });
    subscribe(s.id, 0);
    loading.add(s.id);
    try {
      const data = await fetchTranscript(s);
      set((prev) =>
        prev.sid === s.id
          ? { ...prev, messages: data.messages, events: data.events }
          : prev,
      );
    } catch (e: unknown) {
      loading.delete(s.id);
      setPaneErrors((prev) => ({
        ...prev,
        [slot]: `Could not load this conversation: ${errorMessage(e)}`,
      }));
    }
  }


  return { fetchTranscript, prefetch, loadIntoGuarded, loadInto };
}
