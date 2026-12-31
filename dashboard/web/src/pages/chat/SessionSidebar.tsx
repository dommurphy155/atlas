import { Fragment, useEffect, useRef, useState } from "react";
import { rovingIndex } from "../../lib/keyboard";
import { XCircle, Pencil, ChevronDown, ChevronLeft, ChevronRight, KanbanSquare, BrainCircuit, Settings2 } from "lucide-react";
import { Session, statusLabel, relTime, absTime, shortDate, isoTime } from "./types";
import AgentIcon from "./AgentIcon";

/* Recents grouping (chat redesign): Today / Yesterday / Earlier,
   browser-local days, by last activity. */
type RecentGroup = "Today" | "Yesterday" | "Earlier";
function recentGroup(s: Session): RecentGroup {
  const ts = s.activity_at || s.updated_at || s.created_at || 0;
  if (!ts) return "Earlier";
  const d = new Date(ts * 1000);
  const startOf = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const days = Math.round((startOf(new Date()) - startOf(d)) / 86400000);
  return days <= 0 ? "Today" : days === 1 ? "Yesterday" : "Earlier";
}

// Session list — clean recents grouped Today/Yesterday/Earlier
// (collapsible), squashable chats column, New chat on top.
// Create / switch / rename / delete / search.
export default function SessionSidebar({
  sessions,
  activeId,
  query,
  onQuery,
  searchResults = null,
  searching = false,
  onSelect,
  onPrefetch,
  onNew,
  onRename,
  onDelete,
  splitPicker = false,
  openPaneIds = [],
  paneCount = 1,
  onPickRight,
  onCancelSplitPick,
  collapsed = false,
  onToggleCollapse,
  loading = false,
  loadingMore = false,
  hasMore = false,
  onLoadMore,
  onOpenOperator,
}: {
  sessions: Session[];
  activeId: string;
  query: string;
  onQuery: (q: string) => void;
  /** Backend title+content results for the query; null = not searched. */
  searchResults?: Session[] | null;
  searching?: boolean;
  onSelect: (s: Session) => void;
  onPrefetch?: (s: Session) => void;
  onNew: () => void;
  onRename: (s: Session) => void;
  onDelete: (s: Session) => void;
  splitPicker?: boolean;
  /* Sessions already open in a pane: disabled in the picker. */
  openPaneIds?: string[];
  paneCount?: number;
  onPickRight?: (s: Session) => void;
  onCancelSplitPick?: () => void;
  /** Phone layout: strip collapsed to its header (conversation takes height). */
  collapsed?: boolean;
  onToggleCollapse?: () => void;
  loading?: boolean;
  loadingMore?: boolean;
  hasMore?: boolean;
  onLoadMore?: () => void;
  /** Atlas Operator shortcuts (board/memory/settings) under recents. */
  onOpenOperator?: (view: "board" | "memory" | "settings") => void;
}) {
  const [focusId, setFocusId] = useState("");
  /* Collapsed recent groups; undefined = default (Today open, older
     groups closed when Today has chats — prototype behaviour). */
  const [closedGroups, setClosedGroups] = useState<Partial<Record<RecentGroup, boolean>>>({});
  // P0-6: skeletons must say what they are, and a load that drags
  // must say so instead of looking broken forever.
  const [slowLoad, setSlowLoad] = useState(false);
  useEffect(() => {
    if (!loading) { setSlowLoad(false); return; }
    const t = setTimeout(() => setSlowLoad(true), 8000);
    return () => clearTimeout(t);
  }, [loading]);
  const sentinelRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  // Load-more is user-driven: the sentinel only counts once the user
  // has actually scrolled the list (see below).
  const scrolledRef = useRef(false);
  const listAgent = sessions[0]?.agent || "";
  useEffect(() => { scrolledRef.current = false; }, [listAgent]);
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
        if (scrolledRef.current &&
            entries.some((e) => e.isIntersecting))
          loadMoreRef.current?.();
      },
      { root: listRef.current, rootMargin: "160px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, [hasMore, collapsed]);
  // Title matches from the loaded list (covers history rows instantly)
  // merged with backend title+content results (covers owned sessions
  // beyond the loaded page, with snippets). Backend row wins on dupes
  // because it carries the snippet.
  const shown = (() => {
    if (!query.trim()) return sessions;
    const local = sessions.filter((s) =>
      s.title.toLowerCase().includes(query.trim().toLowerCase()),
    );
    if (!searchResults) return local;
    const byId = new Map<string, Session>();
    for (const s of local) byId.set(s.id, s);
    for (const s of searchResults) {
      byId.set(s.id, { ...byId.get(s.id), ...s });
    }
    const localIds = new Set(local.map((s) => s.id));
    return [
      ...searchResults.map((s) => byId.get(s.id)!),
      ...local.filter((s) => !searchResults.some((r) => r.id === s.id) &&
        localIds.has(s.id)),
    ];
  })();

  /* Group open/closed: search results stay a flat list; otherwise
     Today starts open and older groups start closed (prototype),
     unless there is nothing today or the active chat lives there —
     the open conversation must never hide inside a closed group. */
  const isSearching = !!query.trim();
  const hasToday = shown.some((s) => recentGroup(s) === "Today");
  const activeGroup = shown.find((s) => s.id === activeId)
    ? recentGroup(shown.find((s) => s.id === activeId)!)
    : null;
  const groupClosed = (g: RecentGroup) =>
    !isSearching && g !== activeGroup &&
    (closedGroups[g] ?? (g !== "Today" && hasToday));
  const visible = shown.filter((s) => !groupClosed(recentGroup(s)));

  /* Roving tabindex: the whole list is ONE Tab stop (was 3 per session —
     156 Tabs to the composer). Arrows move, Right reaches rename/delete,
     Left returns. */
  const rovingId =
    visible.some((x) => x.id === focusId) ? focusId
    : visible.some((x) => x.id === activeId) ? activeId
    : visible[0]?.id || "";
  const onListKey = (e: React.KeyboardEvent) => {
    const list = listRef.current;
    if (!list) return;
    const target = e.target as HTMLElement;
    const row = target.closest(".chat-session");
    // Actions are horizontal (rename, delete): Right walks
    // session -> rename -> delete, Left walks back. The buttons
    // must NOT stopPropagation on keydown or this handler never
    // fires and Delete is keyboard-unreachable (swarm3 regression).
    if (target.closest(".chat-session-actions") &&
        (e.key === "ArrowRight" || e.key === "ArrowLeft" ||
         e.key === "ArrowDown" || e.key === "ArrowUp")) {
      const btns = Array.from(row?.querySelectorAll<HTMLElement>(
        ".chat-session-actions button") || []);
      const idx = btns.indexOf(target);
      if (e.key === "ArrowLeft" && idx === 0) {
        e.preventDefault();
        row?.querySelector<HTMLElement>(".chat-session-main")?.focus();
        return;
      }
      const horiz = e.key === "ArrowRight" ? "ArrowDown"
        : e.key === "ArrowLeft" ? "ArrowUp" : e.key;
      const next = rovingIndex(horiz, idx, btns.length);
      if (next >= 0) { e.preventDefault(); btns[next]?.focus(); }
      return;
    }
    if (e.key === "ArrowRight" && target.classList.contains("chat-session-main")) {
      e.preventDefault();
      row?.querySelector<HTMLElement>(".chat-session-actions button")?.focus();
      return;
    }
    const mains = Array.from(list.querySelectorAll<HTMLElement>(".chat-session-main:not(:disabled)"));
    const idx = mains.indexOf(target.closest(".chat-session-main") as HTMLElement);
    const next = rovingIndex(e.key, idx, mains.length, "vertical");
    if (next >= 0) {
      e.preventDefault();
      mains[next]?.focus();
      mains[next]?.scrollIntoView({ block: "nearest" });
    }
  };

  return (
    <aside
      className={`chat-sessions ${collapsed ? "collapsed" : ""}`}
      aria-busy={loading || undefined}
    >
      {splitPicker && (
        <div className="chat-split-pick" role="status">
          <span>
            Add pane {paneCount + 1} — pick any chat, switch agent above
            for another agent's chats
          </span>
          <button type="button" className="chat-link" onClick={onCancelSplitPick}>
            Cancel
          </button>
        </div>
      )}
      <div className="chat-sessions-head">
        <span className="chat-sessions-title">{splitPicker ? "Add pane" : "Chats"}</span>
        <button
          type="button"
          className="chat-sessions-toggle chat-squash"
          onClick={onToggleCollapse}
          aria-expanded={!collapsed}
          aria-label={collapsed ? "Expand chats" : "Collapse chats"}
          title={collapsed ? "Expand chats" : "Collapse chats"}
        >
          {collapsed
            ? <ChevronRight size={16} strokeWidth={1.75} aria-hidden="true" />
            : <ChevronLeft size={16} strokeWidth={1.75} aria-hidden="true" />}
        </button>
      </div>
      {!collapsed && (
        <>
      <button type="button" className="chat-new-session chat-new-chat" onClick={onNew}>
        <Pencil size={14} strokeWidth={1.75} aria-hidden="true" />
        <span>New chat</span>
      </button>
      <div className="chat-session-searchwrap">
        <input
          id="chat-session-search"
          className="chat-session-search"
          placeholder="Search chats"
          aria-label="Search chats by title and content"
          type="search"
          value={query}
          onChange={(e) => onQuery(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              e.preventDefault();
              onQuery("");
            } else if (e.key === "Enter" && shown.length) {
              e.preventDefault();
              if (splitPicker) onPickRight?.(shown[0]);
              else onSelect(shown[0]);
            } else if (e.key === "ArrowDown") {
              e.preventDefault();
              listRef.current
                ?.querySelector<HTMLElement>(".chat-session-main")
                ?.focus();
            }
          }}
        />
        {query && (
          <button
            type="button"
            className="chat-session-search-clear"
            aria-label="Clear search"
            title="Clear search (Esc)"
            onClick={() => onQuery("")}
          >
            <XCircle size={13} strokeWidth={1.75} aria-hidden="true" />
          </button>
        )}
      </div>
      {query.trim() && (
        <div className="chat-search-status" role="status" aria-live="polite">
          {searching
            ? "Searching content…"
            : `${shown.length} result${shown.length === 1 ? "" : "s"} for “${query.trim()}”`}
        </div>
      )}
      <div className="chat-sessions-list" ref={listRef} role="group" aria-label="Chats. Arrow keys move, right arrow for rename and delete." onKeyDown={onListKey}
        onScroll={(e) => {
          if (e.currentTarget.scrollTop > 40) scrolledRef.current = true;
        }}>
        {loading && shown.length === 0 && (
          <div aria-label="Loading chats" role="status">
            <div className="chat-empty-sm" style={{ paddingBottom: 6 }}>
              {slowLoad
                ? "Still loading chats — this is taking a while. The agent may be starting, or the connection dropped; chats will appear here when it answers."
                : "Loading chats…"}
            </div>
            {[0, 1, 2].map((i) => (
              <div key={i} className="skeleton" style={{ height: 54, marginBottom: 6 }} aria-hidden="true" />
            ))}
          </div>
        )}
        {!loading && !searching && shown.length === 0 && (
          <div className="chat-empty-sm">
            {query.trim() ? (
              <>
                No chats match “{query.trim()}” in title or content.{" "}
                <button type="button" className="chat-link" onClick={() => onQuery("")}>
                  Clear search
                </button>
              </>
            ) : (
              <>
                No chats for this agent yet.{" "}
                <button type="button" className="chat-link" onClick={onNew}>
                  Start a new chat
                </button>
              </>
            )}
          </div>
        )}
        {(() => {
          let lastGroup = "";
          return shown.map((s) => {
          const g = recentGroup(s);
          const showHeader = !isSearching && g !== lastGroup;
          lastGroup = g;
          const isClosed = groupClosed(g);
          if (isClosed && !showHeader) return null;
          const badge =
            s.status === "done"
              ? "Done"
              : s.status === "failed"
                ? "Failed"
                : "";
          return (
            <Fragment key={s.id}>
            {showHeader && (
              <button
                type="button"
                className={`chat-recent-group ${isClosed ? "closed" : ""}`}
                aria-expanded={!isClosed}
                onClick={() =>
                  setClosedGroups((prev) => ({ ...prev, [g]: !isClosed }))}
              >
                <span>{g}</span>
                <ChevronDown
                  size={13}
                  strokeWidth={1.75}
                  aria-hidden="true"
                  className={`chat-recent-chev ${isClosed ? "" : "open"}`}
                />
              </button>
            )}
            {!isClosed && (
            <div
              className={`chat-session ${activeId === s.id ? "on" : ""}`}
              onMouseEnter={() => onPrefetch?.(s)}
              onFocusCapture={() => onPrefetch?.(s)}
            >
              <button
                type="button"
                className="chat-session-main"
                tabIndex={s.id === rovingId ? 0 : -1}
                onFocus={() => setFocusId(s.id)}
                aria-current={activeId === s.id ? "true" : undefined}
                                disabled={splitPicker && openPaneIds.includes(s.id)}
                onClick={() => (splitPicker ? onPickRight?.(s) : onSelect(s))}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    if (splitPicker) onPickRight?.(s);
                    else onSelect(s);
                  }
                }}
              >
              <div className="chat-session-body">
                <div className="chat-session-title">
                  <AgentIcon agent={s.agent} size={13} />
                  <span>{s.title}</span><span className="sr-only">, {statusLabel(s.status)}</span>
                </div>
                <div className="chat-session-meta">
                  {(() => {
                    const act = s.activity_at || s.updated_at || s.created_at || 0;
                    const when = act ? (
                      <time dateTime={isoTime(act)} title={`${absTime(act)} · ${shortDate(act)}`}>
                        {relTime(act)}
                      </time>
                    ) : null;
                    return (
                      <>
                        <span>{s.display || s.agent}</span>
                        {when && <span className="chat-session-when"> · {when}</span>}
                        {s.status === "active" && <span> · working</span>}
                        {s.source === "history" && (
                          <span className="chat-hist-tag" title="From local harness history">
                            {" "}· history{s.project ? ` · ${s.project}` : ""}
                          </span>
                        )}
                        {s.resumable === false && " · read-only"}
                      </>
                    );
                  })()}
                </div>
                {s.snippet && (
                  <div className="chat-session-snippet" title={s.snippet}>
                    {s.snippet}
                  </div>
                )}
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
                  tabIndex={-1}
                  aria-label={`Rename ${s.title} (right arrow from the session)`}
                  title="Rename"
                  onClick={(e) => {
                    e.stopPropagation();
                    onRename(s);
                  }}
                >
                  <Pencil size={12} aria-hidden="true" strokeWidth={1.75} />
                </button>
                <button
                  tabIndex={-1}
                  aria-label={`Delete ${s.title} (right arrow from the session)`}
                  title="Delete"
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete(s);
                  }}
                >
                  <XCircle size={13} aria-hidden="true" strokeWidth={1.75} />
                </button>
              </div>
            </div>
            )}
            </Fragment>
          );
          });
        })()}
        {hasMore && <div ref={sentinelRef} aria-hidden="true" style={{ height: 1 }} />}
        {hasMore && !loadingMore && onLoadMore && (
          <button type="button" className="chat-sessions-loadmore"
            onClick={() => onLoadMore()}>
            Load older sessions
          </button>
        )}
        {loadingMore && (
          <div className="chat-sessions-more" role="status" aria-label="Loading older sessions">
            <span className="chat-spin" /> Loading older sessions…
          </div>
        )}
      </div>
      {onOpenOperator && (
        <div className="atlas-sidebar-operator">
          <h4>Operator</h4>
          <button type="button" onClick={() => onOpenOperator("board")}>
            <KanbanSquare size={14} strokeWidth={1.75} aria-hidden="true" />
            Delegation board
          </button>
          <button type="button" onClick={() => onOpenOperator("memory")}>
            <BrainCircuit size={14} strokeWidth={1.75} aria-hidden="true" />
            Memory
          </button>
          <button type="button" onClick={() => onOpenOperator("settings")}>
            <Settings2 size={14} strokeWidth={1.75} aria-hidden="true" />
            Brain &amp; caps
          </button>
        </div>
      )}
        </>
      )}
    </aside>
  );
}
