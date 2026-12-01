import { Plus } from "lucide-react";
import { Agent } from "./types";
import AgentIcon from "./AgentIcon";

// Agent selector row — icon + name + status dot, orange ring when active.
export default function AgentPicker({
  agents,
  active,
  onSelect,
  onAdd,
}: {
  agents: Agent[];
  active: string;
  onSelect: (name: string) => void;
  onAdd: () => void;
}) {
  return (
    <div className="chat-agents">
      {agents.map((a) => {
        const state = a.configured
          ? "Routed to Atlas"
          : a.installed
            ? "Installed — not yet configured for Atlas"
            : "Not installed";
        const dot = a.configured
          ? "var(--ok)"
          : a.installed
            ? "var(--warn)"
            : "var(--bad)";
        return (
          <button
            key={a.name}
            className={`chat-agent-chip ${active === a.name ? "on" : ""}`}
            onClick={() => onSelect(a.name)}
            aria-pressed={active === a.name}
            aria-label={`${a.display} — ${state}`}
            title={state}
          >
            <AgentIcon agent={a.name} size={17} />
            <span className="chat-agent-name">{a.display}</span>
            <span className="chat-dot" style={{ background: dot }} />
          </button>
        );
      })}
      <button
        className="chat-agent-add"
        title="Configure more harnesses"
        onClick={onAdd}
      >
        <Plus size={15} />
        <span>Add agent</span>
      </button>
    </div>
  );
}
