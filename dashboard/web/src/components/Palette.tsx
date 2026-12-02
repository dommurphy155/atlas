import { useEffect, useMemo, useRef, useState } from "react";
import { Search } from "lucide-react";
import { NAV } from "./Sidebar";

/* Ctrl+K. One box over the page — not a modal, the workspace stays as it is and
   a press anywhere else closes it. Type to filter the pages, arrow keys to move,
   Enter to go. */
export default function Palette({
  open,
  onClose,
  onGo,
}: {
  open: boolean;
  onClose: () => void;
  onGo: (page: string) => void;
}) {
  const [q, setQ] = useState("");
  const [i, setI] = useState(0);
  const box = useRef<HTMLInputElement>(null);

  const items = useMemo(() => {
    const needle = q.trim().toLowerCase();
    if (!needle) return NAV.map((n) => ({ id: n.id, label: n.label }));
    return NAV
      .filter((n) => n.label.toLowerCase().includes(needle) || n.id.includes(needle))
      .map((n) => ({ id: n.id, label: n.label }));
  }, [q]);

  useEffect(() => {
    if (!open) return;
    setQ("");
    setI(0);
    const t = setTimeout(() => box.current?.focus(), 20);
    return () => clearTimeout(t);
  }, [open]);

  useEffect(() => setI(0), [q]);

  if (!open) return null;

  const go = (id: string) => {
    onGo(id);
    onClose();
  };

  return (
    <div
      className="palette-scrim"
      onMouseDown={(e) => e.target === e.currentTarget && onClose()}
    >
      <div className="palette" role="dialog" aria-modal="true" aria-label="Command palette">
        <div className="palette-input">
          <Search size={14} />
          <input
            ref={box}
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
              if (e.key === "Enter" && items[i]) go(items[i].id);
            }}
          />
        </div>
        <div className="palette-list">
          {items.length === 0 && (
            <div className="palette-empty">Nothing matches “{q}”</div>
          )}
          {items.map((it, n) => {
            const Icon = NAV.find((x) => x.id === it.id)?.icon;
            return (
              <button
                key={it.id}
                className={`palette-row ${n === i ? "active" : ""}`}
                onMouseEnter={() => setI(n)}
                onClick={() => go(it.id)}
              >
                {Icon && <Icon size={13} />}
                <span>{it.label}</span>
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
