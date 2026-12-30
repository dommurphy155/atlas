import { ReactNode, useEffect, useRef } from "react";

export type MenuItem = {
  label: string;
  icon?: ReactNode;
  hint?: string;
  danger?: boolean;
  disabled?: boolean;
  onClick: () => void;
};

// A compact popover menu. It closes on Escape, on outside click, and after an
// action; the first enabled item receives focus so keyboard users land inside
// the menu instead of on the trigger again.
export default function Menu({
  open,
  onClose,
  items,
  placement = "down",
}: {
  open: boolean;
  onClose: () => void;
  items: MenuItem[];
  placement?: "down" | "up";
}) {
  const ref = useRef<HTMLDivElement>(null);
  // Keep the latest close handler without making it an effect dependency:
  // streaming re-renders would otherwise re-run the effect and keep stealing
  // focus back to the first item while the menu is open. Refreshed in an
  // effect (post-commit), never during render.
  const closeRef = useRef(onClose);
  useEffect(() => { closeRef.current = onClose; }, [onClose]);

  useEffect(() => {
    if (!open) return;
    const prevFocus = document.activeElement as HTMLElement | null;
    let tabbedAway = false;
    const itemEls = () =>
      Array.from(
        ref.current?.querySelectorAll<HTMLButtonElement>(
          "button:not(:disabled)",
        ) ?? [],
      );
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Tab") { tabbedAway = true; closeRef.current(); return; }
      if (e.key === "Escape") {
        closeRef.current();
        return;
      }
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp" && e.key !== "Home" && e.key !== "End")
        return;
      const items = itemEls();
      if (!items.length) return;
      e.preventDefault();
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      let next = idx;
      if (e.key === "ArrowDown") next = idx < 0 ? 0 : (idx + 1) % items.length;
      if (e.key === "ArrowUp") next = idx < 0 ? items.length - 1 : (idx - 1 + items.length) % items.length;
      if (e.key === "Home") next = 0;
      if (e.key === "End") next = items.length - 1;
      items[next]?.focus();
    };
    window.addEventListener("keydown", onKey);
    itemEls()[0]?.focus();
    return () => {
      window.removeEventListener("keydown", onKey);
      if (!tabbedAway) prevFocus?.focus?.();
    };
  }, [open]);

  if (!open) return null;

  return (
    <>
      <div className="chat-menu-scrim" onClick={onClose} />
      <div
        className={`chat-menu ${placement === "up" ? "up" : ""}`}
        role="menu"
        ref={ref}
      >
        {items.length === 0 && (
          <div className="chat-menu-empty">Nothing available</div>
        )}
        {items.map((it, i) => (
          <button
            key={`${it.label}-${i}`}
            role="menuitem"
            className={`chat-menu-item ${it.danger ? "danger" : ""}`}
            disabled={it.disabled}
            onClick={() => {
              onClose();
              it.onClick();
            }}
          >
            {it.icon}
            <span className="chat-menu-label">{it.label}</span>
            {it.hint && <span className="chat-menu-hint">{it.hint}</span>}
          </button>
        ))}
      </div>
    </>
  );
}
