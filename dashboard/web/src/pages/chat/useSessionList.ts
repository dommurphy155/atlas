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
import { useCallback, useRef, useState } from "react";
import { api } from "../../lib/api";
import type { Session } from "./types";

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

  const loadSessions = useCallback(
    async (agent: string, quiet = false, pageSize = 20) => {
      if (!agent) return;
      const startedAt = Date.now();
      const isSwitch = sessionsForAgent.current !== agent;
      const gen = ++sessionsLoadGen.current;
      if (isSwitch && !quiet) setSessionsLoading(true);
      try {
        const r = await api.chatSessions(agent, pageSize, 0);
        if (sessionsLoadGen.current !== gen) return; // superseded by a newer switch
        const fresh: Session[] = (r.sessions || [])
          .filter(
            (s: Session) =>
              s && typeof s.id === "string" && s.id && typeof s.agent === "string" && s.agent,
          )
          .map((s: Session) => ({
            ...s,
            display: displayOf(s.agent),
          }));
        if (isSwitch) {
          // Agent switch: replace wholesale with THIS agent's first page.
          setSessionsHasMore(!!r.has_more);
          sessionsOffset.current = fresh.length;
        }
        // Quiet reload (same agent): merge page 1 into the loaded list
        // WITHOUT shrinking it or resetting the pagination cursor.
        setSessions((prev) => {
          const freshIds = new Set(fresh.map((x) => x.id));
          const keepMine = isSwitch
            ? []
            : prev.filter(
                (x) =>
                  x.agent === agent &&
                  (!freshIds.has(x.id) ||
                    (x.updated_at || 0) * 1000 > startedAt - 30000),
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
          return Array.from(byId.values())
            .filter((x) => !x.agent || x.agent === agent)
            .sort(
              (a, b) => (b.activity_at || b.updated_at || 0) - (a.activity_at || a.updated_at || 0),
            );
        });
        if (isSwitch) sessionsForAgent.current = agent;
        setSessionsLoadedFor(agent);
      } catch {
        if (!quiet && sessionsForAgent.current !== agent) setSessions([]);
      } finally {
        // Only the LATEST load clears loading.
        if (sessionsLoadGen.current === gen) setSessionsLoading(false);
      }
    },
    [displayOf],
  );

  // Infinite scroll: fetch the next batch of older sessions (deduped by id).
  const loadMoreSessions = useCallback(
    async (activeAgent: string, pageSize = 20) => {
      if (!activeAgent || sessionsLoadingMore || !sessionsHasMore) return;
      const gen = sessionsLoadGen.current;
      setSessionsLoadingMore(true);
      try {
        const r = await api.chatSessions(activeAgent, pageSize, sessionsOffset.current);
        if (sessionsLoadGen.current !== gen) return;
        const fresh: Session[] = (r.sessions || [])
          .filter(
            (s: Session) =>
              s && typeof s.id === "string" && s.id && typeof s.agent === "string" && s.agent,
          )
          .map((s: Session) => ({
            ...s,
            display: displayOf(s.agent),
          }));
        sessionsOffset.current += fresh.length;
        setSessionsHasMore(!!r.has_more);
        setSessions((prev) => {
          const byId = new Map(prev.map((x) => [x.id, x]));
          for (const s of fresh)
            if (s.agent === activeAgent && !byId.has(s.id)) byId.set(s.id, s);
          return Array.from(byId.values()).sort(
            (a, b) => (b.activity_at || b.updated_at || 0) - (a.activity_at || a.updated_at || 0),
          );
        });
      } catch {
        /* keep what we have; sentinel will retry on next scroll */
      } finally {
        setSessionsLoadingMore(false);
      }
    },
    [displayOf, sessionsHasMore, sessionsLoadingMore],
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
  };
}
