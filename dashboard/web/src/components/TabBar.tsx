import { X, Columns2, Plus } from "lucide-react";
import { NAV } from "./Sidebar";
import { Tab, titleOf } from "../lib/workspace";

/* The tab strip. Tabs are the workspace: each keeps its own page and its own
   state, and the strip is where you move between them. The second pane has its
   own picker so a split can show any two pages side by side. */
export default function TabBar({
  tabs,
  active,
  onFocus,
  onClose,
  onSplit,
  splitOn,
  onOpen,
}: {
  tabs: Tab[];
  active: string;
  onFocus: (id: string) => void;
  onClose: (id: string) => void;
  onSplit: () => void;
  splitOn: boolean;
  onOpen: () => void;
}) {
  return (
    <div className="tabbar" role="tablist">
      <div className="tabbar-scroll">
        {tabs.map((t) => {
          const Icon = NAV.find((n) => n.id === t.page)?.icon;
          return (
            <div
              key={t.id}
              className={`tab ${t.id === active ? "active" : ""}`}
              role="tab"
              aria-selected={t.id === active}
              tabIndex={0}
              onClick={() => onFocus(t.id)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") onFocus(t.id);
                if (e.key === "Delete" || e.key === "Backspace") onClose(t.id);
              }}
              title={titleOf(t.page)}
            >
              {Icon && <Icon size={13} />}
              <span className="tab-label">{titleOf(t.page)}</span>
              <button
                className="tab-x"
                aria-label={`Close ${titleOf(t.page)}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onClose(t.id);
                }}
              >
                <X size={11} />
              </button>
            </div>
          );
        })}
        <button className="tab-add" aria-label="Open a page" onClick={onOpen}>
          <Plus size={13} />
        </button>
      </div>
      <button
        className={`icon-btn tab-split ${splitOn ? "on" : ""}`}
        aria-label={splitOn ? "Close split" : "Split view"}
        title={splitOn ? "Close split (Ctrl+Shift+Enter)" : "Split view (Ctrl+Shift+Enter)"}
        onClick={onSplit}
      >
        <Columns2 size={14} />
      </button>
    </div>
  );
}
