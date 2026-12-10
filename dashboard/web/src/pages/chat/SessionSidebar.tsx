import { useEffect, useRef } from "react";
import { CheckCircle2, XCircle, Plus, Pencil, PanelLeft } from "lucide-react";
import { Session, statusColor, statusLabel, relTime, absTime, shortDate, isoTime } from "./types";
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
  splitPicker = false,
  splitLeftId = "",
  onPickRight,
  onCancelSplitPick,
  collapsed = false,
  onToggleCollapse,
  loading = false,
  loadingMore = false,
  hasMore = false,
  onLoadMore,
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
  splitPicker?: boolean;
  splitLeftId?: string;
  onPickRight?: (s: Session) => void;
  onCancelSplitPick?: () => void;
  /** Phone layout: strip collapsed to its header (conversation takes height). */
  collapsed?: boolean;
  onToggleCollapse?: () => void;
  loading?: boolean;
  loadingMore?: boolean;
  hasMore?: boolean;
  onLoadMore?: () => void;
}) {
  const sentinelRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const loadMoreRef = useRef(onLoadMore);
  useEffect(() => { loadMoreRef.current = onLoadMore; }, [onLoadMore]);
  // Infinite scroll: observer rooted at the LIST scroller (not the viewport:
  // inside clipped ancestors the viewport root can miss the sentinel).
  // Stable callback via ref so identity churn never disconnects it.
  useEffect(() => {
    const el = sentinelRef.current;
    if (!el || !hasMore) return;
    const io = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) loadMoreRef.current?.();
      },
      { root: listRef.current, rootMargin: "320px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [hasMore, collapsed]);
  const shown = query
    ? sessions.filter((s) =>
        s.title.toLowerCase().includes(query.toLowerCase()),
      )
    : sessions;

  return (
    <aside
      className={`chat-sessions ${collapsed ? "collapsed" : ""}`}
      aria-busy={loading || undefined}
    >
      {splitPicker && (
        <div className="chat-split-pick" role="status">
          <span>Choose the right pane</span>
          <button type="button" className="chat-link" onClick={onCancelSplitPick}>
            Cancel
          </button>
        </div>
      )}
      <div className="chat-sessions-head">
        <span className="chat-sessions-title">{splitPicker ? "Open right" : "Sessions"}</span>
        <button
          type="button"
          className="chat-sessions-toggle"
          onClick={onToggleCollapse}
          aria-expanded={!collapsed}
          aria-label={collapsed ? "Show sessions panel" : "Collapse sessions panel"}
          title={collapsed ? "Show sessions panel" : "Collapse sessions panel"}
        >
          <PanelLeft size={16} strokeWidth={1.5} aria-hidden="true" />
        </button>
        <button className="chat-new-session" onClick={onNew}>
          <Plus size={13} strokeWidth={1.5} /> New Session
        </button>
      </div>
      {!collapsed && (
        <>
      <input
        className="chat-session-search"
        placeholder="Search sessions…"
        aria-label="Search sessions"
        value={query}
        onChange={(e) => onQuery(e.target.value)}
      />
      <div className="chat-sessions-list" ref={listRef}>
        {loading && shown.length === 0 && (
          <div aria-label="Loading sessions" role="status">
            {[0, 1, 2].map((i) => (
              <div key={i} className="skeleton" style={{ height: 54, marginBottom: 6 }} />
            ))}
          </div>
        )}
        {!loading && shown.length === 0 && (
          <div className="chat-empty-sm">
            {query
              ? `No sessions match “${query}”.`
              : "No sessions for this agent yet — start one."}
          </div>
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
              onMouseEnter={() => onPrefetch?.(s)}
              onFocusCapture={() => onPrefetch?.(s)}
            >
              <button
                type="button"
                className="chat-session-main"
                aria-current={activeId === s.id ? "true" : undefined}
                aria-label={`${s.title}, ${statusLabel(s.status)}`}
                disabled={splitPicker && s.id === splitLeftId}
                onClick={() => (splitPicker ? onPickRight?.(s) : onSelect(s))}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    if (splitPicker) onPickRight?.(s);
                    else onSelect(s);
                  }
                }}
              >
              <div className="chat-session-tl">
                <StatusGlyph status={s.status} />
              </div>
              <div className="chat-session-body">
                <div className="chat-session-title">
                  <AgentIcon agent={s.agent} size={13} />
                  <span>{s.title}</span>
                </div>
                <div className="chat-session-meta">
                  {(() => {
                    const act = s.activity_at || s.updated_at || s.created_at || 0;
                    const when = act ? (
                      <time dateTime={isoTime(act)} title={absTime(act)}>
                        {relTime(act)} · {shortDate(act)}
                      </time>
                    ) : null;
                    return (
                      <>
                        <span>
                          {statusLabel(s.status)}
                          {s.source === "history" && (
                            <span className="chat-hist-tag" title="From local harness history">
                              {" "}· history{s.project ? ` · ${s.project}` : ""}
                            </span>
                          )}
                          {s.resumable === false && " · read-only"}
                        </span>
                        {when && <span className="chat-session-when"> · {when}</span>}
                      </>
                    );
                  })()}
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
              </button>
              <div className="chat-session-actions">
                <button
                  aria-label={`Rename ${s.title}`}
                  title="Rename"
                  onClick={(e) => {
                    e.stopPropagation();
                    onRename(s);
                  }}
                  onKeyDown={(e) => e.stopPropagation()}
                >
                  <Pencil size={12} aria-hidden="true" strokeWidth={1.5} />
                </button>
                <button
                  aria-label={`Delete ${s.title}`}
                  title="Delete"
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete(s);
                  }}
                  onKeyDown={(e) => e.stopPropagation()}
                >
                  <XCircle size={13} aria-hidden="true" strokeWidth={1.5} />
                </button>
              </div>
            </div>
          );
        })}
        {hasMore && <div ref={sentinelRef} aria-hidden="true" style={{ height: 1 }} />}
        {loadingMore && (
          <div className="chat-sessions-more" role="status" aria-label="Loading older sessions">
            <span className="chat-spin" /> Loading older sessions…
          </div>
        )}
      </div>
        </>
      )}
    </aside>
  );
}
