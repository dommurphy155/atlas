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
  // focus back to the first item while the menu is open.
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeRef.current();
    };
    window.addEventListener("keydown", onKey);
    ref.current
      ?.querySelector<HTMLButtonElement>("button:not(:disabled)")
      ?.focus();
    return () => window.removeEventListener("keydown", onKey);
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
