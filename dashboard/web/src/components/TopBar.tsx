import { Menu, LogOut, Search } from "lucide-react";
import { NAV } from "./Sidebar";
import { api } from "../lib/api";

export default function TopBar({
  page,
  onMenu,
  onPalette,
}: {
  page: string;
  onMenu: () => void;
  onPalette: () => void;
}) {
  const label = NAV.find((n) => n.id === page)?.label || page;
  return (
    <header className="topbar">
      <button
        className="icon-btn mobile-menu"
        onClick={onMenu}
        aria-label="Menu"
      >
        <Menu size={15} strokeWidth={1.5} aria-hidden="true" />
      </button>
      <div className="crumb">
        Atlas <span style={{ opacity: 0.4 }}>/</span> <strong>{label}</strong>
      </div>
      <div className="topbar-right">
        <button
          type="button"
          className="palette-trigger"
          onClick={onPalette}
          aria-label="Search pages (Control K)"
          title="Search pages (Ctrl+K)"
        >
          <Search size={14} strokeWidth={1.5} aria-hidden="true" />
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
          <LogOut size={14} strokeWidth={1.5} aria-hidden="true" />
        </button>
      </div>
    </header>
  );
}
