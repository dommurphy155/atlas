import { Menu, LogOut, Search } from "lucide-react";
import { destinationForPage, sectionForPage } from "./Sidebar";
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
  const destination = destinationForPage(page);
  const section = sectionForPage(page);
  const grouped = destination.sections.length > 1;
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
