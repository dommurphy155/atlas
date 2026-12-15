import { Agent } from "./types";
import AgentIcon from "./AgentIcon";

// Agent selector row — icon + name + status dot, orange ring when active.
export default function AgentPicker({
  agents,
  active,
  onSelect,
  multiActive = false,
  onMulti,
}: {
  agents: Agent[];
  active: string;
  onSelect: (name: string) => void;
  /** Multi-Chat room tab, first and prominent (spec §2.11). */
  multiActive?: boolean;
  onMulti?: () => void;
}) {
  return (
    <div className="chat-agents">
      {onMulti && (
        <button
          className={`chat-agent-chip room-multi-chip ${multiActive ? "on" : ""}`}
          onClick={onMulti}
          aria-pressed={multiActive}
          aria-label="Multi-Chat — Hermes, Claude and Codex in one room"
          title="Multi-Chat: Hermes leads, Claude writes, Codex reviews"
        >
          <span className="room-multi-marks" aria-hidden="true">
            <AgentIcon agent="hermes" size={16} />
            <AgentIcon agent="claude" size={16} />
            <AgentIcon agent="codex" size={16} />
          </span>
          <span className="chat-agent-name">Multi-Chat</span>
        </button>
      )}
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
    </div>
  );
}
