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
        const authNote =
          a.name === "codex" && a.installed
            ? a.auth_source === "env_key+dummy"
              ? " · auth via Atlas proxy key (no OPENAI_API_KEY needed)"
              : a.auth_source === "env-var"
                ? " · auth via OPENAI_API_KEY in service env"
                : a.auth_source === "auth.json"
                  ? " · auth via Codex login (auth.json)"
                  : a.auth_source === "no auth found (no env_key, no auth.json)"
                    ? " · no Codex login found — run `atlas setup codex`"
                    : a.auth_source === "proxy-provider"
                      ? " · auth via Atlas proxy"
                    : a.auth_source
                      ? ` · auth: ${a.auth_source}`
                      : ""
            : "";
        const state = (a.configured
          ? "Routed to Atlas"
          : a.installed
            ? "Installed — not yet configured for Atlas"
            : "Not installed") + authNote;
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
        <Plus size={15} strokeWidth={1.5} />
        <span>Add agent</span>
      </button>
    </div>
  );
}
