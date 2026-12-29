// useChatSocket — one WebSocket per Chat mount, multiplexed over sessions and
// terminals. Auto-reconnects with backoff and re-subscribes every stream the
// caller replays, passing the last seq it saw so delivery resumes rather than
// duplicating.
//
// Stage 4 hardening:
//  - gated on ActiveCtx: a hidden pane does not hold a socket open (the
//    pollers already behaved this way; chat was the exception).
//  - backoff carries jitter so a dashboard restart does not thunder-herd.
//  - auth closes (1008/4401) route to the login screen instead of a raw
//    reload loop against a dead session.
//  - the pong handler wrapper is stored and restored by reference (the old
//    cleanup had a tautological no-op assignment).
import { useEffect, useRef, useCallback } from "react";
import { BASE } from "../../lib/api";
import { useActive } from "../../lib/usePolling";

/** One wire frame. Known fields are typed; unknown fields pass through
 *  (the hub is additive) but are NOT `any` — index access yields unknown
 *  and call sites narrow with typeof checks (seq/sid/tid below). */
export interface Frame {
  t?: string;
  sid?: string;
  tid?: string;
  seq?: number;
  [key: string]: unknown;
}
type Handler = (f: Frame) => void;
const OUT_QUEUE_CAP = 256;

export function useChatSocket(onFrame: Handler) {
  const active = useActive();
  const wsRef = useRef<WebSocket | null>(null);
  const handler = useRef(onFrame);
  // Latest-callback ref, updated in an EFFECT (not during render): the
  // pong wrapper installed by the connect effect lives in this same
  // slot, and a render-time assignment clobbered it on every render —
  // awaitingPong then never cleared and healthy sockets were closed
  // ~every 50s mid-stream. The effect version only replaces the plain
  // latest callback and never touches the wrapper while connected.
  const latestOnFrame = useRef(onFrame);
  const pongWrapperRef = useRef<Handler | null>(null);
  useEffect(() => {
    latestOnFrame.current = onFrame;
    if (handler.current !== pongWrapperRef.current) {
      handler.current = onFrame;
    }
  }, [onFrame]);
  const awaitingPongRef = useRef(false);
  const retry = useRef(0);
  const retryTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closedByUs = useRef(false);
  // Streams we want to be subscribed to across reconnects: id -> last seq seen.
  const wanted = useRef<Map<string, number>>(new Map());
  // Bounded outbound queue for terminal frames typed/resized while the
  // socket is down: send() used to drop them silently, so keystrokes
  // during a reconnect vanished. Subscribe/unsubscribe are NOT queued —
  // the wanted-map replay on open covers them. Resize frames coalesce
  // per terminal (only the latest geometry matters).
  const outQueue = useRef<Frame[]>([]);

  const connect = useCallback(() => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}${BASE}/api/chat/ws`;
    const ws = new WebSocket(url);
    wsRef.current = ws;
    // Per-socket identity: StrictMode's double-mount and any reconnect leave the
    // previous socket's onclose able to schedule a second chain. Every handler
    // ignores events from a socket that is no longer the current one.
    const isCurrent = () => wsRef.current === ws;

    ws.onmessage = (e) => {
      if (!isCurrent()) return;
      let frame: Frame;
      try {
        frame = JSON.parse(e.data);
      } catch {
        return;
      }
      const sid = frame.sid || frame.tid;
      if (sid && typeof frame.seq === "number") {
        const prev = wanted.current.get(sid) ?? 0;
        if (frame.seq > prev) wanted.current.set(sid, frame.seq);
      }
      handler.current(frame);
    };
    ws.onopen = () => {
      // Stale-socket guard, same as onmessage/onclose: a superseded
      // socket opening late must not reset backoff/pong state or
      // re-subscribe on the dead connection.
      if (!isCurrent()) return;
      retry.current = 0;
      // Fresh connection: no ping is outstanding on THIS socket. Without
      // this reset, a pong lost on the dead socket keeps awaitingPong=true
      // and the healthy reconnect gets closed at the next ping tick.
      awaitingPongRef.current = false;
      // Re-subscribe everything we were watching, resuming from the last seq.
      wanted.current.forEach((after, sid) => {
        ws.send(JSON.stringify({ t: "subscribe", sid, after }));
      });
      // Flush queued terminal input/resize AFTER subscribing, in order.
      const queued = outQueue.current.splice(0);
      for (const f of queued) ws.send(JSON.stringify(f));
    };
    ws.onclose = (ev) => {
      if (closedByUs.current || !isCurrent()) return;
      // An auth-failure close will never re-authorise on retry — route back
      // through /auth/status (login screen) instead of reloading blindly.
      if (ev.code === 1008 || ev.code === 4401) {
        window.location.hash = "";
        window.location.reload();
        return;
      }
      // Exponential backoff with ±25% jitter (cap 15s).
      const base = Math.min(1000 * 2 ** retry.current, 15000);
      const delay = base + Math.floor(base * 0.25 * (Math.random() * 2 - 1));
      retry.current += 1;
      // Track the timer: a pending reconnect used to outlive unmount and open
      // a socket into a dead tree.
      const t = setTimeout(connect, Math.max(250, delay));
      retryTimer.current = t;
    };
    ws.onerror = () => { if (isCurrent()) ws.close(); };
  }, []);

  useEffect(() => {
    if (!active) return; // hidden pane: no socket, no ping (Stage 4.7)
    closedByUs.current = false;
    connect();
    // The wrapper ALWAYS dispatches through latestOnFrame, so callback
    // refreshes (effect above) never need to replace it — it can never
    // be clobbered, and cleanup restores by identity. awaitingPong lives
    // in a ref (reset on every onopen) so reconnects start clean.
    const wrappedHandler: Handler = (f: Frame) => {
      if (f.t === "pong") awaitingPongRef.current = false;
      latestOnFrame.current(f);
    };
    pongWrapperRef.current = wrappedHandler;
    handler.current = wrappedHandler;
    const ping = setInterval(() => {
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        if (awaitingPongRef.current) {
          // Half-open socket: the server never answered the last ping.
          wsRef.current.close();
          awaitingPongRef.current = false;
          return;
        }
        awaitingPongRef.current = true;
        wsRef.current.send(JSON.stringify({ t: "ping" }));
      }
    }, 25000);
    return () => {
      closedByUs.current = true;
      if (handler.current === wrappedHandler) {
        handler.current = latestOnFrame.current;
        pongWrapperRef.current = null;
      }
      clearInterval(ping);
      if (retryTimer.current) clearTimeout(retryTimer.current);
      // Drop queued terminal frames on unmount/hide: they were typed for
      // a socket that is gone, and flushing stale keystrokes into a
      // terminal minutes later is worse than losing them. (A plain
      // reconnect does not run this cleanup, so its queue survives.)
      outQueue.current = [];
      wsRef.current?.close();
    };
  }, [connect, active]);

  const send = useCallback((frame: Frame) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(frame));
      return;
    }
    if (frame.t === "terminal_input" || frame.t === "terminal_resize") {
      const q = outQueue.current;
      if (frame.t === "terminal_resize") {
        const i = q.findIndex(
          (f) => f.t === "terminal_resize" && f.tid === frame.tid,
        );
        if (i >= 0) q.splice(i, 1);
      }
      q.push(frame);
      // Bounded: drop oldest input first when over cap.
      while (q.length > OUT_QUEUE_CAP) q.shift();
    }
  }, []);

  const subscribe = useCallback(
    (sid: string, after = 0, reset = false) => {
      // Never move the resume cursor BACKWARDS: callers routinely pass 0 on
      // pane load, which used to clobber the last-seen seq and replay the
      // whole server ring (duplicated terminal output on remount).
      // `reset` is the one exception: a FRESH terminal pane has rendered
      // nothing, so it must ask for the full snapshot even though a
      // previous pane left a cursor behind. Reconnect replay (onopen)
      // does not reset — it resumes from the cursor, and the pane trims
      // any snapshot overlap by (offset, seq).
      const prev = wanted.current.get(sid) ?? 0;
      const cursor = reset ? after : Math.max(prev, after);
      wanted.current.set(sid, cursor);
      send({ t: "subscribe", sid, after: cursor });
    },
    [send],
  );

  const unsubscribe = useCallback(
    (sid: string) => {
      wanted.current.delete(sid);
      send({ t: "unsubscribe", sid });
    },
    [send],
  );

  return { send, subscribe, unsubscribe };
}
