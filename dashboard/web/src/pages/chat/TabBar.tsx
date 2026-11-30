import { Columns2, Maximize2, X, Plus } from "lucide-react";
import { Tab, statusColor } from "./types";
import AgentIcon from "./AgentIcon";

// Workspace tab bar — agent/terminal tabs with icons, status dots, close,
// plus New Tab, Split View and Expand controls (per the reference).
export default function TabBar({
  tabs,
  activeId,
  split,
  splitId,
  onActivate,
  onSplit,
  onClose,
  onNewTab,
  onExpand,
}: {
  tabs: Tab[];
  activeId: string;
  split: boolean;
  splitId: string;
  onActivate: (id: string) => void;
  onSplit: (id: string) => void;
  onClose: (id: string) => void;
  onNewTab: () => void;
  onExpand: () => void;
}) {
  return (
    <div className="chat-tabbar">
      <div className="chat-tabs-scroll" role="tablist">
        {tabs.map((t) => {
          const isActive = activeId === t.id;
          const isSplit = split && splitId === t.id;
          return (
            <div
              key={t.id}
              role="tab"
              aria-selected={isActive}
              tabIndex={isActive ? 0 : -1}
              className={`chat-tab ${isActive ? "on" : ""} ${isSplit ? "split" : ""}`}
              onClick={() => onActivate(t.id)}
              onDoubleClick={() => onSplit(t.id)}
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
                style={{ background: statusColor(t.status || "") }}
              />
              <button
                className="chat-tab-x"
                onClick={(e) => {
                  e.stopPropagation();
                  onClose(t.id);
                }}
                aria-label="Close tab"
              >
                <X size={12} />
              </button>
            </div>
          );
        })}
        <button
          className="chat-tab-new"
          onClick={onNewTab}
          title="New terminal tab"
        >
          <Plus size={13} /> New Tab
        </button>
      </div>
      <div className="chat-tabbar-ctl">
        <button
          className={`chat-ctl ${split ? "on" : ""}`}
          onClick={() => onSplit(activeId)}
          title="Toggle split view"
          disabled={!activeId}
        >
          <Columns2 size={14} /> Split View
        </button>
        <button className="chat-ctl" onClick={onExpand} title="Expand">
          <Maximize2 size={14} />
        </button>
      </div>
    </div>
  );
}
