import { useEffect, useRef, useState } from "react";
import { CheckCircle2, Info, XCircle, BellOff } from "lucide-react";
import { Notification, relTime } from "./types";
import { collapseNotifications, sanitiseNotifBody } from "../../lib/humanise";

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
  const [filter, setFilter] = useState<"all" | "unread" | "failed">("all");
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

  const groups = collapseNotifications(notifications);
  // The badge counts unread non-completion groups; those exact rows
  // lead under "Needs attention" so badge 4 vs 36 rows is findable.
  const attention = groups.filter((g) => g.unread && g.item.kind !== "done");
  const rest = groups.filter((g) => !(g.unread && g.item.kind !== "done"));
  const visible = (list: typeof groups) =>
    list.filter((g) => filter === "all" || (filter === "unread" ? g.unread : g.item.kind === "failed"));

  const row = ({ item: n, count, ids, sessionIds, unread }: (typeof groups)[number]) => (
    <div key={n.id} className={`chat-notif ${unread ? "unread" : "read"}`}>
      <div className="chat-notif-ic">{icon(n.kind)}</div>
      <div className="chat-notif-main">
        <div className="chat-notif-title">
          {unread && <span className="chat-notif-dot" aria-label="unread" />}
          {n.title}
          {count > 1 && (
            <span className="chat-notif-count"
              title={sessionIds.length > 1
                ? `${count} identical notifications across ${sessionIds.length} sessions`
                : `${count} identical notifications`}>
              ×{count}
            </span>
          )}
        </div>
        <div className="chat-notif-body">{sanitiseNotifBody(n.body)}</div>
        <div className="chat-notif-meta">
          <span>
            {relTime(n.ts)}
            {count > 1 && sessionIds.length > 1 &&
              ` · ${count} across ${sessionIds.length} sessions`}
          </span>
          <button
            className="chat-view-btn"
            onClick={() => {
              onRead(ids);
              if (n.session_id) onOpenSession(n.agent, n.session_id);
              onClose();
            }}
          >
            {count > 1 ? "Open latest" : "Open"}
          </button>
        </div>
      </div>
    </div>
  );

  return (
    <>
      <div className="chat-notif-backdrop" onClick={onClose} />
      <div className="chat-notif-pop" role="dialog" aria-label="Notifications" ref={boxRef}>
        <div className="chat-notif-head">
          <span>Notifications</span>
          <button className="chat-link" onClick={onReadAll}>Mark all as read</button>
          <button className="modal-close" onClick={onClose} aria-label="Close notifications">×</button>
        </div>
        <div className="chat-notif-explain">
          Badge counts the “Needs attention” groups below. Completions list under Earlier and never badge.
        </div>
        <div className="seg chat-notif-filter" role="group" aria-label="Notification filter">
          {(["all", "unread", "failed"] as const).map((f) => (
            <button key={f} type="button" className={filter === f ? "on" : ""}
              aria-pressed={filter === f} onClick={() => setFilter(f)}>
              {f === "failed" ? "errors" : f}
            </button>
          ))}
        </div>
        <div className="chat-notif-list">
          {notifications.length === 0 && (
            <div className="chat-notif-empty">
              <BellOff size={20} strokeWidth={1.75} />
              <span>You're all caught up.</span>
            </div>
          )}
          {filter === "all" && attention.length > 0 && (
            <>
              <div className="chat-notif-section">
                Needs attention · {attention.length} unread
              </div>
              {attention.map(row)}
              {rest.length > 0 && (
                <div className="chat-notif-section">
                  Earlier &amp; completions · {rest.length} groups
                </div>
              )}
              {rest.map(row)}
            </>
          )}
          {filter !== "all" && visible(groups).map(row)}
          {filter !== "all" && visible(groups).length === 0 && (
            <div className="chat-notif-empty"><span>Nothing in this filter.</span></div>
          )}
        </div>
      </div>
    </>
  );
}
