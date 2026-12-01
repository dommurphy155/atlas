import { CheckCircle2, XCircle, Plus, Pencil } from "lucide-react";
import { Session, statusColor, statusLabel, relTime } from "./types";
import AgentIcon from "./AgentIcon";

function StatusGlyph({ status }: { status: string }) {
  if (status === "done") return <CheckCircle2 size={14} color="var(--ok)" />;
  if (status === "failed") return <XCircle size={14} color="var(--bad)" />;
  return (
    <span className="chat-dot" style={{ background: statusColor(status) }} />
  );
}

// Session list — rich cards with status glyph, title, meta, activity bar,
// Done/Failed badge. Create / switch / rename / delete / search.
export default function SessionSidebar({
  sessions,
  activeId,
  query,
  onQuery,
  onSelect,
  onPrefetch,
  onNew,
  onRename,
  onDelete,
}: {
  sessions: Session[];
  activeId: string;
  query: string;
  onQuery: (q: string) => void;
  onSelect: (s: Session) => void;
  onPrefetch?: (s: Session) => void;
  onNew: () => void;
  onRename: (s: Session) => void;
  onDelete: (s: Session) => void;
}) {
  const shown = query
    ? sessions.filter((s) =>
        s.title.toLowerCase().includes(query.toLowerCase()),
      )
    : sessions;

  return (
    <aside className="chat-sessions">
      <div className="chat-sessions-head">
        <span className="chat-sessions-title">Sessions</span>
        <button className="chat-new-session" onClick={onNew}>
          <Plus size={13} /> New Session
        </button>
      </div>
      <input
        className="chat-session-search"
        placeholder="Search sessions…"
        aria-label="Search sessions"
        value={query}
        onChange={(e) => onQuery(e.target.value)}
      />
      <div className="chat-sessions-list">
        {shown.length === 0 && (
          <div className="chat-empty-sm">No sessions yet — start one.</div>
        )}
        {shown.map((s) => {
          const badge =
            s.status === "done"
              ? "Done"
              : s.status === "failed"
                ? "Failed"
                : "";
          return (
            <div
              key={s.id}
              className={`chat-session ${activeId === s.id ? "on" : ""}`}
              role="button"
              tabIndex={0}
              aria-current={activeId === s.id}
              onClick={() => onSelect(s)}
              onMouseEnter={() => onPrefetch?.(s)}
              onFocus={() => onPrefetch?.(s)}
              onKeyDown={(e) => {
                if (e.key === "Enter" || e.key === " ") {
                  e.preventDefault();
                  onSelect(s);
                }
              }}
            >
              <div className="chat-session-tl">
                <StatusGlyph status={s.status} />
              </div>
              <div className="chat-session-main">
                <div className="chat-session-title">
                  <AgentIcon agent={s.agent} size={13} />
                  <span>{s.title}</span>
                </div>
                <div className="chat-session-meta">
                  {s.source === "history" ? (
                    <span
                      className="chat-hist-tag"
                      title="From local harness history"
                    >
                      history{s.project ? ` · ${s.project}` : ""}
                    </span>
                  ) : s.resumable === false ? (
                    <>{statusLabel(s.status)} · read-only</>
                  ) : (
                    <>
                      {statusLabel(s.status)} · {relTime(s.activity_at || s.updated_at)}
                    </>
                  )}
                </div>
              </div>
              {badge ? (
                <span className={`chat-badge ${s.status}`}>{badge}</span>
              ) : s.status === "active" ? (
                <span className="chat-activity" title="Agent working">
                  <i />
                  <i />
                  <i />
                </span>
              ) : null}
              <div className="chat-session-actions">
                <button
                  aria-label="Rename"
                  title="Rename"
                  onClick={(e) => {
                    e.stopPropagation();
                    onRename(s);
                  }}
                >
                  <Pencil size={12} />
                </button>
                <button
                  aria-label="Delete"
                  title="Delete"
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete(s);
                  }}
                >
                  <XCircle size={13} />
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </aside>
  );
}
