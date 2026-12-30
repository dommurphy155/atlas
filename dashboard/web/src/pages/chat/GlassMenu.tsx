import { ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";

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
  const [pos, setPos] = useState<React.CSSProperties | null>(null);
  const [mounted, setMounted] = useState(open);
  const [closing, setClosing] = useState(false);

  /* Viewport-clamped fixed positioning. Absolute bottom:100% opened the
     room folder picker at y≈-82 (invisible) because its anchor sits at
     the top of the room, and clipped the approval menu at edges. Flip
     to whichever side has room, clamp inside an 8px viewport margin,
     cap height so the menu scrolls instead of leaving the screen. */
  useLayoutEffect(() => {
    if (!open) { setPos(null); return; }
    const place = () => {
      const menu = ref.current;
      const anchor = menu?.parentElement;
      if (!menu || !anchor) return;
      const a = anchor.getBoundingClientRect();
      const margin = 8;
      const width = Math.min(menu.offsetWidth || 280, window.innerWidth - margin * 2);
      const height = menu.scrollHeight || menu.offsetHeight || 300;
      const above = a.top - margin;
      const below = window.innerHeight - a.bottom - margin;
      const goUp = placement === "up" ? above >= Math.min(height, 220) || above > below
        : below < Math.min(height, 220) && above > below;
      const maxHeight = Math.max(160, (goUp ? above : below) - 8);
      const shown = Math.min(height, maxHeight);
      const top = goUp
        ? Math.max(margin, a.top - shown - 8)
        : Math.min(window.innerHeight - margin - shown, a.bottom + 8);
      let left = align === "right" ? a.right - width : a.left;
      left = Math.max(margin, Math.min(left, window.innerWidth - margin - width));
      // bottom/right auto: the .up/.align classes set them, and fixed
      // positioning with both top+bottom stretches off-screen.
      setPos({ position: "fixed", top, left, width, maxHeight,
        overflowY: "auto", bottom: "auto", right: "auto" });
    };
    place();
    // Content (folder results) changes height after mount: re-place once
    // the first paint settles, and on resize/scroll while open.
    const raf = requestAnimationFrame(place);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open, mounted, placement, align]);
  const closeRef = useRef(onClose);
  const focusDoneRef = useRef(false);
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
    if (!open) { focusDoneRef.current = false; return; }
    if (!mounted) return;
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
      if (!["ArrowDown","ArrowUp","Home","End"].includes(e.key)) return;
      const items = itemEls();
      if (!items.length) return;
      e.preventDefault();
      const idx = items.indexOf(document.activeElement as HTMLButtonElement);
      const next =
        e.key === "Home" ? 0
          : e.key === "End" ? items.length - 1
          : e.key === "ArrowDown"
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
    let raf = 0;
    if (!focusDoneRef.current) {
      focusDoneRef.current = true;
      // Next frame: the menu is visibility:hidden until positioned,
      // and a hidden element silently refuses focus.
      raf = requestAnimationFrame(() => {
        const selected = ref.current?.querySelector<HTMLButtonElement>(
          'button[aria-checked="true"]:not(:disabled)',
        );
        (selected || itemEls()[0])?.focus();
      });
    }
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("keydown", onKey);
      if (!tabbedAway) prevFocus?.focus?.();
    };
  }, [open, mounted]);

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
        style={pos ?? { visibility: "hidden" }}
      >
        {children}
      </div>
    </>
  );
}
