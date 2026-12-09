import { useCallback, useEffect, useRef, useState } from "react";
import { NAV } from "../components/Sidebar";

/* Page navigation — ONE model (post-audit consolidation).
   The sidebar (and the Ctrl+K palette) switch pages; pages you have visited
   stay MOUNTED while hidden so a filter, scroll position or half-typed form
   survives, and a hidden page gets ActiveCtx=false (polling stops). There
   are deliberately NO workspace tabs and NO global page-split anymore: the
   audit found five overlapping nav layers for 11 pages, and the one real
   split job (comparing two chat sessions) lives inside Chat. */

export type Tab = { id: string; page: string };

const KEY = "atlas.workspace.v1";
/* Legacy shape (tabs/split) is still read for migration: its active page
   becomes the starting page; everything else is discarded. */
type Legacy = { tabs?: Tab[]; active?: string; page?: string; visited?: string[] };

const PAGE_IDS = new Set(NAV.map((n) => n.id));

function read(): { page: string; visited: string[] } {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return { page: "overview", visited: ["overview"] };
    const s = JSON.parse(raw) as Legacy;
    // New shape: { page, visited }
    if (typeof s.page === "string" && PAGE_IDS.has(s.page)) {
      const visited = (s.visited || []).filter((p) => PAGE_IDS.has(p));
      if (!visited.includes(s.page)) visited.push(s.page);
      return { page: s.page, visited: visited.length ? visited : [s.page] };
    }
    // Legacy shape: { tabs, active } - migrate the active page.
    const activeTab = (s.tabs || []).find((t) => t.id === s.active);
    const page =
      activeTab && PAGE_IDS.has(activeTab.page) ? activeTab.page : "overview";
    return { page, visited: [page] };
  } catch {
    return { page: "overview", visited: ["overview"] };
  }
}

function pageFromHash(): string | null {
  const h = window.location.hash.replace(/^#\/?/, "");
  return PAGE_IDS.has(h) ? h : null;
}

export function useWorkspace() {
  const [state, setState] = useState(() => {
    const base = read();
    const fromHash = pageFromHash();
    if (fromHash && fromHash !== base.page) {
      return {
        page: fromHash,
        visited: base.visited.includes(fromHash)
          ? base.visited
          : [...base.visited, fromHash],
      };
    }
    return base;
  });

  // Keep the URL hash in sync. User navigation (open) PUSHES a history
  // entry so Back returns to the previous page; state-driven syncs
  // (initial load, hashchange adoption) REPLACE. Previously every sync
  // used replaceState, so Back always left the app (the comment claimed
  // otherwise — doc drift fixed with the behaviour).
  const pushNext = useRef(false);
  useEffect(() => {
    const want = `#${state.page}`;
    if (window.location.hash !== want) {
      if (pushNext.current) {
        pushNext.current = false;
        history.pushState(null, "", want);
      } else {
        history.replaceState(null, "", want);
      }
    }
  }, [state.page]);

  useEffect(() => {
    const onHash = () => {
      const h = pageFromHash();
      if (h && h !== state.page) {
        setState((s) => ({
          page: h,
          visited: s.visited.includes(h) ? s.visited : [...s.visited, h],
        }));
      }
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.page]);

  useEffect(() => {
    try {
      localStorage.setItem(KEY, JSON.stringify(state));
    } catch {
      /* a full or blocked store costs persistence, not the session */
    }
  }, [state]);

  const open = useCallback((page: string) => {
    if (!PAGE_IDS.has(page)) return;
    pushNext.current = true;
    setState((s) =>
      s.page === page && s.visited.includes(page)
        ? s
        : {
            page,
            visited: s.visited.includes(page) ? s.visited : [...s.visited, page],
          },
    );
  }, []);

  return { page: state.page, visited: state.visited, open };
}

