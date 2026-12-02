import { useCallback, useEffect, useState } from "react";
import { NAV } from "../components/Sidebar";

/* Tabs and split panes.
   A tab is a page plus the state it built up. Tabs stay mounted while hidden so
   a filter, a scroll position or a half-typed form is still there when you come
   back to it — but a hidden tab is handed active=false and stops polling.
   Everything is kept in localStorage, so a reload puts the workspace back. */

export type Tab = { id: string; page: string };
export type Split = { on: boolean; second: string; ratio: number };

type Saved = { tabs: Tab[]; active: string; split: Split };

const KEY = "atlas.workspace.v1";
const DEFAULT: Saved = {
  tabs: [{ id: "t1", page: "overview" }],
  active: "t1",
  split: { on: false, second: "", ratio: 0.5 },
};

let seq = 100;
const nextId = () => `t${++seq}`;

export const titleOf = (page: string) =>
  NAV.find((n) => n.id === page)?.label || page;

function read(): Saved {
  try {
    const raw = localStorage.getItem(KEY);
    if (!raw) return DEFAULT;
    const s = JSON.parse(raw) as Saved;
    if (!Array.isArray(s.tabs) || !s.tabs.length) return DEFAULT;
    const pages = new Set(NAV.map((n) => n.id));
    const tabs = s.tabs.filter((t) => t && pages.has(t.page));
    if (!tabs.length) return DEFAULT;
    const active = tabs.some((t) => t.id === s.active) ? s.active : tabs[0].id;
    const split = s.split && pages.has(s.split.second)
      ? { ...s.split, on: !!s.split.on && s.split.second !== active }
      : DEFAULT.split;
    return { tabs, active, split };
  } catch {
    return DEFAULT;
  }
}

export function useWorkspace() {
  const [state, setState] = useState<Saved>(read);

  useEffect(() => {
    try {
      localStorage.setItem(KEY, JSON.stringify(state));
    } catch {
      /* a full or blocked store costs persistence, not the session */
    }
  }, [state]);

  /* Open a page: focus its tab if one exists, otherwise add one. */
  const open = useCallback((page: string) => {
    setState((s) => {
      const found = s.tabs.find((t) => t.page === page);
      if (found)
        return { ...s, active: found.id, split: { ...s.split, on: s.split.on && s.split.second !== found.id } };
      const tab = { id: nextId(), page };
      return { ...s, tabs: [...s.tabs, tab], active: tab.id };
    });
  }, []);

  const focus = useCallback((id: string) => {
    setState((s) =>
      s.active === id
        ? s
        : { ...s, active: id, split: { ...s.split, on: s.split.on && s.split.second !== id } },
    );
  }, []);

  const close = useCallback((id: string) => {
    setState((s) => {
      const i = s.tabs.findIndex((t) => t.id === id);
      if (i < 0) return s;
      const tabs = s.tabs.filter((t) => t.id !== id);
      if (!tabs.length) {
        const fresh = { id: nextId(), page: "overview" };
        return { tabs: [fresh], active: fresh.id, split: { on: false, second: "", ratio: s.split.ratio } };
      }
      const active = s.active === id ? tabs[Math.min(i, tabs.length - 1)].id : s.active;
      const second = s.split.second === id ? "" : s.split.second;
      return { tabs, active, split: { ...s.split, second, on: s.split.on && !!second && second !== active } };
    });
  }, []);

  /* Split: show a second tab beside this one. It must be a different tab. */
  const setSplit = useCallback((on: boolean) => {
    setState((s) => {
      if (!on) return { ...s, split: { ...s.split, on: false } };
      const other = s.tabs.find((t) => t.id !== s.active);
      if (!other) return s;
      return { ...s, split: { ...s.split, on: true, second: other.id } };
    });
  }, []);

  const setSecond = useCallback((id: string) => {
    setState((s) =>
      id === s.active
        ? s
        : { ...s, split: { ...s.split, second: id, on: id ? true : s.split.on } },
    );
  }, []);

  const setRatio = useCallback((ratio: number) => {
    setState((s) => ({ ...s, split: { ...s.split, ratio: Math.min(0.85, Math.max(0.15, ratio)) } }));
  }, []);

  const cycle = useCallback((dir: number) => {
    setState((s) => {
      const i = s.tabs.findIndex((t) => t.id === s.active);
      const n = (i + dir + s.tabs.length) % s.tabs.length;
      const active = s.tabs[n].id;
      return { ...s, active, split: { ...s.split, on: s.split.on && s.split.second !== active } };
    });
  }, []);

  return { ...state, open, focus, close, setSplit, setSecond, setRatio, cycle };
}

/* Which tab is in which pane. The second pane never repeats the first. */
export function panesOf(s: Saved): [Tab | undefined, Tab | undefined] {
  const a = s.tabs.find((t) => t.id === s.active);
  const b = s.split.on ? s.tabs.find((t) => t.id === s.split.second && t.id !== s.active) : undefined;
  return [a, b];
}
