import { Agent } from "./types";

// Agent chips row — select which agent workspace to open.
export default function AgentPicker({
  agents,
  active,
  onSelect,
}: {
  agents: Agent[];
  active: string;
  onSelect: (name: string) => void;
}) {
  return (
    <div className="chat-agents">
      {agents.map((a) => (
        <button
          key={a.name}
          className={`chat-agent-chip ${active === a.name ? "on" : ""}`}
          onClick={() => onSelect(a.name)}
          title={
            a.configured
              ? "Routed to Atlas"
              : a.installed
                ? "Installed, not configured"
                : "Not installed"
          }
        >
          <span className="chat-agent-name">{a.display}</span>
          <span
            className="chat-dot"
            style={{
              background: a.configured
                ? "var(--ok)"
                : a.installed
                  ? "var(--warn)"
                  : "var(--bad)",
            }}
          />
        </button>
      ))}
    </div>
  );
}
