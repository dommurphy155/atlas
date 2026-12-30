import { useEffect, useRef } from "react";
import { X } from "lucide-react";
import { trapTab } from "../../lib/keyboard";

// Keyboard shortcuts overlay. Every row is a real, implemented binding
// (Chat.tsx key handler + Composer). Plain keys are ignored while typing
// in the composer, search box or terminal; modifier combos still work.

const ROWS: [string, string][] = [
  ["Ctrl/Cmd + K", "Command palette (works inside the terminal too)"],
  ["Ctrl + ]", "Leave the terminal (focus back to the chat)"],
  ["↑ / ↓", "Move through sessions, nav and menus"],
  ["← / →", "Expand / collapse nav groups; move across chat tabs"],
  ["?", "Open / close this shortcuts overlay"],
  ["Ctrl/Cmd + /", "Open / close this shortcuts overlay"],
  ["Ctrl/Cmd + Shift + O", "New chat"],
  ["/  or  Ctrl/Cmd + Shift + F", "Focus session search"],
  ["Ctrl/Cmd + `", "Toggle terminal (opens in the chat folder)"],
  ["Ctrl/Cmd + Shift + A", "Jump to pending approval card"],
  ["Enter", "Send message (in the composer)"],
  ["Shift + Enter", "New line (in the composer)"],
  ["Esc", "Close overlay / menus"],
];

export default function Shortcuts({
  open,
  onClose,
  notifyOn,
  onToggleNotify,
}: {
  open: boolean;
  onClose: () => void;
  notifyOn: boolean;
  onToggleNotify: (on: boolean) => void;
}) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const boxRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const prev = document.activeElement as HTMLElement | null;
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => trapTab(e, boxRef.current);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      prev?.focus?.();
    };
  }, [open]);
  if (!open) return null;
  const permission =
    !("Notification" in window) ? "unsupported" : window.Notification.permission;
  return (
    <div className="chat-shortcuts-scrim" onMouseDown={onClose}>
      <div
        className="chat-shortcuts"
        role="dialog"
        aria-modal="true"
        aria-label="Keyboard shortcuts"
        ref={boxRef}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="chat-shortcuts-head">
          <span>Keyboard shortcuts</span>
          <button
            ref={closeRef}
            type="button"
            className="chat-shortcuts-x"
            aria-label="Close shortcuts"
            onClick={onClose}
          >
            <X size={15} strokeWidth={1.75} />
          </button>
        </div>
        <div className="chat-shortcuts-rows">
          {ROWS.map(([keys, what]) => (
            <div key={keys} className="chat-shortcuts-row">
              <span>{what}</span>
              <kbd>{keys}</kbd>
            </div>
          ))}
        </div>
        <div className="chat-shortcuts-foot">
          <label className="chat-notify-toggle">
            <input
              type="checkbox"
              checked={notifyOn}
              onChange={(e) => onToggleNotify(e.target.checked)}
            />
            <span>
              Notify when a turn finishes or approval is needed —
              including push when the app is closed
            </span>
          </label>
          <div className="chat-shortcuts-note">
            {permission === "unsupported"
              ? "Browser notifications are not supported here."
              : permission === "denied"
                ? "Notifications are blocked in the browser site settings."
                : permission === "granted"
                  ? "Notifications are allowed. Installed as an app, Atlas can also push to this device while closed."
                  : "Turning this on asks the browser for permission."}
          </div>
        </div>
      </div>
    </div>
  );
}
