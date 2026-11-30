import { Session, statusColor, statusLabel, relTime } from "./types";

// Session list for the active agent — create, switch, rename, delete.
export default function SessionSidebar({
  sessions,
  activeId,
  onSelect,
  onNew,
  onRename,
  onDelete,
}: {
  sessions: Session[];
  activeId: string;
  onSelect: (s: Session) => void;
  onNew: () => void;
  onRename: (s: Session) => void;
  onDelete: (s: Session) => void;
}) {
  return (
    <aside className="chat-sessions">
      <div className="chat-sessions-head">
        <span>Sessions</span>
        <button className="btn btn-sm" onClick={onNew}>
          + New
        </button>
      </div>
      <div className="chat-sessions-list">
        {sessions.length === 0 && (
          <div className="chat-empty-sm">No sessions yet — start one.</div>
        )}
        {sessions.map((s) => (
          <div
            key={s.id}
            className={`chat-session ${activeId === s.id ? "on" : ""}`}
            onClick={() => onSelect(s)}
          >
            <span
              className="chat-dot"
              style={{ background: statusColor(s.status) }}
            />
            <div className="chat-session-main">
              <div className="chat-session-title">{s.title}</div>
              <div className="chat-session-meta">
                {statusLabel(s.status)} · {relTime(s.updated_at)}
              </div>
            </div>
            <div className="chat-session-actions">
              <button
                aria-label="Rename"
                onClick={(e) => {
                  e.stopPropagation();
                  onRename(s);
                }}
              >
                ✎
              </button>
              <button
                aria-label="Delete"
                onClick={(e) => {
                  e.stopPropagation();
                  onDelete(s);
                }}
              >
                🗑
              </button>
            </div>
          </div>
        ))}
      </div>
    </aside>
  );
}
