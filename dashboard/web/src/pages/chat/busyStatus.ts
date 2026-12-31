import type { ChatEvent } from "./types";
import { humanToolLabel } from "./toolLabels";

/* Busy status is derived from live event state, never from whether
   the ambient thinking window happens to be open. The spinner row is
   unconditional while busy; this only chooses its label. */
export function runningTool(events: ChatEvent[], sinceTs = 0): ChatEvent | undefined {
  const current = events.filter((e) => !sinceTs || (e.ts || 0) >= sinceTs - 2);
  const finished = new Set(
    current.filter((e) => e.kind === "tool_result")
      .map((e) => e.text || e.id).filter(Boolean));
  return [...current].reverse().find((e) =>
    e.kind === "tool_use" && !finished.has(e.text || e.id));
}

export function busyStatusText(opts: {
  events: ChatEvent[];
  sinceTs?: number;
  streaming?: string;
  thinking?: string;
  activity?: string;
}): string {
  const activity = (opts.activity || "").trim();
  if (/waiting for approval/i.test(activity)) return "Waiting for approval…";
  const tool = runningTool(opts.events, opts.sinceTs || 0);
  if (tool) return humanToolLabel(tool.name || "tool", tool.arg ?? tool.meta) + "…";
  if (opts.streaming) return "Replying…";
  if ((opts.thinking || "").trim().length >= 4) return "Thinking…";
  if (activity && !/^(thinking|working|active)…?$/i.test(activity))
    return activity.endsWith("…") ? activity : activity + "…";
  return "Working…";
}

export function meaningfulThinking(thinking: string): boolean {
  const t = thinking.trim();
  if (/^(thinking|working|active|replying)…?$/i.test(t)) return false;
  return t.length >= 18 || (t.length >= 8 && /[.!?…]$/.test(t));
}
