import { Notification, relTime } from "./types";

// Notification popover — activity feed with deep links.
export default function NotificationCentre({
  open,
  notifications,
  onClose,
  onRead,
  onOpenSession,
}: {
  open: boolean;
  notifications: Notification[];
  onClose: () => void;
  onRead: (ids: string[] | null) => void;
  onOpenSession: (agent: string, sessionId: string) => void;
}) {
  if (!open) return null;
  return (
    <div className="chat-notif-pop" role="dialog" aria-label="Notifications">
      <div className="chat-notif-head">
        <span>Notifications</span>
        <button className="chat-link" onClick={() => onRead(null)}>
          Mark all read
        </button>
      </div>
      <div className="chat-notif-list">
        {notifications.length === 0 && (
          <div className="chat-empty-sm">No notifications.</div>
        )}
        {notifications.map((n) => {
          const color =
            n.kind === "done"
              ? "var(--ok)"
              : n.kind === "failed"
                ? "var(--bad)"
                : "var(--info)";
          return (
            <div
              key={n.id}
              className={`chat-notif ${n.read ? "read" : ""}`}
              onClick={() => {
                onRead([n.id]);
                if (n.session_id) onOpenSession(n.agent, n.session_id);
                onClose();
              }}
            >
              <span className="chat-dot" style={{ background: color }} />
              <div className="chat-notif-main">
                <div className="chat-notif-title">{n.title}</div>
                <div className="chat-notif-body">{n.body}</div>
              </div>
              <span className="chat-notif-time">{relTime(n.ts)}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}
