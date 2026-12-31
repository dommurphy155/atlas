import type { Dispatch, MutableRefObject, SetStateAction } from "react";
import { api, errorMessage } from "../../lib/api";
import type { ChatEvent, Message, Session } from "./types";
import { emptySlot, loading, transcriptCache, PANE_KEYS, type PaneKey, type Slot } from "./slotState";

/* Merge a fetched transcript with what is already live in the slot.
   A refetch (snapshot on resubscribe, resync, seq-gap, same-session
   loadInto) must never blank a turn in flight: live tool events the
   DB copy has not caught up with, and optimistic bubbles, survive;
   fetched rows win for anything they already contain. */
/* History payloads can carry rows without ids; give them a stable
   synthetic id instead of letting render/merge code dereference
   undefined (the 'i.id.startsWith' crash class). */
export function normaliseMessages(raw: unknown): Message[] {
  if (!Array.isArray(raw)) return [];
  const out: Message[] = [];
  raw.forEach((m, i) => {
    if (!m || typeof m !== "object") return;
    const row = m as Message;
    out.push({
      ...row,
      id: typeof row.id === "string" && row.id ? row.id : `hist-${i}-${row.ts ?? ""}`,
      content: typeof row.content === "string" ? row.content : "",
      role: typeof row.role === "string" ? row.role : "assistant",
    });
  });
  return out;
}
export function normaliseEvents(raw: unknown): ChatEvent[] {
  if (!Array.isArray(raw)) return [];
  const out: ChatEvent[] = [];
  raw.forEach((e, i) => {
    if (!e || typeof e !== "object") return;
    const row = e as ChatEvent;
    out.push({
      ...row,
      id: typeof row.id === "string" && row.id ? row.id : `ev-${i}-${row.ts ?? ""}`,
      kind: typeof row.kind === "string" ? row.kind : "raw",
    });
  });
  return out;
}

function mergeMessages(fetched: Message[], live: Message[]): Message[] {
  const optimistic = live.filter(
    (m) =>
      typeof m?.id === "string" &&
      m.id.startsWith("u-") &&
      !fetched.some((f) => f.role === m.role && f.content === m.content),
  );
  return [...fetched, ...optimistic];
}
function mergeEvents(fetched: ChatEvent[], live: ChatEvent[]): ChatEvent[] {
  const key = (e: ChatEvent) => `${e.kind}|${e.text || e.id || ""}`;
  const have = new Set(fetched.map(key));
  const extra = live.filter((e) => !have.has(key(e)));
  return extra.length ? [...fetched, ...extra] : fetched;
}

export type SlotOpsDeps = {
  sessionsRef: MutableRefObject<Session[]>;
  setSlot: (key: PaneKey) => Dispatch<SetStateAction<Slot>>;
  setPaneErrors: Dispatch<SetStateAction<Partial<Record<PaneKey, string>>>>;
  slotRef: MutableRefObject<Record<PaneKey, Slot>>;
  subscribe: (sid: string, after?: number) => void;
  unsubscribe: (sid: string) => void;
  setFocusedPane: (pane: PaneKey) => void;
};

