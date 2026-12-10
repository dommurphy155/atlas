// useLiveSocket — WebSocket topic subscription for /live + Logs (Stage 4.7).
//
// Connects to the same authenticated chat WS, subscribes to the virtual
// "__topics__" stream, and routes {t:"topic", topic, data} frames to the
// callback. REST remains the authority: callers keep a slow poll as a
// safety net and refetch on (re)connect, so a dropped socket can never
// strand stale data on screen. Auth closes route back to login.
import { useEffect, useRef } from "react";
import { BASE } from "./api";
import { useActive } from "./usePolling";

import type { LiveData, LogLine } from "./api";
export type LiveTopicPayload = LiveData & { errors?: import("./api").LiveError[] };
export type LogsTopicPayload = { lines: LogLine[] };
export type TopicHandler = (topic: string, data: LiveTopicPayload | LogsTopicPayload) => void;
export type TopicHandlerFn = TopicHandler;

export function useLiveSocket(onTopic: TopicHandler) {
  const active = useActive();
  const handlerRef = useRef(onTopic);
  // Effect-time refresh (never render-time ref writes).
  useEffect(() => {
    handlerRef.current = onTopic;
  }, [onTopic]);

  useEffect(() => {
    if (!active) return;
    let closedByUs = false;
    let ws: WebSocket | null = null;
    let retry = 0;
    let retryTimer: ReturnType<typeof setTimeout> | null = null;

    const connect = () => {
      if (closedByUs) return;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      const url = `${proto}//${window.location.host}${BASE}/api/chat/ws`;
      const socket = new WebSocket(url);
      ws = socket;
      const isCurrent = () => ws === socket && !closedByUs;

      socket.onopen = () => {
        if (!isCurrent()) return;
        retry = 0;
        socket.send(JSON.stringify({ t: "subscribe", sid: "__topics__", after: 0 }));
      };
      socket.onmessage = (e) => {
        if (!isCurrent()) return;
        let frame: { t?: string; topic?: string; data?: LiveTopicPayload | LogsTopicPayload };
        try {
          frame = JSON.parse(e.data);
        } catch {
          return;
        }
        if (frame.t === "topic" && frame.topic && frame.data) {
          const h = handlerRef.current as TopicHandlerFn;
          if (frame.topic === "live") (h as TopicHandler)(frame.topic, frame.data as LiveTopicPayload);
          else if (frame.topic === "logs") (h as (topic: "logs", data: LogsTopicPayload) => void)(frame.topic, frame.data as LogsTopicPayload);
        }
      };
      socket.onclose = (ev) => {
        if (closedByUs || !isCurrent()) return;
        if (ev.code === 1008 || ev.code === 4401) {
          window.location.hash = "";
          window.location.reload();
          return;
        }
        // Transient close: reconnect with jittered backoff (the old code
        // relied on the caller's poll + a remount that never came, so a
        // single drop stranded Live/Logs on stale safety-poll data).
        const base = Math.min(1000 * 2 ** retry, 15000);
        const delay = base + Math.floor(base * 0.25 * (Math.random() * 2 - 1));
        retry += 1;
        retryTimer = setTimeout(connect, Math.max(250, delay));
      };
      socket.onerror = () => { if (isCurrent()) socket.close(); };
    };

    connect();
    return () => {
      closedByUs = true;
      if (retryTimer) clearTimeout(retryTimer);
      ws?.close();
      ws = null;
    };
  }, [active]);
}
