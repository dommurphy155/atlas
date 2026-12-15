import { ReactNode, useEffect, useRef, useState } from "react";

/* iOS black-glass floating menu: translucent near-black, backdrop blur,
   soft border, rounded, subtle shadow, springy open/close. Reusable —
   the permissions menu uses it now, the folder picker next. The glass
   surface itself is the `.glass-menu` CSS class; this component owns
   the behaviour (scrim, Escape, arrow keys, focus restore, and the
   closing animation, which needs the menu to stay mounted briefly
   after `open` flips false). */
export default function GlassMenu({
  open,
  onClose,
  placement = "up",
  align = "left",
  label,
  className = "",
  children,
}: {
  open: boolean;
  onClose: () => void;
  placement?: "up" | "down";
  align?: "left" | "right";
  label: string;
  className?: string;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const [mounted, setMounted] = useState(open);
  const [closing, setClosing] = useState(false);
  const closeRef = useRef(onClose);
  useEffect(() => {
    closeRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    if (open) {
      setMounted(true);
      setClosing(false);
      return;
    }
    if (!mounted) return;
    setClosing(true);
    const t = setTimeout(() => {
      setMounted(false);
      setClosing(false);
    }, 160);
    return () => clearTimeout(t);
  }, [open, mounted]);

  useEffect(() => {
    if (!open) return;
    const prevFocus = document.activeElement as HTMLElement | null;
    const itemEls = () =>
      Array.from(
        ref.current?.querySelectorAll<HTMLButtonElement>(
          "button:not(:disabled)",
        ) ?? [],
      );
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        closeRef.current();
        return;
      }
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      const items = itemEls();
      if (!items.length) return;
      e.preventDefault();
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      const next =
        e.key === "ArrowDown"
          ? idx < 0
            ? 0
            : (idx + 1) % items.length
          : idx < 0
            ? items.length - 1
            : (idx - 1 + items.length) % items.length;
      items[next]?.focus();
    };
    window.addEventListener("keydown", onKey);
    // Focus the selected item when there is one, else the first.
    const selected = ref.current?.querySelector<HTMLButtonElement>(
      'button[aria-checked="true"]:not(:disabled)',
    );
    (selected || itemEls()[0])?.focus();
    return () => {
      window.removeEventListener("keydown", onKey);
      prevFocus?.focus?.();
    };
  }, [open]);

  if (!mounted) return null;
  return (
    <>
      <div className="glass-menu-scrim" onClick={onClose} />
      <div
        ref={ref}
        role="menu"
        aria-label={label}
        className={`glass-menu ${placement} align-${align} ${
          closing ? "closing" : ""
        } ${className}`}
      >
        {children}
      </div>
    </>
  );
}
