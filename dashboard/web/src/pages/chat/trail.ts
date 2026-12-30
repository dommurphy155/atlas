import { ChatEvent, Message } from "./types";
import { toEpochSeconds } from "../../lib/dates";
import { Call } from "./ActivityRow";
import { parseDiff } from "./diff";
import { brainSwitchNotice, parseStatusCard } from "./atlas/operator";

/* The conversation is a sequence of things that happened, in the order they
   happened. Two rules make that read correctly:

   1. A tool call and its result are ONE thing. Providers emit `tool_use` and
      later `tool_result` carrying the same tool id, so they are folded into a
      single Call. Rendering them as two rows is why one call used to read as
      two, and why a call that had already finished still said "running".

   2. Only *finished* calls stack. A run of completed calls collapses into one
      "N tool calls" row; a call still running, an error, or a message always
      stands alone. Stacking a running call is what made the panel look like it
      was stuck mid-flight.
*/

export type Item =
  | { kind: "msg"; key: string; msg: Message }
  | { kind: "call"; key: string; call: Call }
  | { kind: "stack"; key: string; calls: Call[] }
  | { kind: "error"; key: string; ev: ChatEvent }
  | { kind: "notice"; key: string; ev: ChatEvent };

const idOf = (e: ChatEvent) => e.text || e.id || "";

export function buildTrail(messages: Message[], events: ChatEvent[]): Item[] {
  type Raw = { t: "msg"; msg: Message; at: number } | { t: "ev"; ev: ChatEvent; at: number };

  const raw: Raw[] = [
    ...messages.map((msg) => ({
      t: "msg" as const,
      msg,
      at: toEpochSeconds(msg.ts) || 0,
    })),
    ...events
      .filter((e) => e.kind !== "raw")
      .map((ev) => ({ t: "ev" as const, ev, at: toEpochSeconds(ev.ts) || 0 })),
  ].sort((a, b) => a.at - b.at);

  // Fold tool_use + tool_result into calls, keeping first-seen order.
  const calls: Call[] = [];
  const byId = new Map<string, number>();
  const items: Item[] = [];

  for (const r of raw) {
    if (r.t === "msg") {
      items.push({ kind: "msg", key: `m-${r.msg.id}`, msg: r.msg });
      continue;
    }
    const ev = r.ev;
    if (ev.kind === "tool_use") {
      const id = idOf(ev);
      const call: Call = {
        id: id || `tu-${calls.length}`,
        name: ev.name || "tool",
        // Live frames carry arg; stored events carry the same payload in
        // meta. Without the fallback a reloaded transcript loses every
        // tool argument (and every diff).
        arg: ev.arg ?? ev.meta,
        status: "running",
      };
      if (id && byId.has(id)) {
        // A replayed use for a call already seen: keep the newer status.
        const at = byId.get(id)!;
        if (calls[at].status === "running") calls[at] = { ...calls[at], arg: call.arg };
        continue;
      }
      if (id) byId.set(id, calls.length);
      calls.push(call);
      items.push({ kind: "call", key: `c-${call.id}-${calls.length}`, call });
      continue;
    }
    if (ev.kind === "tool_result") {
      const id = idOf(ev);
      const failed = ev.status === "error" || ev.status === "failed";
      const at = id ? byId.get(id) : undefined;
      if (at !== undefined) {
        calls[at] = {
          ...calls[at],
          status: failed ? "failed" : "ok",
          output: ev.meta,
          card: parseStatusCard(ev.meta) || undefined,
        };
        // Rewrite the item that points at this call object.
        const key = `c-${calls[at].id}-${at}`;
        for (let i = items.length - 1; i >= 0; i--) {
          const it = items[i];
          if (it.kind === "call" && it.call.id === calls[at].id) {
            items[i] = { kind: "call", key, call: calls[at] };
            break;
          }
        }
        continue;
      }
      // A result with no matching use (transcript loaded mid-turn): its own row.
      const call: Call = {
        id: id || `tr-${items.length}`,
        name: ev.name || "tool",
        status: failed ? "failed" : "ok",
        output: ev.meta,
        card: parseStatusCard(ev.meta) || undefined,
      };
      calls.push(call);
      items.push({ kind: "call", key: `c-${call.id}-${calls.length}`, call });
      continue;
    }
    if (ev.kind === "status") {
      // Brain switch announced in-transcript (meta {provider,model,reason}).
      const notice = brainSwitchNotice(ev.meta);
      if (notice)
        items.push({ kind: "notice", key: `n-${ev.id}`, ev: { ...ev, text: notice } });
      continue;
    }
    if (ev.kind === "notice") {
      items.push({ kind: "notice", key: `n-${ev.id}`, ev });
      continue;
    }
    if (ev.kind === "error" || (ev.kind === "done" && ev.status === "failed")) {
      items.push({ kind: "error", key: `e-${ev.id}`, ev });
      continue;
    }
    // status / done / anything else is not conversation
  }

  // Collapse runs of finished calls. A running call breaks the run.
  const out: Item[] = [];
  let run: Call[] = [];
  const flush = () => {
    if (!run.length) return;
    if (run.length === 1) {
      out.push({ kind: "call", key: `c-${run[0].id}-solo`, call: run[0] });
    } else {
      out.push({ kind: "stack", key: `s-${run[0].id}-${run.length}`, calls: run });
    }
    run = [];
  };
  for (const it of items) {
    // File edits stand alone: stacking them would bury the diff view
    // behind a "N tool calls" fold.
    if (it.kind === "call" && it.call.status !== "running" &&
        !parseDiff(it.call) && !it.call.card) {
      run.push(it.call);
      continue;
    }
    flush();
    out.push(it);
  }
  flush();
  return out;
}