export function useSlotOps(d: SlotOpsDeps) {
  const { sessionsRef, setSlot, setPaneErrors, slotRef, subscribe, unsubscribe, setFocusedPane } = d;
  async function fetchTranscript(s: Session) {
    // Discovered transcripts live on disk, not in Atlas's DB, so the backend
    // needs the agent name to find them. `source` is what the list carries;
    // `history` only appears on a detail response.
    // Always pass the agent: backend accepts it for owned rows and
    // needs it for history discovery, and one cache key means the
    // app-entry transcript warm (App ROUTE_DATA) is the copy this
    // load paints instead of a second tunnel round trip.
    const r = await api.chatSession(s.id, s.agent);
    const data = {
      messages: normaliseMessages(r.messages),
      events: normaliseEvents(r.events),
      status: r.session?.status || "",
      queued: typeof r.queued === "number" ? r.queued : 0,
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

  function loadIntoGuarded(s: Session, slot: PaneKey): boolean {
    // One session can never occupy two panes. If it is already open in
    // another pane, focus that pane instead of duplicating/corrupting.
    const other = PANE_KEYS.find((k) => k !== slot && slotRef.current[k].sid === s.id);
    if (other) {
      setFocusedPane(other);
      return false;
    }
    return true;
  }

  async function loadInto(s: Session, slot: PaneKey) {
    if (!loadIntoGuarded(s, slot)) return;
    const set = setSlot(slot);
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
    const live = slotRef.current[slot];
    if (live.sid === s.id && (live.busy || live.streaming || live.thinking)) {
      // Reopening/reloading the session already streaming in this
      // pane: resetting to emptySlot wiped thinking + live tool
      // calls and left a blank turn. Keep the live slot; the fetch
      // below merges into it.
    } else {
      set({
        ...emptySlot(),
        sid: s.id,
        busy: s.status === "active",
        messages: cached?.messages ?? [],
        events: cached?.events ?? [],
      });
    }
    subscribe(s.id, 0);
    loading.add(s.id);
    try {
      const data = await fetchTranscript(s);
      set((prev) => {
        if (prev.sid !== s.id) return prev;
        // DB status is authority on reopen: a turn that finished
        // while this pane was elsewhere must not resurrect Working…
        const idle = data.status && data.status !== "active" && !data.queued;
        return {
          ...prev,
          messages: mergeMessages(data.messages, prev.messages),
          events: mergeEvents(data.events, prev.events),
          queued: data.queued,
          ...(idle
            ? { busy: false, streaming: "", thinking: "", activity: "" }
            : {}),
        };
      });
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



  async function reload(sid: string, key: PaneKey, atSeqOrAgent?: number | string, maybeAgent?: string, replace = false) {
    const atSeq = typeof atSeqOrAgent === "number" ? atSeqOrAgent : undefined;
    const agent = maybeAgent || (typeof atSeqOrAgent === "string" ? atSeqOrAgent : "");
    try {
      const row = sessionsRef.current.find((x) => x.id === sid);
      const r = await api.chatSession(
        sid,
        agent || row?.agent || "",
      );
      transcriptCache.set(sid, {
        messages: normaliseMessages(r.messages),
        events: normaliseEvents(r.events),
      });
      const set = setSlot(key);
      set((prev) => {
        const cur = prev;
        if (cur.sid !== sid) return prev;
        // A frame newer than the status that triggered this refetch
          // already landed: keep its buffer, but STILL reconcile busy
          // from the DB status — returning prev untouched here wedged
          // Working…/stop on screen after the reply landed.
        if (atSeq !== undefined && cur.after > atSeq) {
            const idleNow = r.session?.status
              && r.session.status !== "active" && !r.queued;
            return idleNow
              ? { ...cur, busy: false, streaming: "", thinking: "",
                  activity: "", queued: 0,
                  messages: mergeMessages(normaliseMessages(r.messages),
                                          cur.messages) }
              : cur;
          }
        const fetched = normaliseMessages(r.messages);
        const fetchedEvents = normaliseEvents(r.events);
        // A snapshot/resync/seq-gap refetch landing mid-turn must not
        // clear busy/streaming/thinking/activity or drop live tool
        // events the DB copy lags — that blanked the thinking tag +
        // tool stream until the turn finished. But when the DB says
        // the turn is over (terminal status, empty queue, reply or
        // done/error event persisted) and no optimistic user bubble
        // is still waiting to land, the turn IS over even if the
        // terminal status frame was lost: reconcile idle instead of
        // wedging Working… + stop under a Done sidebar row
        // (operator "Hi", 2026-12-31). The pending-bubble guard is
        // what keeps a pre-send snapshot (previous turn done, new
        // bubble not yet persisted) from clearing a live turn.
        const terminal = atSeq !== undefined;
        const dbBusy = r.session?.status === "active" || (r.queued || 0) > 0;
        const pendingUser = cur.messages.some(
          (m) => m.id.startsWith("u-") &&
            !fetched.some((f) => f.role === m.role && f.content === m.content));
        const replyLanded =
          fetched[fetched.length - 1]?.role === "assistant" ||
          fetchedEvents.some((e) => e.kind === "done" || e.kind === "error");
        const reconcileIdle = !dbBusy && !!r.session?.status &&
          !pendingUser && replyLanded;
        const settle = terminal || reconcileIdle;
        return {
          ...cur,
          after: Math.max(cur.after, atSeq ?? 0),
          // Truncation refetch replaces: merging would resurrect the
          // rewound messages/tool events it exists to remove.
          messages: replace ? fetched : mergeMessages(fetched, cur.messages),
          events: replace ? fetchedEvents : mergeEvents(fetchedEvents, cur.events),
          streaming: settle ? "" : cur.streaming,
          thinking: settle ? "" : cur.thinking,
          busy: settle ? dbBusy : cur.busy,
          queued: typeof r.queued === "number" ? r.queued : cur.queued,
          activity: settle ? (dbBusy ? "Working…" : "") : cur.activity,
        };
      });
    } catch {
      /* keep what we have */
    }
  }

  return { fetchTranscript, prefetch, loadIntoGuarded, loadInto, reload };
}
