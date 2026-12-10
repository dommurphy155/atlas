import { useCallback } from "react";
import { Frame } from "./useChatSocket";
import { Session, Notification, Tab } from "./types";
import { Slot } from "./slotState";

type FrameDeps = {
  termSinks: { current: Map<string, (d: string) => void> };
  seenNotifications: { current: Set<string> };
  setNotifications: (f: (prev: Notification[]) => Notification[]) => void;
  setUnread: (f: (prev: number) => number) => void;
  sessionsRef: { current: Session[] };
  slotRef: { current: Record<"a" | "b", Slot> };
  setSlotA: (f: (prev: Slot) => Slot) => void;
  setSlotB: (f: (prev: Slot) => Slot) => void;
  setSessions: (f: (prev: Session[]) => Session[]) => void;
  setTabs: (f: (prev: Tab[]) => Tab[]) => void;
  loadSessions: (agent: string, quiet?: boolean) => Promise<void>;
  activeAgentRef: { current: string };
  reload: (sid: string, key: "a" | "b", atSeqOrAgent?: number | string) => Promise<void>;
  streamBufHasContent: (key: "a" | "b") => boolean;
  subscribe: (sid: string, after: number) => void;
};

/* apply(): fold every WS frame into slot/notification state. Extracted
   from Chat.tsx; behaviour unchanged (incl. the empty-deps callback —
   all state is reached through refs/setters by design). */
const str = (v: unknown): string => (typeof v === "string" ? v : "");
const optStr = (v: unknown): string | undefined =>
  typeof v === "string" ? v : undefined;

