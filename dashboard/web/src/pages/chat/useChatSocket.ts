// useChatSocket — one WebSocket per Chat mount, multiplexed over sessions and
// terminals. Auto-reconnects with backoff and re-subscribes every stream the
// caller replays, passing the last seq it saw so delivery resumes rather than
// duplicating.
import { useEffect, useRef, useCallback } from "react";
import { BASE } from "../../lib/api";

export type Frame = Record<string, any>;
type Handler = (f: Frame) => void;

export function useChatSocket(onFrame: Handler) {
  const wsRef = useRef<WebSocket | null>(null);
  const handler = useRef(onFrame);
  handler.current = onFrame; // one slot, refreshed each render — never grows
  const retry = useRef(0);
  const retryTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closedByUs = useRef(false);
  // Streams we want to be subscribed to across reconnects: id -> last seq seen.
  const wanted = useRef<Map<string, number>>(new Map());

  const connect = useCallback(() => {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}${BASE}/api/chat/ws`;
    const ws = new WebSocket(url);
    wsRef.current = ws;

    ws.onmessage = (e) => {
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
      retry.current = 0;
      // Re-subscribe everything we were watching, resuming from the last seq.
      wanted.current.forEach((after, sid) => {
        ws.send(JSON.stringify({ t: "subscribe", sid, after }));
      });
    };
    ws.onclose = () => {
      if (closedByUs.current) return;
      const delay = Math.min(1000 * 2 ** retry.current, 15000);
      retry.current += 1;
      // Track the timer: a pending reconnect used to outlive unmount and open
      // a socket into a dead tree.
      const t = setTimeout(connect, delay);
      retryTimer.current = t;
    };
    ws.onerror = () => ws.close();
  }, []);

  useEffect(() => {
    closedByUs.current = false;
    connect();
    const ping = setInterval(() => {
      if (wsRef.current?.readyState === WebSocket.OPEN) {
        wsRef.current.send(JSON.stringify({ t: "ping" }));
      }
    }, 25000);
    return () => {
      closedByUs.current = true;
      clearInterval(ping);
      if (retryTimer.current) clearTimeout(retryTimer.current);
      wsRef.current?.close();
    };
  }, [connect]);

  const send = useCallback((frame: Frame) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(frame));
    }
  }, []);

  const subscribe = useCallback(
    (sid: string, after = 0) => {
      wanted.current.set(sid, after);
      send({ t: "subscribe", sid, after });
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
