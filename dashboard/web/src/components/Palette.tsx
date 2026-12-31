import { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import { NAV } from "./Sidebar";
import { rankPalette, trapTab } from "../lib/keyboard";

/* Shared navigation flag: set by go() before onGo so the close-cleanup
   knows focus belongs to the destination page, not the palette trigger. */
const navigatedShared = { current: false };

type PaletteItem = { id: string; label: string; action: string; sectionLabel?: string; destinationLabel?: string };
const ACTIONS: PaletteItem[] = [
  { id: "chat", label: "Chat — new session", action: "new-session" },
  { id: "chat", label: "Chat — open terminal", action: "new-terminal" },
  { id: "system", label: "Services — run doctor", action: "doctor" },
];

/* Ctrl+K. One box over the page — not a modal, the workspace stays as it is and
   a press anywhere else closes it. Type to filter the pages, arrow keys to move,
   Enter to go. */
export default function Palette({
  open,
  onClose,
  onGo,
  onPrefetch,
}: {
  open: boolean;
  onClose: () => void;
  onGo: (page: string) => void;
  onPrefetch?: (page: string) => void;
}) {
  const [q, setQ] = useState("");
  const [i, setI] = useState(0);
  const box = useRef<HTMLInputElement>(null);
  const dialog = useRef<HTMLDivElement>(null);

  // Destinations PLUS the top actions chat users reach for - the palette
  // earns its place beyond duplicating the sidebar list. Module-level
  // constant (below): a render-local array made the memo "miss" a dep
  // on identity churn every render.
  const items = useMemo(() => {
    const pages: PaletteItem[] = NAV.map((n) => ({
      id: n.id, label: n.label, action: "",
      sectionLabel: n.sectionLabel, destinationLabel: n.destination.label,
    }));
    // Exact pages outrank actions: "chat"/"settings" + Enter opens the
    // page, never creates a session / runs doctor (critic item 6).
    return rankPalette([...ACTIONS.map((a) => ({ ...a })), ...pages], q);
  }, [q]);

  useEffect(() => {
    if (!open) return;
    // Remember where focus was BEFORE the palette stole it - but never
    // restore blindly: after Enter-navigation the new page owns focus, and
    // restoring to a stale element (often the palette trigger's sibling
    // that is about to re-render) swallowed the next Ctrl+K toggle.
    const prevFocus = document.activeElement as HTMLElement | null;
    const navigated = navigatedShared;
    setQ("");
    setI(0);
    const t = setTimeout(() => box.current?.focus(), 20);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    navigated.current = false;
    return () => {
      clearTimeout(t);
      window.removeEventListener("keydown", onKey);
      if (!navigated.current) prevFocus?.focus?.();
    };
  }, [open, onClose]);

  useEffect(() => setI(0), [q]);

  /* Highlighted row = intent: warm its chunk while the user reads. */
  useEffect(() => {
    if (open && items[i]) onPrefetch?.(items[i].id);
  }, [open, items, i, onPrefetch]);

  if (!open) return null;

  const goTo = (it: { id: string; action?: string }) => {
    navigatedShared.current = true;
    if (it.action) {
      try {
        sessionStorage.setItem("atlas.palette-action", it.action);
      } catch {
        /* best-effort */
      }
      // Live signal for an already-mounted destination page (visited
      // pages stay mounted; a mount-only consumer would never re-run).
      // The stashed flag remains the path for a not-yet-mounted page,
      // and consumers clear it before acting so it fires exactly once.
      window.dispatchEvent(new Event("atlas-palette-action"));
    }
    onGo(it.id);
    onClose();
  };

  return (
    <div
      className="palette-scrim"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
    >
      <div className="palette" role="dialog" aria-modal="true" aria-label="Command palette" ref={dialog} onKeyDown={(e) => trapTab(e.nativeEvent, dialog.current)}>
        <div className="palette-input">
          <Search size={14} strokeWidth={1.75} />
          <input
            ref={box}
            role="combobox"
            aria-expanded={true}
            aria-controls="palette-listbox"
            aria-activedescendant={items[i] ? `palette-opt-${items[i].id}-${items[i].action || "page"}` : undefined}
            aria-label="Go to a page"
            value={q}
            placeholder="Go to a page…"
            onChange={(e) => setQ(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Escape") onClose();
              if (e.key === "ArrowDown") {
                e.preventDefault();
                setI((x) => (x + 1) % Math.max(1, items.length));
              }
              if (e.key === "ArrowUp") {
                e.preventDefault();
                setI((x) => (x - 1 + items.length) % Math.max(1, items.length));
              }
              if (e.key === "Enter" && items[i]) goTo(items[i]);
            }}
          />
        </div>
        <div className="palette-list" role="listbox" id="palette-listbox">
          {items.length === 0 && (
            <div className="palette-empty">Nothing matches “{q}”</div>
          )}
          {items.map((it, n) => {
            const Icon = NAV.find((x) => x.id === it.id)?.icon;
            return (
              <button
                key={`${it.id}-${it.action || "page"}`}
                id={`palette-opt-${it.id}-${it.action || "page"}`}
                role="option"
                aria-selected={n === i}
                tabIndex={-1}
                className={`palette-row ${n === i ? "active" : ""}`}
                onMouseEnter={() => { setI(n); onPrefetch?.(it.id); }}
                onClick={() => goTo(it)}
              >
                {Icon && <Icon size={13} strokeWidth={1.75} aria-hidden="true" />}
                <span>{it.label}</span>{it.action && <span className="palette-action-tag">action</span>}
              </button>
            );
          })}
        </div>
        <div className="palette-foot">
          <span>↑↓ move</span>
          <span>Enter open</span>
          <span>Esc close</span>
        </div>
      </div>
    </div>
  );
}