export function useFrameApply(deps: FrameDeps) {
  const {
    termSinks, seenNotifications, setNotifications, setUnread, sessionsRef,
    slotRef, setSlotA, setSlotB, setSessions, setTabs, loadSessions,
    activeAgentRef, reload, streamBufHasContent, subscribe,
  } = deps;

  const apply = useCallback((f: Frame) => {
    if (f.t === "terminal_output" && f.tid) {
      // Raw bytes, unsequenced by design. Duplicates are prevented by the
      // subscription lifecycle (a pane subscribes once per mount and the
      // hub replays a snapshot to the FRESH xterm only), not by seq math.
      termSinks.current.get(f.tid)?.(str(f.data));
      return;
    }
    if (f.t === "terminal_exit" && f.tid) {
      termSinks.current.get(f.tid)?.(`\r\n[process exited: ${str(f.code)}]\r\n`);
      return;
    }
    if (f.t === "sessions_changed") {
      // WS-primary list invalidation (Stage 4.4): a turn started/ended, a
      // session was created/deleted, or an adoption landed. Refetch the
      // current agent's first page quietly; the 60s poll below is only a
      // safety net for CLI-created sessions with no WS presence.
      void loadSessions(activeAgentRef.current, true);
      return;
    }
    if (f.t === "notification") {
      // A replayed frame must not inflate the unread count. The seen-ids set
      // is the authority: reading a flag set inside a setState updater does
      // not work, because React runs the updater after this handler returns.
      const nid = str(f.id);
      if (!nid || seenNotifications.current.has(nid)) return;
      seenNotifications.current.add(nid);
      if (seenNotifications.current.size > 500) {
        // Bound the dedupe set (oldest ids first — Set preserves insertion order).
        const drop = seenNotifications.current.size - 400;
        let n = 0;
        for (const id of seenNotifications.current) {
          if (n++ >= drop) break;
          seenNotifications.current.delete(id);
        }
      }
      setNotifications((prev) =>
        prev.some((n) => n.id === nid)
          ? prev
          : [{
              id: nid,
              kind: str(f.kind),
              agent: optStr(f.agent),
              session_id: str(f.session_id),
              title: str(f.title),
              body: str(f.body),
              ts: typeof f.ts === "number" ? f.ts : 0,
              read: typeof f.read === "number" ? f.read : 0,
            } as Notification, ...prev],
      );
      setUnread((n) => n + 1);
      return;
    }
    if (f.t === "snapshot") {
      // Session snapshot: refetch that session's transcript. Terminal
      // snapshots carry raw bytes via terminal_output instead (no REST
      // transcript exists to refetch) - never route a tid here.
      const targetSid = f.sid;
      if (!targetSid) return;
      const sessRow = sessionsRef.current.find((x) => x.id === targetSid);
      (["a", "b"] as const).forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid === targetSid) void reload(cur.sid, k, sessRow?.agent);
      });
      return;
    }
    if (f.t === "resync") {
      // Queue overflow on THIS socket: the hub may not know which streams
      // were dropped, so refetch every visible session pane (terminals
      // replay from their byte ring on resubscribe instead).
      (["a", "b"] as const).forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid) {
          const row = sessionsRef.current.find((x) => x.id === cur.sid);
          void reload(cur.sid, k, row?.agent);
        }
      });
      return;
    }
    // Status frames are broadcast to every client and carry their own sid.
    const sid = f.sid || f.tid;
    if (!sid) return;

    const key =
      slotRef.current.a.sid === sid
        ? "a"
        : slotRef.current.b.sid === sid
          ? "b"
          : null;
    if (!key) return; // not a visible pane; the DB already has it

    const set = key === "a" ? setSlotA : setSlotB;
    // Replay-gap detection (Stage 4.1): a seq jump means frames were lost
    // between the retained ring window and this client. The persisted
    // transcript is the authority — refetch instead of rendering a hole.
    if (
      typeof f.seq === "number" &&
      slotRef.current[key].after > 0 &&
      f.seq > slotRef.current[key].after + 1
    ) {
      const sessRow2 = sessionsRef.current.find((x) => x.id === sid);
      void reload(sid, key, sessRow2?.agent);
      return;
    }
    set((prev) => {
      const cur = prev;
      if (f.seq !== undefined && f.seq <= cur.after) return prev; // dup
      const next: Slot = { ...cur, after: f.seq ?? cur.after };
      switch (f.t) {
        case "text_delta":
          next.streaming = cur.streaming + str(f.delta);
          break;
        case "snapshot":
          break; // handled above (refetch path)
        case "tool_use":
          next.events = [
            ...cur.events,
            {
              id: str(f.id) || `tu-${cur.events.length}`,
              session_id: sid,
              kind: "tool_use",
              name: optStr(f.name),
              text: optStr(f.id),
              arg: optStr(f.arg),
              status: "running",
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "tool_result":
          next.events = [
            ...cur.events,
            {
              id: str(f.id) || `tr-${cur.events.length}`,
              session_id: sid,
              kind: "tool_result",
              name: optStr(f.name),
              text: optStr(f.id) || optStr(f.text),
              status: optStr(f.status),
              meta: optStr(f.output) || optStr(f.meta),
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "error":
          next.events = [
            ...cur.events,
            {
              id: str(f.id) || `er-${cur.events.length}`,
              session_id: sid,
              kind: "error",
              text: optStr(f.message) || optStr(f.text),
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "status": {
          if (f.status === "active") {
            next.busy = true;
            next.activity = "Thinking…";
          } else {
            next.busy = false;
            next.streaming = "";
            next.activity = "";
          }
          break;
        }
        default:
          break;
      }
      return next;
    });
    // Side effects belong outside the updater: React may invoke it twice.
    const statusStr = optStr(f.status);
    if (f.t === "status" && statusStr) {
      setSessions((prev) =>
        prev.map((s) => (s.id === sid ? { ...s, status: statusStr } : s)),
      );
      setTabs((prev) =>
        prev.map((t) => (t.id === sid ? { ...t, status: statusStr } : t)),
      );
      if (statusStr !== "active") {
        // The server has persisted the assistant row by now; pull the
        // authoritative transcript instead of trusting the buffer.
        void reload(sid, key, f.seq);
      } else if (!streamBufHasContent(key)) {
        // A turn started but we have no buffer for it (subscribed late, or the
        // socket reconnected): seed from the ring snapshot.
        subscribe(sid, 0);
      }
    }
    // Honest deps: every dep is a ref object, a React state setter
    // (stable by contract), or a parent callback. Listing them keeps
    // the identity stable in practice (refs/setters never change;
    // loadSessions/reload/subscribe are useCallback'd or ref-dispatched
    // by the parent) while satisfying the exhaustive-deps gate for real.
  }, [termSinks, seenNotifications, setNotifications, setUnread, sessionsRef,
      slotRef, setSlotA, setSlotB, setSessions, setTabs, loadSessions,
      activeAgentRef, reload, streamBufHasContent, subscribe]);


  return apply;
}
