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

// One collapsed activity row: what the agent is doing, without the wall of
// output. Expanding shows the arguments, output, and status.
export default function ActivityRow({ ev }: { ev: ChatEvent }) {
  const [open, setOpen] = useState(false);

  if (ev.kind === "tool_use") {
    const label = toolLabel(ev.name || "tool");
    return (
      <div className={`chat-act ${open ? "open" : ""}`}>
        <button
          className="chat-act-head"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
        >
          {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          <span className="chat-act-ic">{iconFor(ev.name || "")}</span>
          <span className="chat-act-label">{label}</span>
          {ev.arg && <span className="chat-act-arg mono">{ev.arg}</span>}
          <span className="chat-dot" style={{ background: "var(--info)" }} />
        </button>
        {open && (
          <div className="chat-act-body">
            {ev.arg && (
              <div className="chat-act-row">
                <span className="chat-act-k">argument</span>
                <pre className="chat-act-v mono">{ev.arg}</pre>
              </div>
            )}
            <div className="chat-act-row">
              <span className="chat-act-k">status</span>
              <span className="chat-act-v">running…</span>
            </div>
          </div>
        )}
      </div>
    );
  }

  if (ev.kind === "tool_result") {
    const failed = ev.status === "error";
    return (
      <div className={`chat-act ${open ? "open" : ""} ${failed ? "bad" : ""}`}>
        <button
          className="chat-act-head"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
        >
          {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          <span className="chat-act-ic">
            {failed ? <X size={13} /> : <Check size={13} />}
          </span>
          <span className="chat-act-label">
            {ev.name ? toolLabel(ev.name) : "Result"}
          </span>
          <span className="chat-act-arg">
            {failed ? "failed" : "completed"}
          </span>
        </button>
        {open && ev.meta && (
          <div className="chat-act-body">
            <pre className="chat-act-v mono">{ev.meta}</pre>
          </div>
        )}
      </div>
    );
  }

  if (ev.kind === "error") {
    return (
      <div className="chat-act bad open">
        <div className="chat-act-head">
          <X size={13} />
          <span className="chat-act-label">Error</span>
        </div>
        <div className="chat-act-body">
          <pre className="chat-act-v mono">{ev.text}</pre>
        </div>
      </div>
    );
  }

  if (ev.kind === "done") {
    const failed = ev.status === "failed";
    return (
      <div className={`chat-act ${failed ? "bad" : "ok"}`}>
        <div className="chat-act-head static">
          {failed ? <X size={13} /> : <Check size={13} />}
          <span className="chat-act-label">
            {failed ? "Turn failed" : "Turn completed"}
          </span>
        </div>
        {failed && ev.text && (
          <div className="chat-act-body">
            <pre className="chat-act-v mono">{ev.text}</pre>
          </div>
        )}
      </div>
    );
  }

  return null;
}

function iconFor(name: string) {
  const n = name.toLowerCase();
  if (n.includes("read")) return <Search size={12} />;
  if (n.includes("edit") || n.includes("write") || n.includes("patch"))
    return <Pencil size={12} />;
  if (n.includes("bash") || n.includes("command") || n.includes("terminal"))
    return <Terminal size={12} />;
  return <Info size={12} />;
}

function toolLabel(name: string): string {
  const n = name.toLowerCase();
  if (n === "read") return "Reading file";
  if (n === "glob" || n === "grep" || n.includes("search"))
    return "Searching code";
  if (n === "bash") return "Executing command";
  if (n.includes("edit")) return "Editing file";
  if (n.includes("write")) return "Writing file";
  if (n === "command_execution") return "Executing command";
  if (n === "terminal") return "Running command";
  if (n === "web_search") return "Searching the web";
  if (n.includes("mcp")) return "Calling tool";
  return name;
}
