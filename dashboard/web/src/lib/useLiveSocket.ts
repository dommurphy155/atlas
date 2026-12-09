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
  handlerRef.current = onTopic;

  useEffect(() => {
    if (!active) return;
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}${BASE}/api/chat/ws`;
    const ws = new WebSocket(url);
    let closedByUs = false;

    ws.onopen = () => {
      ws.send(JSON.stringify({ t: "subscribe", sid: "__topics__", after: 0 }));
    };
    ws.onmessage = (e) => {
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
    ws.onclose = (ev) => {
      if (closedByUs) return;
      if (ev.code === 1008 || ev.code === 4401) window.location.reload();
      // Transient closes: the caller's safety-net poll covers the gap;
      // the next poll-driven remount/reconnect re-subscribes.
    };
    ws.onerror = () => ws.close();

    return () => {
      closedByUs = true;
      ws.close();
    };
  }, [active]);
}
