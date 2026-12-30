import { Columns2, X, Plus } from "lucide-react";
import { rovingIndex } from "../../lib/keyboard";
import { Tab, statusColor, statusLabel } from "./types";
import AgentIcon from "./AgentIcon";

// Workspace tab bar — agent/terminal tabs with icons, status dots, close,
// plus New Tab, Split View and Expand controls (per the reference).
export default function TabBar({
  tabs,
  activeId,
  paneIds,
  onActivate,
  onSplit,
  onClose,
  onNewTab,
}: {
  tabs: Tab[];
  activeId: string;
  /* Session ids open in panes (main first); length = pane count. */
  paneIds: string[];
  onActivate: (id: string) => void;
  onSplit: () => void;
  onClose: (id: string) => void;
  onNewTab: () => void;
}) {
  return (
    <div className="chat-tabbar">
      <div className="chat-tabs-scroll" role="group" aria-label="Open chats and terminals. Arrow keys move, Delete closes."
        onKeyDown={(e) => {
          const mains = Array.from(e.currentTarget.querySelectorAll<HTMLElement>(".chat-tab-main"));
          const active = document.activeElement as HTMLElement;
          // Close (×) buttons: Left returns to the tab, Delete/Backspace
          // closes, arrows move between tabs. Their old keydown
          // stopPropagation made them a keyboard dead end (swarm3).
          if (active.classList.contains("chat-tab-x")) {
            const tabEl = active.closest(".chat-tab");
            const main = tabEl?.querySelector<HTMLElement>(".chat-tab-main");
            const ti = main ? mains.indexOf(main) : -1;
            if ((e.key === "ArrowLeft" || e.key === "ArrowUp") && main) { e.preventDefault(); main.focus(); return; }
            if ((e.key === "Delete" || e.key === "Backspace") && ti >= 0) {
              e.preventDefault();
              onClose(tabs[ti].id);
              requestAnimationFrame(() =>
                document.querySelector<HTMLElement>('.chat-tab-main[aria-current="true"]')?.focus());
              return;
            }
            const nx = rovingIndex(e.key, ti, mains.length, "horizontal");
            if (nx >= 0) { e.preventDefault(); mains[nx]?.focus(); }
            return;
          }
          const idx = mains.indexOf(active);
          if (idx < 0) return;
          if (e.key === "ArrowDown") {
            // Down from a tab reaches its close button; Left/Up returns.
            e.preventDefault();
            active.closest(".chat-tab")
              ?.querySelector<HTMLElement>(".chat-tab-x")?.focus();
            return;
          }
          if (e.key === "Delete" || e.key === "Backspace") {
            e.preventDefault();
            onClose(tabs[idx].id);
            requestAnimationFrame(() =>
              document.querySelector<HTMLElement>('.chat-tab-main[aria-current="true"]')?.focus());
            return;
          }
          const next = rovingIndex(e.key, idx, mains.length, "horizontal");
          if (next >= 0) { e.preventDefault(); mains[next]?.focus(); }
        }}>
        {tabs.map((t) => {
          const isActive = activeId === t.id;
          const isSplit = paneIds.length > 1 && paneIds.includes(t.id);
          return (
            <div
              key={t.id}
              className={`chat-tab ${isActive ? "on" : ""} ${isSplit ? "split" : ""}`}
            >
              <button
                type="button"
                aria-current={isActive ? "true" : undefined}
                tabIndex={isActive ? 0 : -1}
                className="chat-tab-main"
                onClick={() => onActivate(t.id)}
                
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onActivate(t.id);
                  }
                }}
              >
                {t.kind === "terminal" ? (
                  <AgentIcon agent="terminal" size={13} />
                ) : (
                  <AgentIcon agent={t.agent} size={13} />
                )}
                <span className="chat-tab-label">{t.label}</span>
                <span
                  className="chat-dot"
                  title={statusLabel(t.status || "")}
                  role="img"
                  aria-label={statusLabel(t.status || "")}
                  style={{ background: statusColor(t.status || "") }}
                />
              </button>
              <button
                type="button"
                className="chat-tab-x"
                tabIndex={-1}
                onClick={(e) => {
                  e.stopPropagation();
                  onClose(t.id);
                }}
                aria-label={`Close ${t.label} (Delete key on the tab)`}
              >
                <X size={12} strokeWidth={1.75} aria-hidden="true" />
              </button>
            </div>
          );
        })}
        <button
          className="chat-tab-new"
          onClick={onNewTab}
          title="New terminal tab"
        >
          <Plus size={13} strokeWidth={1.75} /> Terminal
        </button>
      </div>
      <div className="chat-tabbar-ctl">
        <button
          className={`chat-ctl ${paneIds.length > 1 ? "on" : ""}`}
          onClick={() => onSplit()}
          title={
            paneIds.length >= 4
              ? "Four panes max — close one to add another"
              : paneIds.length > 1
                ? `Add another pane (${paneIds.length}/4) — any agent`
                : "Split view — add a second conversation, any agent"
          }
          disabled={!activeId && !tabs.some((t) => t.kind === "agent")}
          aria-label={paneIds.length > 1 ? "Add pane" : "Split view"}
        >
          <Columns2 size={14} strokeWidth={1.75} />{" "}
          <span>{paneIds.length > 1 ? `Add pane ${paneIds.length}/4` : "Split View"}</span>
        </button>
      </div>
    </div>
  );
}
