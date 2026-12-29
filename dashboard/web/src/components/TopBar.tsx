import { useEffect, useState } from "react";
import { Bell, Menu, LogOut, Search } from "lucide-react";
import { destinationForPage, sectionForPage } from "./Sidebar";
import { api } from "../lib/api";
import { collapseNotifications } from "../lib/humanise";
import { CurrentModelPill } from "./OverviewSwitcher";

export default function TopBar({
  page,
  onMenu,
  onPalette,
}: {
  page: string;
  onMenu: () => void;
  onPalette: () => void;
}) {
  const destination = destinationForPage(page);
  const section = sectionForPage(page);
  const grouped = destination.sections.length > 1;
  // Bell outside Chat too (swarm4: unread was invisible from the
  // landing page). Same badge math as Chat; click lands in Chat
  // with the panel open. Hidden in Chat, which has its own bell.
  const [unread, setUnread] = useState(0);
  useEffect(() => {
    if (page === "chat") return;
    let live = true;
    const load = () =>
      api.chatNotifications()
        .then((n) => {
          if (live)
            setUnread(collapseNotifications(
              (n.notifications || []).filter(
                (x: { read?: number; kind: string }) => !x.read && x.kind !== "done"),
            ).length);
        })
        .catch(() => {});
    void load();
    // Skip hidden tabs: every poll pays tunnel latency + counts
    // against the ngrok request quota. 60s is plenty for a badge/pill.
    const t = setInterval(() => { if (!document.hidden) void load(); }, 60000);
    return () => { live = false; clearInterval(t); };
  }, [page]);
  return (
    <header className="topbar">
      <button
        className="icon-btn mobile-menu"
        onClick={onMenu}
        aria-label="Menu"
      >
        <Menu size={15} strokeWidth={1.75} aria-hidden="true" />
      </button>
      <div className="crumb">
        Atlas <span className="crumb-sep">/</span>{" "}
        {grouped ? (
          <>
            <span>{destination.label}</span>{" "}
            <span className="crumb-sep">/</span>{" "}
            <strong>{section.label}</strong>
          </>
        ) : (
          <strong>{destination.label}</strong>
        )}
      </div>
      <div className="topbar-right">
        <CurrentModelPill />
        {page !== "chat" && (
          <button
            type="button"
            className="icon-btn topbar-bell"
            aria-label={unread > 0 ? `Notifications, ${unread} unread — open in Chat` : "Notifications — open in Chat"}
            title="Notifications"
            onClick={() => {
              try { sessionStorage.setItem("atlas.open-notifications", "1"); } catch { /* ignore */ }
              location.hash = "#/chat";
            }}
          >
            <Bell size={15} strokeWidth={1.75} aria-hidden="true" />
            {unread > 0 && <span className="chat-bell-badge">{unread > 99 ? "99+" : unread}</span>}
          </button>
        )}
        <button
          type="button"
          className="palette-trigger"
          onClick={onPalette}
          aria-label="Search pages (Control K)"
          title="Search pages (Ctrl+K)"
        >
          <Search size={14} strokeWidth={1.75} aria-hidden="true" />
          <span className="palette-trigger-text">Search pages</span>
          <kbd aria-hidden="true">Ctrl K</kbd>
        </button>
        <button
          className="icon-btn"
          aria-label="Sign out"
          title="Sign out"
          onClick={async () => {
            try {
              await api.logout();
            } finally {
              location.reload();
            }
          }}
        >
          <LogOut size={14} strokeWidth={1.75} aria-hidden="true" />
        </button>
      </div>
    </header>
  );
}
