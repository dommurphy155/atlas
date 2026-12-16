import { useEffect } from "react";
import { Agent } from "./types";
import AgentIcon from "./AgentIcon";
import { useScrollFade } from "../../lib/useScrollFade";
import { rovingIndex } from "../../lib/keyboard";

// Agent selector row — icon + name + status dot, orange ring when active.
export default function AgentPicker({
  agents,
  active,
  onSelect,
  multiActive = false,
  onMulti,
  proxyDown = false,
  loading = false,
  error = "",
  onRetry,
}: {
  agents: Agent[];
  active: string;
  onSelect: (name: string) => void;
  /** Proxy stopped: dots go grey — green over a dead proxy lied. */
  proxyDown?: boolean;
  /** Agents not fetched yet: skeleton chips, not an empty row. */
  loading?: boolean;
  error?: string;
  onRetry?: () => void;
  /** Multi-Chat room tab, first and prominent (spec §2.11). */
  multiActive?: boolean;
  onMulti?: () => void;
}) {
  const { ref, onScroll, fadeClass } = useScrollFade<HTMLDivElement>([
    agents.length,
    active,
    multiActive,
  ]);
  // The active pill must never sit clipped off-screen (Hermes was):
  // scroll it into view whenever selection/agents change.
  useEffect(() => {
    const el = ref.current?.querySelector<HTMLElement>(".chat-agent-chip.on");
    el?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [ref, active, multiActive, agents.length]);
  return (
    <div className={`chat-agents ${fadeClass}`} ref={ref} onScroll={onScroll}
      role="group" aria-label="Agent"
      onKeyDown={(e) => {
        const chips = Array.from(e.currentTarget.querySelectorAll<HTMLElement>(".chat-agent-chip"));
        const idx = chips.indexOf(document.activeElement as HTMLElement);
        const next = rovingIndex(e.key, idx, chips.length, "horizontal");
        if (next >= 0) { e.preventDefault(); chips[next]?.focus(); }
      }}>
      {onMulti && (
        <button
          className={`chat-agent-chip room-multi-chip ${multiActive ? "on" : ""}`}
          onClick={onMulti}
          aria-pressed={multiActive}
          tabIndex={multiActive || !active ? 0 : -1}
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
      {loading && agents.length === 0 && [0, 1, 2].map((i) => (
        <span key={i} className="chat-agent-chip skeleton-chip" aria-hidden="true">
          <span className="skeleton" style={{ width: 86, height: 16 }} />
        </span>
      ))}
      {error && agents.length === 0 && !loading && (
        <span className="chat-agent-chip" role="alert" title={error}>
          <span className="chat-agent-name">Couldn’t load agents</span>
          <button type="button" className="chat-link" onClick={onRetry}>Retry</button>
        </span>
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
          ? proxyDown
            ? "Routed to Atlas, but the proxy is stopped — replies will fail until it is started"
            : "Routed to Atlas"
          : a.installed
            ? "Installed — not yet configured for Atlas"
            : "Not installed") + authNote;
        const dot = proxyDown && a.configured
          ? "var(--text-3)"
          : a.configured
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
            tabIndex={active === a.name ? 0 : -1}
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
