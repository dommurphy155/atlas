import { Tab } from "./types";

// Workspace tab bar — open agent sessions and terminals, close, new tab.
export default function TabBar({
  tabs,
  activeId,
  onActivate,
  onClose,
  onNewTab,
}: {
  tabs: Tab[];
  activeId: string;
  onActivate: (id: string) => void;
  onClose: (id: string) => void;
  onNewTab: () => void;
}) {
  return (
    <div className="chat-tabbar" role="tablist">
      {tabs.map((t) => (
        <div
          key={t.id}
          role="tab"
          aria-selected={activeId === t.id}
          className={`chat-tab ${activeId === t.id ? "on" : ""}`}
          onClick={() => onActivate(t.id)}
        >
          <span
            className="chat-dot"
            style={{
              background:
                t.kind === "terminal" ? "var(--info)" : "var(--accent)",
            }}
          />
          <span className="chat-tab-label">{t.label}</span>
          <button
            className="chat-tab-x"
            onClick={(e) => {
              e.stopPropagation();
              onClose(t.id);
            }}
            aria-label="Close tab"
          >
            ×
          </button>
        </div>
      ))}
      <button className="chat-tab-new" onClick={onNewTab}>
        + New Tab
      </button>
    </div>
  );
}
