import { useEffect, useState } from "react";
import {
  LayoutDashboard,
  MessageSquare,
  Search,
  Settings2,
  Users,
  X,
} from "lucide-react";
import { DESTINATIONS } from "./Sidebar";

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
}: {
  page: string;
  multi: boolean;
  go: (p: string) => void;
  onMulti: (v: boolean) => void;
  onPalette: () => void;
}) {
  const [adminOpen, setAdminOpen] = useState(false);
  const inChat = page === "chat";
  const inAdmin = ADMIN.some((d) =>
    d.sections.some((s) => s.id === page),
  );

  useEffect(() => {
    if (!adminOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setAdminOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [adminOpen]);

  const item = (
    label: string,
    Icon: typeof MessageSquare,
    active: boolean,
    onClick: () => void,
  ) => (
    <button
      type="button"
      className={`phone-nav-item ${active ? "active" : ""}`}
      aria-current={active ? "page" : undefined}
      onClick={onClick}
    >
      <Icon size={20} strokeWidth={1.75} aria-hidden="true" />
      <span>{label}</span>
    </button>
  );

  return (
    <>
      {adminOpen && (
        <div className="phone-sheet-wrap" role="dialog" aria-label="Admin">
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
      <nav className="phone-nav" aria-label="Primary">
        {item("Chat", MessageSquare, inChat && !multi, () => onMulti(false))}
        {item("Multi", Users, inChat && multi, () => onMulti(true))}
        {item("Status", LayoutDashboard, page === "overview", () =>
          go("overview"),
        )}
        {item("Admin", Settings2, inAdmin || adminOpen, () =>
          setAdminOpen((v) => !v),
        )}
      </nav>
    </>
  );
}
