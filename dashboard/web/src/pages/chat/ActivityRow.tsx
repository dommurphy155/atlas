import { useState } from "react";
import {
  ChevronRight,
  ChevronDown,
  Terminal,
  Pencil,
  Search,
  Check,
  X,
  Info,
} from "lucide-react";
import { ChatEvent } from "./types";
import { parseDiff } from "./diff";
import DiffView from "./DiffView";
import StatusCard from "./atlas/StatusCard";
import {
  debugDetails, humanArgSummary, humanToolDetails, humanToolLabel,
  isJsonLike, redactIds,
} from "./toolLabels";
import type { StatusCard as StatusCardData } from "./atlas/operator";

/* One activity row. A tool call and its result are one thing, not two: the
   caller merges them (see ./trail.ts) and hands over a single Call. A call that
   has not come back yet reads "running"; one that came back reads its status,
   so a finished call never claims it is still going. */
export type Call = {
  id: string;
  name: string;
  arg?: string;
  status: "running" | "ok" | "failed";
  output?: string;
  /** Operator status card parsed from tool_result meta {card:{…}}. */
  card?: StatusCardData;
};

export default function ActivityRow({ call }: { call: Call }) {
  const running = call.status === "running";
  const failed = call.status === "failed";
  const diff = parseDiff(call);
  /* Editing diffs collapse fully into the tool row: completed
     edits default to just the row (path + counts), chevron opens
     the diff body. A running edit starts open so progress shows. */
  const [open, setOpen] = useState(Boolean(diff && running));
  const [debug, setDebug] = useState(false);
  // Operator status card: the card IS the result presentation.
  if (call.card) {
    const details = humanToolDetails(
      call.name, call.arg, call.output, call.status);
    return (
      <div className={`chat-act-card ${failed ? "bad" : ""}`}>
        <StatusCard card={call.card} />
        <div className="chat-act-body">
          <div className="chat-act-row">
            <button
              type="button"
              className="chat-act-debug-btn"
              aria-expanded={debug}
              onClick={() => setDebug((v) => !v)}
            >
              {debug ? "Hide raw details" : "Raw details"}
            </button>
          </div>
          {debug && details.map((d) => (
            <div className="chat-act-row" key={`${d.label}-${d.value}`}>
              <span className="chat-act-k">{d.label}</span>
              <pre className="chat-act-v">{d.value}</pre>
            </div>
          ))}
          {debug && (
            <div className="chat-act-row">
              <pre className="chat-act-v mono">
                {debugDetails(call.arg, call.output)}
              </pre>
            </div>
          )}
        </div>
        {failed && (
          <div className="chat-act-body" role="alert">
            <span className="chat-act-v" style={{ color: "var(--bad)" }}>
              {humanToolLabel(call.name, call.arg, call.output)} failed
            </span>
          </div>
        )}
      </div>
    );
  }
  // Human label + safe one-line summary only. Raw argument JSON and
  // session ids never render in the collapsed or expanded default
  // view; they sit behind the explicit Details toggle, redacted.
  // A diff payload arg is JSON; the header shows the file path instead.
  const label = humanToolLabel(call.name, call.arg, call.output);
  const headArg = diff ? diff.path : humanArgSummary(call.name, call.arg);
  // Plain-text output (command/file/search results) is the point of
  // expanding; JSON output is debug material, not conversation.
  const plainOutput =
    call.output && !isJsonLike(call.output) ? redactIds(call.output) : "";
  const hasDebug = Boolean(call.arg?.trim() || call.output?.trim());
  const details = humanToolDetails(
    call.name, call.arg, call.output, call.status);

  return (
    <div className={`chat-act ${open ? "open" : ""} ${failed ? "bad" : ""} ${running ? "run" : ""}`}>
      <button
        className="chat-act-head"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        {open ? <ChevronDown size={13} strokeWidth={1.75} /> : <ChevronRight size={13} strokeWidth={1.75} />}
        <span className="chat-act-ic">
          {running ? iconFor(call.name) : failed ? <X size={13} strokeWidth={1.75} /> : <Check size={13} strokeWidth={1.75} />}
        </span>
        <span className="chat-act-label">{label}</span>
        {headArg && <span className="chat-act-arg mono">{headArg}</span>}
        {diff && (
          <span className="chat-diff-counts mono">
            <span className="chat-diff-plus">+{diff.added}</span>{" "}
            <span className="chat-diff-minus">-{diff.removed}</span>
          </span>
        )}
        <span
          className="chat-dot"
          style={{
            background: running
              ? "var(--info)"
              : failed
                ? "var(--bad)"
                : "var(--ok)",
          }}
        />
      </button>
      {open && (
        <div className="chat-act-body">
          {diff && <DiffView diff={diff} />}
          <div className="chat-act-row">
            <span className="chat-act-k">status</span>
            <span
              className="chat-act-v"
              style={{ color: running ? "var(--info)" : failed ? "var(--bad)" : "var(--ok)" }}
            >
              {running ? "running…" : failed ? "failed" : "completed"}
            </span>
          </div>
          {details.filter((d) => d.label !== "status").map((d) => (
            <div className="chat-act-row" key={`${d.label}-${d.value}`}>
              <span className="chat-act-k">{d.label}</span>
              <pre className="chat-act-v">{d.value}</pre>
            </div>
          ))}
          {headArg && !diff && !details.some((d) =>
            ["query", "path", "command"].includes(d.label)) && (
            <div className="chat-act-row">
              <span className="chat-act-k">detail</span>
              <pre className="chat-act-v mono">{headArg}</pre>
            </div>
          )}
          {plainOutput && (
            <div className="chat-act-row">
              <span className="chat-act-k">output</span>
              <pre className="chat-act-v mono">{plainOutput}</pre>
            </div>
          )}
          {hasDebug && (
            <div className="chat-act-row">
              <button
                type="button"
                className="chat-act-debug-btn"
                aria-expanded={debug}
                onClick={() => setDebug((v) => !v)}
              >
                {debug ? "Hide raw details" : "Raw details"}
              </button>
            </div>
          )}
          {debug && hasDebug && (
            <div className="chat-act-row">
              <pre className="chat-act-v mono">
                {debugDetails(call.arg, call.output)}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

/* A turn that failed outright is not a tool call and must never be folded into
   a stack of them — it stands on its own. */
export function ErrorRow({ ev }: { ev: ChatEvent }) {
  const text = ev.text || ev.meta || "";
  return (
    <div className="chat-act bad">
      <div className="chat-act-head static">
        <X size={13} strokeWidth={1.75} />
        <span className="chat-act-label">Turn failed</span>
      </div>
      {text && (
        <div className="chat-act-body">
          <pre className="chat-act-v mono">{text}</pre>
        </div>
      )}
    </div>
  );
}

/* An Atlas transcript note (e.g. the picked folder vanished and the
   chat moved): visible, calm, not a failure. */
export function NoticeRow({ ev }: { ev: ChatEvent }) {
  const text = ev.text || ev.meta || "";
  return (
    <div className="chat-act">
      <div className="chat-act-head static">
        <Info size={13} strokeWidth={1.75} />
        <span className="chat-act-label">Note</span>
      </div>
      {text && (
        <div className="chat-act-body">
          <pre className="chat-act-v mono">{text}</pre>
        </div>
      )}
    </div>
  );
}

function iconFor(name: string) {
  const n = name.toLowerCase();
  if (n.includes("read")) return <Search size={12} strokeWidth={1.75} />;
  if (n.includes("edit") || n.includes("write") || n.includes("patch"))
    return <Pencil size={12} strokeWidth={1.75} />;
  if (n.includes("bash") || n.includes("command") || n.includes("terminal"))
    return <Terminal size={12} strokeWidth={1.75} />;
  return <Info size={12} strokeWidth={1.75} />;
}

