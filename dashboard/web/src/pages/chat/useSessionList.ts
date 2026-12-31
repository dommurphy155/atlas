// useSessionList — session-list state + loading for the Chat workspace.
//
// Extracted from Chat.tsx (Stage 6.7): the list load/merge/pagination
// logic (with its generation guard against stale-switch races) now
// lives behind one hook; Chat.tsx keeps composition + pane rendering.
//
// Behaviour preserved exactly, including the two merge rules whose
// incident history is recorded inline below:
//  - quiet reloads merge page 1 WITHOUT shrinking loaded rows or
//    resetting the pagination cursor (the old poll replaced 46 loaded
//    rows with page 1 every 10s: "scrolling to load more does nothing");
//  - local "active" status patches from WS frames win over stale rows
//    for sessions busy in a pane, scoped to the current agent only
//    (cross-agent patching leaked the previous agent's sessions).
//
// Lane B (session-switch speed): each agent's loaded list is cached
// in-memory. Switching back paints the cached list in the same frame
// (no skeleton, no waiting on the network) and the fresh first page
// merges in behind it — perceived switch is instant, correctness
// still comes from the fetch. Hover/focus/touch on an agent pill
// prefetches that agent's first page into the cache (intent only:
// past sessions are never bulk-fetched for agents not asked about).
import { useCallback, useRef, useState } from "react";
import { api } from "../../lib/api";
import type { Session } from "./types";

type ListCacheEntry = {
  sessions: Session[];
  hasMore: boolean;
  offset: number;
  at: number;
};

/* Paint-from-cache window: older than this, a switch shows the
   skeleton and replaces wholesale rather than painting a list that
   may have drifted (deletions in other tabs etc.). */
const CACHE_PAINT_MS = 5 * 60_000;
/* Prefetch freshness: pill hover re-warms at most this often. */
const PREFETCH_FRESH_MS = 20_000;

