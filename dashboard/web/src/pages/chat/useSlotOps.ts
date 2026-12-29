import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { api, errorMessage } from "../../lib/api";
import type { ChatEvent, Message, Session } from "./types";
import { emptySlot, loading, transcriptCache, type Slot } from "./slotState";

export type SlotOpsDeps = {
  sessionsRef: MutableRefObject<Session[]>;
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
  const { sessionsRef, setSlotA, setSlotB, setPaneErrors, slotRef, subscribe, unsubscribe, toast, setFocusedPane } = d;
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
      // Only banner the pane if it still shows THIS session: a slow
      // failure landing after the user switched panes attached the
      // error to the wrong conversation.
      if (slotRef.current[slot].sid === s.id) {
        setPaneErrors((prev) => ({
          ...prev,
          [slot]: `Could not load this conversation: ${errorMessage(e)}`,
        }));
      }
    }
  }



  async function reload(sid: string, key: "a" | "b", atSeqOrAgent?: number | string, maybeAgent?: string) {
    const atSeq = typeof atSeqOrAgent === "number" ? atSeqOrAgent : undefined;
    const agent = maybeAgent || (typeof atSeqOrAgent === "string" ? atSeqOrAgent : "");
    try {
      const row = sessionsRef.current.find((x) => x.id === sid);
      const r = await api.chatSession(
        sid,
        agent || (row && (row.history || row.source === "history") ? row.agent : ""),
      );
      transcriptCache.set(sid, {
        messages: (r.messages || []) as Message[],
        events: (r.events || []) as ChatEvent[],
      });
      const set = key === "a" ? setSlotA : setSlotB;
      set((prev) => {
        const cur = prev;
        if (cur.sid !== sid) return prev;
        // A frame newer than the status that triggered this refetch already
        // landed: keep its buffer rather than clobbering it with the DB view.
        if (atSeq !== undefined && cur.after > atSeq) return prev;
        const fetched = (r.messages || []) as Message[];
        // Keep optimistic bubbles the DB has not caught up with yet
        // (snapshot reload right after a draft materialises / a send):
        // dropping them made the just-sent message vanish until the
        // turn ended. Once the persisted copy is present (same role +
        // content), the optimistic twin is retired instead.
        const optimistic = cur.messages.filter(
          (m) =>
            m.id.startsWith("u-") &&
            !fetched.some(
              (f) => f.role === m.role && f.content === m.content,
            ),
        );
        return {
          ...cur,
          after: Math.max(cur.after, atSeq ?? 0),
          messages: [...fetched, ...optimistic],
          events: (r.events || []) as ChatEvent[],
          // Terminal refetch ends the turn; so does a server session
          // already in a terminal state (done/failed) — a lost status
          // frame must not wedge the UI at "Thinking…" forever after
          // the reply landed. Mid-turn snapshot/resync (status active)
          // preserves buffer + busy.
          streaming: atSeq !== undefined
            || ["done", "failed", "idle"].includes(r.session?.status ?? "")
            ? "" : cur.streaming,
          busy: atSeq !== undefined
            || ["done", "failed", "idle"].includes(r.session?.status ?? "")
            ? false : cur.busy,
          activity: atSeq !== undefined
            || ["done", "failed", "idle"].includes(r.session?.status ?? "")
            ? "" : cur.activity,
        };
      });
    } catch {
      /* keep what we have */
    }
  }

  return { fetchTranscript, prefetch, loadIntoGuarded, loadInto, reload };
}
