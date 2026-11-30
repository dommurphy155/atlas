// useChatSocket — one WebSocket per Chat mount, multiplexed over sessions and
// terminals. Auto-reconnects with backoff; reseeds from ring-buffer snapshots
// on subscribe.
import { useEffect, useRef, useCallback } from "react";
import { BASE } from "../../lib/api";

export type Frame = Record<string, any>;
type Handler = (f: Frame) => void;

export function useChatSocket(onFrame: Handler) {
  const wsRef = useRef<WebSocket | null>(null);
  const handlers = useRef<Set<Handler>>(new Set());
  const retry = useRef(0);
  const closedByUs = useRef(false);

  // Keep the latest handler without re-opening the socket each render.
  handlers.current.add(onFrame);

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
      handlers.current.forEach((h) => h(frame));
    };
    ws.onopen = () => {
      retry.current = 0;
    };
    ws.onclose = () => {
      if (closedByUs.current) return;
      const delay = Math.min(1000 * 2 ** retry.current, 15000);
      retry.current += 1;
      setTimeout(connect, delay);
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
      wsRef.current?.close();
    };
  }, [connect]);

  const send = useCallback((frame: Frame) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(frame));
    }
  }, []);

  const subscribe = useCallback(
    (sid: string) => send({ t: "subscribe", sid }),
    [send],
  );

  return { send, subscribe };
}