export function useSessionList(displayOf: (agent: string) => string) {
  const [sessions, setSessions] = useState<Session[]>([]);
  // True while an agent switch / first load is in flight: the list shows
  // skeleton rows instead of a misleading "No sessions yet".
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const [sessionsHasMore, setSessionsHasMore] = useState(false);
  const [sessionsLoadingMore, setSessionsLoadingMore] = useState(false);
  // Agent whose list has actually loaded (even if empty): lets the
  // restore logic tell "no sessions" from "not fetched yet".
  const [sessionsLoadedFor, setSessionsLoadedFor] = useState("");
  const sessionsForAgent = useRef("");
  const sessionsLoadGen = useRef(0);
  const sessionsOffset = useRef(0);
  const listCache = useRef(new Map<string, ListCacheEntry>());
  const prefetchInflight = useRef(new Map<string, Promise<void>>());

  const cacheList = useCallback(
    (agent: string, list: Session[], hasMore: boolean, offset: number) => {
      listCache.current.set(agent, {
        sessions: list, hasMore, offset, at: Date.now(),
      });
    },
    [],
  );

  const normalise = useCallback(
    (raw: Session[] | undefined): Session[] =>
      (raw || [])
        .filter(
          (s: Session) =>
            s && typeof s.id === "string" && s.id && typeof s.agent === "string" && s.agent,
        )
        .map((s: Session) => ({ ...s, display: displayOf(s.agent) })),
    [displayOf],
  );

  const loadSessions = useCallback(
    async (agent: string, quiet = false, pageSize = 15) => {
      if (!agent) return;
      const startedAt = Date.now();
      const isSwitch = sessionsForAgent.current !== agent;
      const gen = ++sessionsLoadGen.current;
      // Instant paint: a cached list for this agent renders now, the
      // fetch below merges fresh page 1 in behind it.
      let painted: ListCacheEntry | null = null;
      if (isSwitch && !quiet) {
        const entry = listCache.current.get(agent);
        if (entry && Date.now() - entry.at < CACHE_PAINT_MS) {
          painted = entry;
          setSessions(entry.sessions);
          setSessionsHasMore(entry.hasMore);
          sessionsOffset.current = entry.offset;
          sessionsForAgent.current = agent;
          setSessionsLoadedFor(agent);
          setSessionsLoading(false);
        } else {
          setSessionsLoading(true);
        }
      }
      try {
        const r = await api.chatSessions(agent, pageSize, 0);
        if (sessionsLoadGen.current !== gen) return; // superseded by a newer switch
        const fresh = normalise(r.sessions);
        if (isSwitch && !painted) {
          // Agent switch, nothing cached: replace wholesale with
          // THIS agent's first page.
          setSessionsHasMore(!!r.has_more);
          sessionsOffset.current = fresh.length;
        } else if (painted) {
          setSessionsHasMore(!!r.has_more || painted.hasMore);
          sessionsOffset.current = Math.max(painted.offset, fresh.length);
        }
        // Merge page 1 into the loaded list WITHOUT shrinking it or
        // resetting the pagination cursor (quiet reload + cached
        // paint). For a cached paint, fresh page 1 is authoritative
        // inside its window: cached rows at least as recent as the
        // fresh tail that are no longer returned were deleted or
        // moved, and must not resurrect; older loaded rows (deeper
        // pages) are kept.
        setSessions((prev) => {
          const freshIds = new Set(fresh.map((x) => x.id));
          const freshTail = fresh.length
            ? Math.min(...fresh.map((x) => x.activity_at || x.updated_at || 0))
            : 0;
          const keepMine = isSwitch && !painted
            ? []
            : prev.filter(
                (x) =>
                  x.agent === agent &&
                  (!freshIds.has(x.id) || (x.updated_at || 0) * 1000 > startedAt - 30000) &&
                  !(painted && !freshIds.has(x.id) &&
                    (x.activity_at || x.updated_at || 0) >= freshTail &&
                    fresh.length >= pageSize),
              );
          const byId = new Map(fresh.map((x) => [x.id, x]));
          for (const mine of keepMine) byId.set(mine.id, mine);
          // Local status patches (from WS frames) win over a stale list
          // row for a session currently busy in a pane. Scoped to THIS
          // agent's rows only.
          for (const mine of prev) {
            if (mine.agent !== agent) continue;
            const f = byId.get(mine.id);
            if (f && mine.status === "active" && f.status !== "active")
              byId.set(mine.id, { ...f, status: "active" });
          }
          const merged = Array.from(byId.values())
            .filter((x) => !x.agent || x.agent === agent)
            .sort(
              (a, b) => (b.activity_at || b.updated_at || 0) - (a.activity_at || a.updated_at || 0),
            );
          cacheList(agent, merged,
                    !!r.has_more || (painted?.hasMore ?? false),
                    sessionsOffset.current);
          return merged;
        });
        if (isSwitch) sessionsForAgent.current = agent;
        setSessionsLoadedFor(agent);
      } catch {
        if (!quiet && !painted && sessionsForAgent.current !== agent)
          setSessions([]);
      } finally {
        // Only the LATEST load clears loading.
        if (sessionsLoadGen.current === gen) setSessionsLoading(false);
      }
    },
    [cacheList, normalise],
  );

  // Intent prefetch: warm one agent's first page into the cache so
  // the click paints instantly. Never touches the visible list.
  const prefetchSessions = useCallback(
    (agent: string, pageSize = 15) => {
      if (!agent || sessionsForAgent.current === agent) return;
      const entry = listCache.current.get(agent);
      if (entry && Date.now() - entry.at < PREFETCH_FRESH_MS) return;
      if (prefetchInflight.current.has(agent)) return;
      const job = (async () => {
        try {
          const r = await api.chatSessions(agent, pageSize, 0);
          const fresh = normalise(r.sessions);
          const prev = listCache.current.get(agent);
          // Keep deeper pages already loaded for this agent; fresh
          // page 1 wins inside its window (same rule as paint merge).
          const freshIds = new Set(fresh.map((x) => x.id));
          const deeper = (prev?.sessions || []).filter(
            (x) => x.agent === agent && !freshIds.has(x.id));
          const merged = [...fresh, ...deeper].sort(
            (a, b) => (b.activity_at || b.updated_at || 0) - (a.activity_at || a.updated_at || 0));
          cacheList(agent, merged, !!r.has_more || (prev?.hasMore ?? false),
                    Math.max(prev?.offset || 0, fresh.length));
        } catch {
          /* prefetch is best-effort; the click fetches for real */
        } finally {
          prefetchInflight.current.delete(agent);
        }
      })();
      prefetchInflight.current.set(agent, job);
    },
    [cacheList, normalise],
  );

  // A sessions_changed push names a session that moved/was deleted:
  // drop it from every cached list so a switch paint cannot
  // resurrect it; the fresh fetch re-adds it if it still exists.
  const dropFromCache = useCallback((sid: string) => {
    if (!sid) return;
    for (const [agent, entry] of listCache.current) {
      if (entry.sessions.some((s) => s.id === sid))
        listCache.current.set(agent, {
          ...entry,
          sessions: entry.sessions.filter((s) => s.id !== sid),
        });
    }
  }, []);

  // Infinite scroll: fetch the next batch of older sessions (deduped by id).
  const loadMoreSessions = useCallback(
    async (activeAgent: string, pageSize = 15) => {
      if (!activeAgent || sessionsLoadingMore || !sessionsHasMore) return;
      const gen = sessionsLoadGen.current;
      setSessionsLoadingMore(true);
      try {
        const r = await api.chatSessions(activeAgent, pageSize, sessionsOffset.current);
        if (sessionsLoadGen.current !== gen) return;
        const fresh = normalise(r.sessions);
        sessionsOffset.current += fresh.length;
        setSessionsHasMore(!!r.has_more);
        setSessions((prev) => {
          const byId = new Map(prev.map((x) => [x.id, x]));
          for (const s of fresh)
            if (s.agent === activeAgent && !byId.has(s.id)) byId.set(s.id, s);
          const merged = Array.from(byId.values()).sort(
            (a, b) => (b.activity_at || b.updated_at || 0) - (a.activity_at || a.updated_at || 0),
          );
          cacheList(activeAgent, merged, !!r.has_more, sessionsOffset.current);
          return merged;
        });
      } catch {
        /* keep what we have; sentinel will retry on next scroll */
      } finally {
        setSessionsLoadingMore(false);
      }
    },
    [cacheList, normalise, sessionsHasMore, sessionsLoadingMore],
  );

  return {
    sessions,
    setSessions,
    sessionsLoading,
    sessionsLoadedFor,
    sessionsHasMore,
    sessionsLoadingMore,
    loadSessions,
    loadMoreSessions,
    prefetchSessions,
    dropFromCache,
  };
}
