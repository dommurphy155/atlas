import { useCallback, useRef } from "react";
import { Frame } from "./useChatSocket";
import { Session, Notification, Tab } from "./types";
import { PANE_KEYS, PaneKey, Slot } from "./slotState";
import { turnStarted, turnFinished, approvalNeeded } from "./notify";
import { invalidateApiCache } from "../../lib/api";

type FrameDeps = {
  termSinks: { current: Map<string, (d: string, meta?: { seq?: number; offset?: number; snapshot?: boolean }) => void> };
  seenNotifications: { current: Set<string> };
  setNotifications: (f: (prev: Notification[]) => Notification[]) => void;
  setUnread: (f: (prev: number) => number) => void;
  sessionsRef: { current: Session[] };
  slotRef: { current: Record<PaneKey, Slot> };
  setSlot: (key: PaneKey) => (f: (prev: Slot) => Slot) => void;
  setSessions: (f: (prev: Session[]) => Session[]) => void;
  setTabs: (f: (prev: Tab[]) => Tab[]) => void;
  loadSessions: (agent: string, quiet?: boolean) => Promise<void>;
  onSessionsChanged?: (sid: string) => void;
  activeAgentRef: { current: string };
  reload: (sid: string, key: PaneKey, atSeqOrAgent?: number | string, maybeAgent?: string, replace?: boolean) => Promise<void>;
  streamBufHasContent: (key: PaneKey) => boolean;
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
    slotRef, setSlot, setSessions, setTabs, loadSessions,
    activeAgentRef, reload, streamBufHasContent, subscribe,
    onSessionsChanged,
  } = deps;

  // Synchronous seq cursor: slotRef lags React batching, so burst
  // frames in one tick looked like a seq GAP and got dropped
  // (thinking/text deltas vanishing mid-stream).
  const seqSeen = useRef(new Map<string, number>());
  const apply = useCallback((f: Frame) => {
    if (f.t === "terminal_output" && f.tid) {
      // Raw bytes with (offset, seq=end): the pane trims replay overlap
      // (reconnect snapshots) against what it already rendered.
      termSinks.current.get(f.tid)?.(str(f.data), {
        seq: typeof f.seq === "number" ? f.seq : undefined,
        offset: typeof f.offset === "number" ? f.offset : undefined,
        snapshot: f.snapshot === true,
      });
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
      // The push means the SWR session-list copy is known-stale:
      // drop it so this reload revalidates instead of serving stale.
      invalidateApiCache(["/chat/sessions"]);
      onSessionsChanged?.(str(f.sid));
      void loadSessions(activeAgentRef.current, true);
      // A turn ending publishes this even when its terminal status
      // frame never reached this socket; reload the visible pane so
      // busy reconciles from DB status instead of wedging Working…
      // under a Done list row.
      const changedSid = str(f.sid);
      if (changedSid) {
        const row = sessionsRef.current.find((x) => x.id === changedSid);
        PANE_KEYS.forEach((k) => {
          if (slotRef.current[k].sid === changedSid)
            void reload(changedSid, k, row?.agent);
        });
      }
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
          : // Bounded: newest 200 only — a long-lived tab accumulated
            // every notification forever.
            [{
              id: nid,
              kind: str(f.kind),
              agent: optStr(f.agent),
              session_id: str(f.session_id),
              title: str(f.title),
              body: str(f.body),
              ts: typeof f.ts === "number" ? f.ts : 0,
              read: typeof f.read === "number" ? f.read : 0,
            } as Notification, ...prev].slice(0, 200),
      );
      setUnread((n) => n + 1);
      return;
    }
    if (f.t === "atlas_delegation") {
      // Background delegation outcome appended to the operator
      // session by the watcher. Refetch that pane's transcript and
      // hand the speakable text to the voice call (Conversation
      // listens; it speaks only while a call/voice replies are on).
      const targetSid = f.sid;
      if (targetSid) {
        const sessRow = sessionsRef.current.find((x) => x.id === targetSid);
        PANE_KEYS.forEach((k) => {
          const cur = slotRef.current[k];
          if (cur.sid === targetSid) void reload(cur.sid, k, sessRow?.agent);
        });
      }
      window.dispatchEvent(new window.CustomEvent("atlas:delegation", {
        detail: {
          sid: str(f.sid),
          watchId: str(f.watch_id),
          state: str(f.state),
          speakText: str(f.speak_text),
        },
      }));
      return;
    }
    if (f.t === "snapshot") {
      // Session snapshot: refetch that session's transcript. Terminal
      // snapshots carry raw bytes via terminal_output instead (no REST
      // transcript exists to refetch) - never route a tid here.
      const targetSid = f.sid;
      if (!targetSid) return;
      const sessRow = sessionsRef.current.find((x) => x.id === targetSid);
      PANE_KEYS.forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid === targetSid) void reload(cur.sid, k, sessRow?.agent);
      });
      return;
    }
    if (f.t === "truncated") {
      // Edit/retry rewind in some client: the stored transcript was
      // cut back. Drop the streaming buffer and refetch the
      // authoritative truncated copy; the resend's status frame
      // follows and re-arms busy.
      const targetSid = f.sid;
      if (!targetSid) return;
      PANE_KEYS.forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid !== targetSid) return;
        const set = setSlot(k);
        set((prev) => prev.sid === targetSid
          ? { ...prev, streaming: "", activity: "Thinking…", busy: true }
          : prev);
        void reload(cur.sid, k, undefined, undefined, true);
      });
      return;
    }
    if (f.t === "resync") {
      // Queue overflow on THIS socket: the hub may not know which streams
      // were dropped, so refetch every visible session pane (terminals
      // replay from their byte ring on resubscribe instead).
      PANE_KEYS.forEach((k) => {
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

    const key = PANE_KEYS.find((k) => slotRef.current[k].sid === sid) ?? null;
    if (!key) return; // not a visible pane; the DB already has it

    const set = setSlot(key);
    // Replay-gap detection (Stage 4.1): a seq jump means frames were lost
    // between the retained ring window and this client. The persisted
    // transcript is the authority — refetch instead of rendering a hole.
    const seenAfter = Math.max(slotRef.current[key].after,
                               seqSeen.current.get(sid) ?? 0);
    if (typeof f.seq === "number" && f.seq > seenAfter)
      seqSeen.current.set(sid, f.seq);
    if (
      typeof f.seq === "number" &&
      seenAfter > 0 &&
      f.seq > seenAfter + 1
    ) {
      const sessRow2 = sessionsRef.current.find((x) => x.id === sid);
      void reload(sid, key, sessRow2?.agent);
      // Never drop a terminal status frame: it is the one frame that
      // clears busy/Thinking…, and dropping it wedged the UI active.
      if (f.t !== "status") return;
    }
    set((prev) => {
      const cur = prev;
      // A terminal status frame ALWAYS applies, even when its seq
      // looks like a dup (replay/reload raced the cursor past it):
      // dropping it wedged Working… + the stop button on screen
      // after the reply had already landed.
      const terminal = f.t === "status" && f.status !== "active";
      if (f.seq !== undefined && f.seq <= cur.after && !terminal)
        return prev; // dup
      const next: Slot = { ...cur, after: f.seq ?? cur.after };
      switch (f.t) {
        case "text_delta":
          next.streaming = cur.streaming + str(f.delta);
          next.thinking = "";
          next.activity = "Replying…";
          next.busy = true;
          break;
        case "thinking_delta":
          // Live reasoning tail (ephemeral, capped): proof of life
          // instead of a bare spinner during long Kilo reasoning.
          next.thinking = (cur.thinking + str(f.delta)).slice(-4000);
          next.activity = "Thinking…";
          next.busy = true;
          break;
        case "snapshot":
          break; // handled above (refetch path)
        case "tool_use":
          next.thinking = "";
          next.busy = true;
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
          next.busy = true;
          next.activity = "Working…";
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
        case "approval_request":
          next.activity = "Waiting for approval…";
          next.events = [
            ...cur.events,
            {
              id: `ap-${str(f.approval_id)}`,
              session_id: sid,
              kind: "approval_request",
              name: optStr(f.tool),
              text: optStr(f.approval_id),
              status: "pending",
              meta: JSON.stringify({
                approval_id: str(f.approval_id),
                tool: str(f.tool),
                title: str(f.title),
                detail: str(f.detail),
                reason: str(f.reason),
                can_always: Boolean(f.can_always),
                scope: str(f.scope),
                expires_at: typeof f.expires_at === "number" ? f.expires_at : 0,
              }),
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "approval_decision":
          next.activity = "Thinking…";
          next.events = [
            ...cur.events,
            {
              id: `apd-${str(f.approval_id)}-${str(f.decision)}`,
              session_id: sid,
              kind: "approval_decision",
              text: optStr(f.approval_id),
              status: optStr(f.decision),
              meta: JSON.stringify({
                approval_id: str(f.approval_id),
                decision: str(f.decision),
              }),
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "notice":
          next.events = [
            ...cur.events,
            {
              id: str(f.id) || `nt-${cur.events.length}`,
              session_id: sid,
              kind: "notice",
              text: optStr(f.message) || optStr(f.text),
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
        case "queued":
          next.queued = typeof f.count === "number" ? f.count : cur.queued;
          break;
        case "status": {
          if (f.status === "active") {
            next.busy = true;
            next.activity = "Working…";
            next.thinking = "";
            next.streaming = "";
          } else {
            // Queued follow-ups start immediately after; stay busy
            // only when the backend says some are waiting.
            next.busy = cur.queued > 0;
            next.streaming = "";
            next.thinking = "";
            next.activity = cur.queued > 0 ? "Working…" : "";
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
    if (f.t === "approval_request") {
      const row = sessionsRef.current.find((s) => s.id === sid);
      approvalNeeded(sid, str(f.title) || row?.title || "", str(f.approval_id), row?.agent || "");
    }
    if (f.t === "status" && statusStr) {
      const row = sessionsRef.current.find((s) => s.id === sid);
      if (statusStr === "active") turnStarted(sid, row?.title || "");
      else turnFinished(sid, row?.title || "", statusStr, row?.agent || "");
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
      slotRef, setSlot, setSessions, setTabs, loadSessions,
      activeAgentRef, reload, streamBufHasContent, subscribe,
      onSessionsChanged]);


  return apply;
}
