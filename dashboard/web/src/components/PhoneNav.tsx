import { useEffect, useRef, useState } from "react";
import { rovingIndex, trapTab, focusablesIn } from "../lib/keyboard";
import {
  LayoutDashboard,
  MessageSquare,
  Search,
  Settings2,
  X,
} from "lucide-react";
import { DESTINATIONS } from "./Sidebar";
import AgentIcon from "../pages/chat/AgentIcon";

/* Phone-only primary navigation (<=640px, see styles/phone.css).
   Chat and Multi-Chat are the product; everything else lives behind
   one Admin sheet. iPad/desktop keep the sidebar exactly as-is. */

const ADMIN = DESTINATIONS.filter(
  (d) => d.id !== "chat" && d.id !== "overview",
);

export default function PhoneNav({
  page,
  multi,
  go,
  onMulti,
  onPalette,
  onPrefetch,
}: {
  page: string;
  multi: boolean;
  go: (p: string) => void;
  onMulti: (v: boolean) => void;
  onPalette: () => void;
  onPrefetch?: (page: string) => void;
}) {
  const [adminOpen, setAdminOpen] = useState(false);
  const inChat = page === "chat";
  const inAdmin = ADMIN.some((d) =>
    d.sections.some((s) => s.id === page),
  );

  const sheetRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!adminOpen) return;
    const prev = document.activeElement as HTMLElement | null;
    focusablesIn(sheetRef.current)[0]?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setAdminOpen(false);
      trapTab(e, sheetRef.current);
      const items = focusablesIn(sheetRef.current);
      const idx = items.indexOf(document.activeElement as HTMLElement);
      const next = rovingIndex(e.key, idx, items.length, "vertical");
      if (next >= 0) { e.preventDefault(); items[next]?.focus(); }
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      prev?.focus?.();
    };
  }, [adminOpen]);

  const item = (
    label: string,
    Icon: typeof MessageSquare,
    active: boolean,
    onClick: () => void,
    prefetchPage?: string,
  ) => (
    <button
      type="button"
      className={`phone-nav-item ${active ? "active" : ""}`}
      aria-current={active ? "page" : undefined}
      onTouchStart={() => prefetchPage && onPrefetch?.(prefetchPage)}
      onMouseEnter={() => prefetchPage && onPrefetch?.(prefetchPage)}
      onClick={onClick}
    >
      <Icon size={20} strokeWidth={1.75} aria-hidden="true" />
      <span>{label}</span>
    </button>
  );

  return (
    <>
      {adminOpen && (
        <div className="phone-sheet-wrap" role="dialog" aria-modal="true" aria-label="Admin" ref={sheetRef}>
          <div
            className="phone-sheet-scrim"
            onClick={() => setAdminOpen(false)}
          />
          <div className="phone-sheet">
            <div className="phone-sheet-head">
              <span>Admin</span>
              <button
                type="button"
                className="icon-btn"
                aria-label="Close admin"
                onClick={() => setAdminOpen(false)}
              >
                <X size={16} strokeWidth={1.75} aria-hidden="true" />
              </button>
            </div>
            <button
              type="button"
              className="phone-sheet-row"
              onClick={() => {
                setAdminOpen(false);
                onPalette();
              }}
            >
              <Search size={17} strokeWidth={1.75} aria-hidden="true" />
              <span>Search pages</span>
            </button>
            {ADMIN.map((d) => (
              <div key={d.id}>
                <div className="phone-sheet-group">{d.label}</div>
                {d.sections.map((s) => {
                  const Icon = s.icon;
                  return (
                    <button
                      key={s.id}
                      type="button"
                      className={`phone-sheet-row ${
                        page === s.id ? "active" : ""
                      }`}
                      aria-current={page === s.id ? "page" : undefined}
                      onTouchStart={() => onPrefetch?.(s.id)}
                      onMouseEnter={() => onPrefetch?.(s.id)}
                      onFocus={() => onPrefetch?.(s.id)}
                      onClick={() => {
                        setAdminOpen(false);
                        go(s.id);
                      }}
                    >
                      <Icon size={17} strokeWidth={1.75} aria-hidden="true" />
                      <span>{s.label}</span>
                    </button>
                  );
                })}
              </div>
            ))}
          </div>
        </div>
      )}
      <nav className="phone-nav" aria-label="Primary" onKeyDown={(e) => {
        const items = Array.from(e.currentTarget.querySelectorAll<HTMLElement>(".phone-nav-item"));
        const idx = items.indexOf(document.activeElement as HTMLElement);
        const next = rovingIndex(e.key, idx, items.length, "horizontal");
        if (next >= 0) { e.preventDefault(); items[next]?.focus(); }
      }}>
        {item("Chat", MessageSquare, inChat && !multi, () => onMulti(false), "chat")}
        <button
          type="button"
          className={`phone-nav-item ${inChat && multi ? "active" : ""}`}
          aria-current={inChat && multi ? "page" : undefined}
          onClick={() => onMulti(true)}
        >
          <AgentIcon agent="multi" size={20} />
          <span>Multi</span>
        </button>
        {item("Status", LayoutDashboard, page === "overview", () =>
          go("overview"), "overview",
        )}
        {item("Admin", Settings2, inAdmin || adminOpen, () =>
          setAdminOpen((v) => !v),
        )}
      </nav>
    </>
  );
}
