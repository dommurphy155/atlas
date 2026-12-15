import { useEffect, useRef } from "react";
import { CheckCircle2, Info, XCircle, BellOff } from "lucide-react";
import { Notification, relTime } from "./types";

// Floating notification panel — matches the reference: heading + mark-all-read,
// stacked entries with status icon, title, description, timestamp, View button,
// and a "View all notifications" footer.
export default function NotificationCentre({
  open,
  notifications,
  onClose,
  onRead,
  onReadAll,
  onOpenSession,
}: {
  open: boolean;
  notifications: Notification[];
  onClose: () => void;
  onRead: (ids: string[] | null) => void;
  onReadAll: () => void;
  onOpenSession: (agent: string, sessionId: string) => void;
}) {
  const boxRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const prevFocus = document.activeElement as HTMLElement | null;
    boxRef.current
      ?.querySelector<HTMLElement>("button")
      ?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("keydown", onKey);
      prevFocus?.focus?.();
    };
  }, [open, onClose]);

  if (!open) return null;

  const icon = (kind: string) => {
    if (kind === "done") return <CheckCircle2 size={16} color="var(--ok)" />;
    if (kind === "failed") return <XCircle size={16} color="var(--bad)" />;
    return <Info size={16} color="var(--info)" />;
  };

  return (
    <>
      <div className="chat-notif-backdrop" onClick={onClose} />
      <div className="chat-notif-pop" role="dialog" aria-label="Notifications" ref={boxRef}>
        <div className="chat-notif-head">
          <span>Notifications</span>
          <button className="chat-link" onClick={onReadAll}>
            Mark all as read
          </button>
        </div>
        <div className="chat-notif-list">
          {notifications.length === 0 && (
            <div className="chat-notif-empty">
              <BellOff size={20} strokeWidth={1.75} />
              <span>You're all caught up.</span>
            </div>
          )}
          {notifications.map((n) => (
            <div key={n.id} className={`chat-notif ${n.read ? "read" : ""}`}>
              <div className="chat-notif-ic">{icon(n.kind)}</div>
              <div className="chat-notif-main">
                <div className="chat-notif-title">
                  {!n.read && <span className="chat-notif-dot" />}
                  {n.title}
                </div>
                <div className="chat-notif-body">{n.body || "—"}</div>
                <div className="chat-notif-meta">
                  <span>{relTime(n.ts)}</span>
                  <button
                    className="chat-view-btn"
                    onClick={() => {
                      onRead([n.id]);
                      if (n.session_id) onOpenSession(n.agent, n.session_id);
                      onClose();
                    }}
                  >
                    Open
                  </button>
                </div>
              </div>
            </div>
          ))}
        </div>
      </div>
    </>
  );
}
