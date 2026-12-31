import { Fragment, Suspense, useEffect, useRef, useState, useCallback } from "react";
import { Bell, ChevronLeft, ChevronRight, PanelLeft, X } from "lucide-react";
import { api, errorMessage } from "../../lib/api";
import { safeLazy } from "../../lib/chunkReload";
import { usePolling } from "../../lib/usePolling";
import { useToast } from "../../components/Toast";
import ProxyAction from "../../components/ProxyAction";
import AgentIcon from "./AgentIcon";
import { rovingIndex } from "../../lib/keyboard";
import TabBar from "./TabBar";
import SessionSidebar from "./SessionSidebar";
import NotificationCentre from "./NotificationCentre";
import { collapseNotifications } from "../../lib/humanise";
import PromptModal from "./PromptModal";
import { useChatSocket } from "./useChatSocket";
import { useSessionList } from "./useSessionList";
import { useSlotOps } from "./useSlotOps";
import { useTabs } from "./useTabs";
import { useSend } from "./useSend";
import { useSessionOps } from "./useSessionOps";
import { useFrameApply } from "./useFrameApply";
import { useChatActions } from "./useChatActions";
import PaneView from "./PaneView";
import { parseChatState, isRestorableId, type ChatState } from "./chatState";
/* Multi-Chat room loads on first switch to it. */
const RoomWorkspace = safeLazy(() => import("./room/RoomWorkspace"));
import Shortcuts from "./Shortcuts";
import { notifyEnabled, setNotifyEnabled } from "./notify";
import { Agent, Session, Notification, Tab, PermissionMode, AGENT_ORDER } from "./types";
import BrainPill from "./atlas/BrainPill";
import {
  PaneKey,
  PANE_KEYS,
  Slot,
  emptySlot,
  nextTabSeq,
  createDraft,
  getDraft,
  clearDraft,
  isDraftId,
  setDraftMode,
  setDraftModel,
  setDraftCwd,
} from "./slotState";

/* The workspace is the tabs, the open session and the split. A reload keeps
   them: a refresh lands you back on the same conversation in the same pane,
   not on an empty page that reads as "it forgot where I was". Transcripts are
   re-fetched from the DB on mount, so only ids are kept — never message
   bodies, which would go stale the moment the agent answers.
   Persisted state is untrusted (older builds, malformed tabs): chatState
   normalises it so a poisoned entry can never crash Chat on refresh. */
const CHAT_KEY = "atlas.chat.v1";

function readChatState(): ChatState {
  try {
    // localStorage (not sessionStorage): layout survives browser restarts,
    // matching the app-level workspace persistence.
    return parseChatState(
      localStorage.getItem(CHAT_KEY) ?? sessionStorage.getItem(CHAT_KEY),
    );
  } catch {
    return parseChatState(null);
  }
}

/* Folder/path compressed for the meta line: ~/atlas, not
   /home/good-box/atlas eating the row. Full path stays in title. */
function shortPath(cwd: string): string {
  const home = cwd.replace(/^\/(?:home|Users)\/[^/]+(?=\/|$)/, "~");
  const parts = home.split("/").filter(Boolean);
  if (home.length <= 26 || parts.length <= 2) return home;
  return `…/${parts.slice(-2).join("/")}`;
}

/* Agent pills at the top of chat: Atlas Operator first, then Claude
   Code / Codex / Hermes / OpenCode / Pi (AGENT_ORDER in types), then
   any other installed harness, then Multi-Chat. Real logos, never
   recoloured by theme (.agent-logo guard in chat.css). */
function AgentPills({
  agents, active, onSelect, onPrefetchAgent, multiActive, onMulti, proxyDown, loading, error, onRetry,
}: {
  agents: Agent[];
  active: string;
  onSelect: (name: string) => void;
  onPrefetchAgent?: (name: string) => void;
  multiActive: boolean;
  onMulti: () => void;
  proxyDown: boolean;
  loading: boolean;
  error: string;
  onRetry: () => void;
}) {
  const ordered = [...agents].sort((a, b) => {
    const ia = AGENT_ORDER.indexOf(a.name as typeof AGENT_ORDER[number]);
    const ib = AGENT_ORDER.indexOf(b.name as typeof AGENT_ORDER[number]);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
  });
  const rowRef = useRef<HTMLDivElement>(null);
  // The active pill must never sit clipped off-screen.
  useEffect(() => {
    rowRef.current
      ?.querySelector<HTMLElement>(".chat-agent-pill.on")
      ?.scrollIntoView({ block: "nearest", inline: "nearest" });
  }, [active, multiActive, agents.length]);
  return (
    <div
      className="chat-agents chat-agent-pills"
      ref={rowRef}
      role="group"
      aria-label="Agent"
      onKeyDown={(e) => {
        const pills = Array.from(
          e.currentTarget.querySelectorAll<HTMLElement>(".chat-agent-pill"),
        );
        const idx = pills.indexOf(document.activeElement as HTMLElement);
        const next = rovingIndex(e.key, idx, pills.length, "horizontal");
        if (next >= 0) { e.preventDefault(); pills[next]?.focus(); }
      }}
    >
      {loading && agents.length === 0 && [0, 1, 2, 3].map((i) => (
        <span key={i} className="chat-agent-pill skeleton-chip" aria-hidden="true">
          <span className="skeleton" style={{ width: 86, height: 16 }} />
        </span>
      ))}
      {error && agents.length === 0 && !loading && (
        <span className="chat-agent-pill" role="alert" title={error}>
          <span className="chat-agent-name">Couldn’t load agents</span>
          <button type="button" className="chat-link" onClick={onRetry}>Retry</button>
        </span>
      )}
      {ordered.map((a) => {
        const state = a.name === "atlas"
          ? a.configured
            ? "Atlas Operator — voice-first, can delegate to every agent"
            : "Atlas Operator — no brain available yet (add a key, keyless lane or local model)"
          : a.configured
            ? proxyDown
              ? "Routed to Atlas, but the proxy is stopped — replies will fail until it is started"
              : "Routed to Atlas"
            : a.installed
              ? "Installed — not yet configured for Atlas"
              : "Not installed";
        const dot = proxyDown && a.configured
          ? "var(--text-3)"
          : a.configured
            ? "var(--ok)"
            : a.installed
              ? "var(--warn)"
              : "var(--bad)";
        const on = !multiActive && active === a.name;
        return (
          <button
            key={a.name}
            type="button"
            className={`chat-agent-pill ${a.name === "atlas" ? "chat-agent-pill-operator" : ""} ${on ? "on" : ""}`}
            onClick={() => onSelect(a.name)}
            onMouseEnter={() => onPrefetchAgent?.(a.name)}
            onFocus={() => onPrefetchAgent?.(a.name)}
            onTouchStart={() => onPrefetchAgent?.(a.name)}
            aria-pressed={on}
            tabIndex={on ? 0 : -1}
            aria-label={`${a.display} — ${state}`}
            title={state}
          >
            <AgentIcon agent={a.name} size={16} />
            <span className="chat-agent-name">{a.display}</span>
            <span className="chat-dot" style={{ background: dot }} aria-hidden="true" />
          </button>
        );
      })}
      <button
        type="button"
        className={`chat-agent-pill chat-agent-pill-multi ${multiActive ? "on" : ""}`}
        onClick={onMulti}
        aria-pressed={multiActive}
        tabIndex={multiActive || !active ? 0 : -1}
        aria-label="Multi-Chat — Hermes, Claude and Codex in one room"
        title="Multi-Chat: Hermes leads, Claude writes, Codex reviews"
      >
        <AgentIcon agent="multi" size={16} />
        <span className="chat-agent-name">Multi-Chat</span>
      </button>
    </div>
  );
}

export default function Chat({ go, user }: { go: (p: string) => void; user?: string }) {
  const toast = useToast();
  const boot = useRef(readChatState()).current;
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agentsLoaded, setAgentsLoaded] = useState(false);
  const [agentsError, setAgentsError] = useState("");
  // null = not checked yet (no banner flash); false = proxy stopped.
  const [proxy, setProxy] = useState<{ reachable: boolean; running?: boolean } | null>(null);
  const proxyDown = proxy !== null && !proxy.reachable;
  // Start on the restored tab's agent (or the last-used agent) so
  // the session list fetch runs in PARALLEL with /chat/agents
  // instead of waiting for it to pick an agent first (lane B
  // waterfall). loadAgents corrects this if it is not a real agent.
  const [activeAgent, setActiveAgent] = useState(() => {
    const bootTab = boot.tabs.find((t) => t.id === boot.activeTab);
    if (bootTab?.agent) return bootTab.agent;
    try {
      return localStorage.getItem("atlas.chat.agent") || "";
    } catch {
      return "";
    }
  });
  const [tabs, setTabs] = useState<Tab[]>(boot.tabs);
  const [activeTab, setActiveTab] = useState(boot.activeTab);
  const [extraPanes, setExtraPanes] = useState<string[]>(boot.panes);
  const split = extraPanes.length > 0;
  const paneCount = 1 + extraPanes.length;
  const [splitRatio, setSplitRatio] = useState(boot.ratio);
  const [focusedPane, setFocusedPane] = useState<PaneKey>(boot.focused);
  const [paneErrors, setPaneErrors] = useState<Partial<Record<PaneKey, string>>>({});
  const [splitPicker, setSplitPicker] = useState(false);
  // Phones: sessions strip collapses after selecting so the conversation
  // gets the height (user-confirmed crushed reading window).
  // Default collapsed on phone widths so the sessions rail never crushes
  // the conversation/greeting; the toggle still expands it on demand.
  const [sessionsCollapsed, setSessionsCollapsed] = useState(
    () => typeof window !== "undefined" && window.innerWidth <= 700,
  );
  // Multi-Chat room (spec §2.11): first tab beside individual harness
  // chats. Persisted so a reload lands back in the room.
  const [multiActive, setMultiActive] = useState(
    () => { try { return localStorage.getItem("atlas.chat.multi") === "1"; }
            catch { return false; } },
  );
  useEffect(() => {
    try { localStorage.setItem("atlas.chat.multi", multiActive ? "1" : "0"); }
    catch { /* persistence is best-effort */ }
    window.dispatchEvent(
      new window.CustomEvent<boolean>("atlas:multi-changed", { detail: multiActive }),
    );
  }, [multiActive]);
  /* Phone bottom nav (Chat / Multi) switches the room from outside. */
  useEffect(() => {
    const onSet = (e: Event) =>
      setMultiActive(!!(e as Event & { detail?: boolean }).detail);
    window.addEventListener("atlas:set-multi", onSet);
    return () => window.removeEventListener("atlas:set-multi", onSet);
  }, []);
  const [slots, setSlots] = useState<Record<PaneKey, Slot>>({
    a: emptySlot(), b: emptySlot(), c: emptySlot(), d: emptySlot(),
  });
  const slotA = slots.a;
  /* Stable per-key setter factory: hooks take setSlot(key) and never
     need to know how many panes exist. */
  const setSlot = useCallback(
    (key: PaneKey) =>
      (next: Slot | ((prev: Slot) => Slot)) =>
        setSlots((prev) => ({
          ...prev,
          [key]: typeof next === "function"
            ? (next as (p: Slot) => Slot)(prev[key])
            : next,
        })),
    [],
  );
  const setSlotA = setSlot("a");
  // Restored terminal tab: focus it (was BODY — first Tab landed
  // mid-chrome, skip link unreachable). Ctrl+] still escapes.
  useEffect(() => {
    const t = boot.tabs.find((x) => x.id === boot.activeTab);
    if (t?.kind === "terminal") {
      try { sessionStorage.setItem("atlas.term-autofocus", t.id); } catch { /* ignore */ }
      const id = setTimeout(() =>
        window.dispatchEvent(new window.CustomEvent("atlas:focus-terminal", { detail: t.id })), 350);
      return () => clearTimeout(id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [unread, setUnread] = useState(0);
  const [notifLoaded, setNotifLoaded] = useState(false);
  // Badge counts distinct ATTENTION events: 47 copies of one
  // proxy-down error (across 47 sessions) is 1, and "Session
  // completed" rows never badge at all — 53 unread completions made
  // the badge permanent noise nobody trusts (swarm3). They still
  // list in the panel. No badge until the list loads either: the
  // raw unread fallback flashed the ungrouped number.
  void unread;
  const displayUnread = notifLoaded
    ? collapseNotifications(
        notifications.filter((n) => !n.read && n.kind !== "done")).length
    : 0;
  const [notifOpen, setNotifOpen] = useState(() => {
    try {
      const open = sessionStorage.getItem("atlas.open-notifications") === "1";
      if (open) sessionStorage.removeItem("atlas.open-notifications");
      return open;
    } catch { return false; }
  });
  const [query, setQuery] = useState("");
  const [searchResults, setSearchResults] = useState<Session[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [notifyOn, setNotifyOn] = useState(() => notifyEnabled());
  /* Atlas Operator chrome (floating logo, wake, panel) is mounted
     dashboard-wide in App; ask/talk/select arrive as events below. */
  const lastAgentTab = useRef("");
  // Drafts live in a module registry, not React state: bump to repaint
  // the pane after a draft's permission mode changes.
  const [, setDraftTick] = useState(0);
  const [prompt, setPrompt] = useState<{
    title: string;
    label?: string;
    placeholder?: string;
    secret?: boolean;
    confirmOnly?: boolean;
    confirm?: string;
    resolve: (v: string) => void;
  } | null>(null);
  const promptQueue = useRef<
    Array<Omit<NonNullable<typeof prompt>, "resolve"> & { resolve: (v: string) => void }>
  >([]);
  const settlePrompt = useCallback((value: string) => {
    setPrompt((cur) => {
      if (cur) cur.resolve(value);
      const next = promptQueue.current.shift() ?? null;
      return next;
    });
  }, []);

  const sessionsRef = useRef<Session[]>([]);
  const activeAgentRef = useRef("");
  const tabsRef = useRef<Tab[]>([]);
  // Latest-value refs refreshed in an EFFECT, never during render:
  // render must stay side-effect-free (StrictMode double-renders made
  // render-time writes observable mid-frame — the class of bug behind
  // the clobbered pong wrapper in useChatSocket). Effects run after
  // commit, so any event handler reading these sees committed values.
  useEffect(() => { activeAgentRef.current = activeAgent; }, [activeAgent]);
  useEffect(() => { tabsRef.current = tabs; }, [tabs]);
  const lastMutationAt = useRef(0);
  /* Conversation identity survives session-id swaps. A draft has no
     backend row until first send; materialising it swaps draft id ->
     real id in place. Keying Conversation by session id remounted it
     at exactly that moment, resetting callOpen and ejecting Dominic
     from a live Atlas call to chat after saying "hello"
     (2026-12-31). The lineage id stays the draft/history id, so the
     same Conversation (call, voice state, composer) keeps running;
     intentional session switches still get their own identity. */
  const conversationIdentity = useRef(new Map<string, string>());
  const identityFor = (id: string) =>
    conversationIdentity.current.get(id) || id;
  const termSinks = useRef<Map<string, (d: string) => void>>(new Map());
  const subscribeRef = useRef<(sid: string, after: number) => void>(() => {});
  const reloadRef = useRef<(sid: string, key: PaneKey, atSeqOrAgent?: number | string, maybeAgent?: string, replace?: boolean) => Promise<void>>(async () => {});
  const terminalInFlight = useRef(false);
  const seenNotifications = useRef<Set<string>>(new Set());
  const slotRef = useRef<Record<PaneKey, Slot>>({
    a: emptySlot(), b: emptySlot(), c: emptySlot(), d: emptySlot(),
  });
  useEffect(() => { slotRef.current = slots; }, [slots]);

  const ask = useCallback(
    (opts: Omit<NonNullable<typeof prompt>, "resolve">) =>
      new Promise<string>((resolve) => {
        // Queue concurrent asks instead of overwriting the single prompt
        // slot (which orphaned the first promise forever).
        setPrompt((cur) => {
          if (cur) {
            promptQueue.current.push({ ...opts, resolve });
            return cur;
          }
          return { ...opts, resolve };
        });
      }),
    [],
  );

  // All frames for a stream are applied to whichever slot owns it. Nothing is
  // dropped because a session is not one of the two visible panes: the event
  // is folded into that slot's state so switching tabs shows the whole turn.
  const loadAgents = useCallback(async () => {
    try {
      const a = await api.chatAgents();
      const rawList: Agent[] = a.agents || [];
      // Atlas Operator is always the first pill, even before the
      // backend lane registers it: synthesise an unconfigured entry
      // so the UI (brain pill, voice, board) degrades honestly
      // instead of the operator simply not existing.
      const list: Agent[] = rawList.some((x) => x.name === "atlas")
        ? rawList.map((x) =>
            x.name === "atlas" ? { ...x, display: "Atlas", installed: true } : x)
        : [
            { name: "atlas", display: "Atlas", installed: true, configured: false },
            ...rawList,
          ];
      setAgents(list);
      if (a.proxy) setProxy(a.proxy);
      // Land on an agent that will actually work: routed first, then
      // installed, then whatever exists. Otherwise the first chip is often
      // a red dot with no explanation. Only the first load chooses;
      // the 15s poll refreshes dots/proxy truth without stealing
      // the user's agent switch.
      // A restored tab names its agent: land on THAT agent, or the
      // session list filters to a different harness and the restored
      // chat resolves to nothing ("That chat could not be opened"
      // dead end on first click into Chat — swarm4).
      const bootTab = boot.tabs.find((t) => t.id === boot.activeTab);
      const preferred =
        list.find((x) => x.name === bootTab?.agent && x.installed) ||
        list.find((x) => x.configured) ||
        list.find((x) => x.installed) ||
        list[0];
      if (preferred)
        setActiveAgent((prev) =>
          prev && list.some((x) => x.name === prev) ? prev : preferred.name);
      setAgentsError("");
    } catch (e) {
      // API failure is NOT "no agents installed" (swarm4): keep any
      // last-known agents, surface the error with a retry.
      setAgentsError(errorMessage(e));
    } finally {
      setAgentsLoaded(true);
    }
  }, [boot]);
  usePolling(loadAgents, 15000);
  useEffect(() => {
    (async () => {
      // Owned terminals survive page reloads server-side: re-list them so
      // invisible PTYs never silently consume the owner's cap again.
      try {
        const t = await api.chatTerminals();
        const mine = (t.terminals || []) as Array<{ id: string; shell?: string; cwd?: string; alive?: boolean }>;
        if (mine.length) {
          setTabs((prev) => {
            const have = new Set(prev.map((x) => x.id));
            const restored = mine
              .filter((x) => x.alive !== false && isRestorableId(x.id))
              .filter((x) => !have.has(x.id))
              .map((x) => ({
                kind: "terminal" as const,
                id: x.id,
                agent: "" as const,
                label: `Terminal-${nextTabSeq()}`,
                status: "active",
                cwd: x.cwd || "",
              }));
            return restored.length ? [...prev, ...restored] : prev;
          });
        }
      } catch {
        /* terminal restore is best-effort */
      }
    })();
    (async () => {
      try {
        const n = await api.chatNotifications();
        (n.notifications || []).forEach((x: Notification) =>
          seenNotifications.current.add(x.id),
        );
        setNotifications((n.notifications || []).slice(0, 200));
        setUnread(n.unread || 0);
      } catch {
        /* ignore */
      } finally {
        setNotifLoaded(true);
      }
    })();
  }, []);

  // Stable identity: useSessionList's loaders depend on it; an unstable
  // displayOf changed loadSessions every render, refiring the load
  // effect and superseding in-flight load-more fetches (gen guard).
  const agentsRef = useRef<Agent[]>([]);
  useEffect(() => { agentsRef.current = agents; }, [agents]);
  const displayOf = useCallback(
    (agent: string) =>
      agentsRef.current.find((a) => a.name === agent)?.display || agent,
    [],
  );
  const {
    sessions, setSessions, sessionsLoading, sessionsLoadedFor, sessionsHasMore,
    sessionsLoadingMore, loadSessions, loadMoreSessions,
    prefetchSessions, dropFromCache,
  } = useSessionList(displayOf);
  const apply = useFrameApply({
    termSinks, seenNotifications, setNotifications, setUnread, sessionsRef,
    slotRef, setSlot, setSessions, setTabs, loadSessions,
    onSessionsChanged: dropFromCache,
    activeAgentRef, reload: (sid: string, key: PaneKey, a?: number | string, ag?: string, rep?: boolean) => reloadRef.current(sid, key, a, ag, rep), streamBufHasContent, subscribe: (sid, after) => subscribeRef.current(sid, after),
  });

  const { send, subscribe, unsubscribe } = useChatSocket(apply);
  useEffect(() => { subscribeRef.current = subscribe; }, [subscribe]);
  const { prefetch, loadIntoGuarded, loadInto, reload } = useSlotOps({
    sessionsRef, setSlot, setPaneErrors, slotRef, subscribe, unsubscribe, setFocusedPane,
  });
  useEffect(() => { reloadRef.current = reload; }, [reload]);
  const { newSession, withReauth } = useChatActions({
    activeAgent, displayOf, setTabs, setActiveTab, setSlotA,
  });


  const { selectSession, closeTab, addPane, closePane, movePane, toggleSplit } = useTabs({
    tabs, setTabs, activeTab, setActiveTab, extraPanes, setExtraPanes,
    focusedPane, setFocusedPane, setSplitPicker,
    slotRef, setSlot, unsubscribe, loadInto, loadIntoGuarded,
    toast, withReauth, termSinks,
  });
  const { sendInto } = useSend({
    slotRef, setSlot, sessions, setSessions, setTabs,
    setActiveTab,
    onIdSwap: (oldId, newId) => {
      conversationIdentity.current.set(
        newId, conversationIdentity.current.get(oldId) || oldId);
      setExtraPanes((prev) => prev.map((id) => (id === oldId ? newId : id)));
    },
    displayOf, subscribe, unsubscribe, loadInto, loadSessions,
    activeAgent, lastMutationAt, toast,
  });

  const { newTerminalTab, renameSession, deleteSession, openFromNotification } = useSessionOps({
    tabsRef, setTabs, setActiveTab, setSessions, sessions, setActiveAgent,
    displayOf, selectSession, ask, withReauth, unsubscribe, slotRef,
    setSlot,
    onSessionDeleted: (id) => {
      const idx = [activeTab, ...extraPanes].indexOf(id);
      if (idx >= 0 && extraPanes.length) closePane(PANE_KEYS[idx]);
    },
    activeTab,
    lastMutationAt, terminalInFlight, toast,
  });
  const loadIntoRef = useRef(loadInto);
  useEffect(() => { loadIntoRef.current = loadInto; }, [loadInto]);


  useEffect(() => { sessionsRef.current = sessions; }, [sessions]);
  // Last-known session rows by id: switching the agent filter must not
  // blank an open conversation from another harness into the
  // "could not be opened" placeholder (swarm4 dead end). The list is
  // per-agent; the open pane is not.
  const sessionCache = useRef(new Map<string, Session>());
  useEffect(() => {
    for (const s of sessions) {
      sessionCache.current.delete(s.id);
      sessionCache.current.set(s.id, s);
    }
    // Bounded (lane I): this grew by every session ever listed in a
    // long-lived PWA. 200 rows is far past any pane/tab working set;
    // an evicted row simply refetches on open.
    while (sessionCache.current.size > 200) {
      const oldest = sessionCache.current.keys().next().value as string;
      sessionCache.current.delete(oldest);
    }
  }, [sessions]);

  // Small first page: recent sessions only. Older past sessions
  // load on scroll / "Load older sessions", never in bulk.
  const PAGE_SIZE = 15;

  useEffect(() => {
    if (activeAgent) {
      try { localStorage.setItem("atlas.chat.agent", activeAgent); }
      catch { /* persistence is best-effort */ }
    }
    loadSessions(activeAgent, false, PAGE_SIZE);
  }, [activeAgent, loadSessions]);

  /* Keep the workspace across a reload. Ids only — the transcript itself is
     re-fetched, so a stale body can never be shown as if it were current. */
  useEffect(() => {
    try {
      // Unsent drafts are not persisted: they are not real chats yet,
      // and a restored draft id would resolve to nothing. If the draft
      // was the active tab, persist the first real tab (or none, which
      // auto-opens a fresh draft on reload).
      const realTabs = tabs.filter((t) => isRestorableId(t.id));
      const realActive = isDraftId(activeTab)
        ? realTabs[0]?.id || ""
        : activeTab;
      localStorage.setItem(
        CHAT_KEY,
        JSON.stringify({
          tabs: realTabs,
          activeTab: realActive,
          panes: extraPanes.filter((id) => isRestorableId(id)),
          ratio: splitRatio,
          focused: focusedPane,
        } satisfies ChatState),
      );
    } catch {
      /* a blocked store costs persistence, not the session */
    }
  }, [tabs, activeTab, extraPanes, splitRatio, focusedPane]);

  /* Restore every pane immediately from the persisted tabs, in
     PARALLEL with the session-list fetch. This used to wait for the
     list, serialising list -> transcript over the tunnel on first
     Chat open. The persisted tab carries id+agent+label, enough to
     load the transcript; the list merges in behind it. A restored
     tab deleted elsewhere surfaces as a pane error and the
     list-loaded fallback below drops it for the most recent real
     session, as before. */
  const restored = useRef(false);
  useEffect(() => {
    if (restored.current || !activeAgent) return;
    restored.current = true;
    const open = async (id: string, slot: PaneKey) => {
      // Unsent drafts have no backend row: never refetch them as
      // sessions (auto-open may create one before restore runs).
      if (!id || isDraftId(id)) return true;
      let row = sessions.find((x) => x.id === id) || sessionCache.current.get(id);
      if (!row) {
        const tab = tabsRef.current.find((t) => t.id === id);
        if (tab?.kind !== "agent") return false;
        // Synthetic row from the persisted tab: loadInto fetches the
        // transcript by id+agent (history rows need the agent), so
        // no extra detail round trip before the transcript itself.
        row = {
          id, agent: tab.agent, title: tab.label || tab.agent,
          model: "", cwd: "", status: tab.status || "idle",
          agent_ref: "", created_at: 0, updated_at: 0,
          display: displayOf(tab.agent),
        };
        sessionCache.current.set(id, row);
      }
      if (row) void loadIntoRef.current(row, slot);
      return !!row;
    };
    extraPanes.forEach((id, i) => { void open(id, PANE_KEYS[i + 1]); });
    if (activeTab) {
      void open(activeTab, "a").then((ok) => {
        if (ok) return;
        // Restored tab is gone (deleted / another agent's, list now
        // loaded): never land on the no-composer dead end. Drop the
        // dead tab and open the most recent real session, or a fresh
        // draft when there are none.
        const dead = tabsRef.current.find((t) => t.id === activeTab);
        if (dead?.kind === "agent" && !extraPanes.length) {
          setTabs((prev) => prev.filter((t) => t.id !== activeTab));
          const recent = sessions[0];
          if (recent) {
            setTabs((prev) =>
              prev.some((t) => t.id === recent.id)
                ? prev
                : [...prev, {
                    kind: "agent" as const, id: recent.id,
                    agent: recent.agent, label: recent.title,
                    status: recent.status,
                  }]);
            setActiveTab(recent.id);
            void loadIntoRef.current(recent, "a");
          } else {
            void newSession();
          }
        }
      });
    }
    // Restore-once: keyed on list shape, loadInto via ref.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessions.length, sessionsLoadedFor, activeAgent, newSession]);

  /* Dead restored tab fallback: restore now runs before the list
     lands, so the drop-and-open-recent recovery happens here once
     the list is known and the pane reported a load error for a tab
     the list does not contain. */
  const deadTabHandled = useRef(false);
  useEffect(() => {
    if (deadTabHandled.current || !paneErrors.a) return;
    if (!activeAgent || sessionsLoadedFor !== activeAgent) return;
    const dead = tabsRef.current.find((t) => t.id === activeTab);
    if (!dead || dead.kind !== "agent" || extraPanes.length) return;
    if (sessions.some((x) => x.id === activeTab)) return;
    deadTabHandled.current = true;
    setTabs((prev) => prev.filter((t) => t.id !== activeTab));
    const recent = sessions[0];
    if (recent) {
      setTabs((prev) =>
        prev.some((t) => t.id === recent.id)
          ? prev
          : [...prev, {
              kind: "agent" as const, id: recent.id,
              agent: recent.agent, label: recent.title,
              status: recent.status,
            }]);
      setActiveTab(recent.id);
      void loadIntoRef.current(recent, "a");
    } else {
      void newSession();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [paneErrors.a, sessionsLoadedFor, activeAgent, sessions, activeTab]);

  // Safety net only (Stage 4.4): sessions_changed push is primary. A
  // session used purely from the CLI has no WS presence, so a slow poll
  // still rescans for those; 60s bounds the staleness without hammering
  // discovery every 10s.
  usePolling(() => loadSessions(activeAgent, true, PAGE_SIZE), 60000);

  // No bulk transcript prefetch (lane B): warming the top-5
  // transcripts after every list load pulled up to megabytes of
  // tool-event payloads nobody asked for and competed with the
  // switch itself. A single transcript warms on hover/focus intent
  // over its row (SessionSidebar onPrefetch) instead.

  function streamBufHasContent(key: PaneKey) {
    const cur = slotRef.current[key];
    return !!(cur.streaming || cur.events.length);
  }

  const registerOutput = useCallback((tid: string, fn: (d: string) => void) => {
    termSinks.current.set(tid, fn);
    return () => {
      termSinks.current.delete(tid);
    };
  }, []);

  // A draft tab resolves through the draft registry, never the session
  // list: drafts must not appear in Sessions, but their pane still
  // renders the greeting + composer.
  const sessionFor = (id: string) =>
    sessions.find((s) => s.id === id) ||
    sessionCache.current.get(id) ||
    getDraft(id) ||
    null;
  const activeSession = sessionFor(activeTab);
  const paneIds = [activeTab, ...extraPanes];

  // Terminal tied to the chat: a new terminal opens in the folder of
  // the chat it was launched from (pane session, else active session).
  const openTerminalFor = useCallback(
    (s?: Session | null) => {
      const target = s || activeSession;
      return newTerminalTab(target?.cwd || "", target?.id || "");
    },
    // activeSession/newTerminalTab are recreated per render; the
    // callback is only invoked from event handlers with fresh values
    // via openTerminalRef below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [activeSession?.id, activeSession?.cwd],
  );
  const openTerminalRef = useRef(openTerminalFor);
  useEffect(() => { openTerminalRef.current = openTerminalFor; }, [openTerminalFor]);

  // Ctrl/Cmd+` : terminal -> back to last chat; chat -> existing
  // terminal tab if one is open, else a new one in the chat folder.
  const toggleTerminal = useCallback(() => {
    const cur = tabs.find((t) => t.id === activeTab);
    if (cur?.kind === "terminal") {
      const back =
        tabs.find((t) => t.id === lastAgentTab.current && t.kind === "agent") ||
        tabs.find((t) => t.kind === "agent");
      if (back) {
        setActiveTab(back.id);
        requestAnimationFrame(() =>
          document.querySelector<HTMLElement>(".chat-input")?.focus());
      }
      return;
    }
    if (cur?.kind === "agent") lastAgentTab.current = cur.id;
    const term = tabs.find((t) => t.kind === "terminal");
    if (term) {
      try { sessionStorage.setItem("atlas.term-autofocus", term.id); } catch { /* ignore */ }
      setActiveTab(term.id);
      // Already-mounted pane (split) won't remount: ask it directly.
      requestAnimationFrame(() =>
        window.dispatchEvent(new window.CustomEvent("atlas:focus-terminal", { detail: term.id })));
    }
    else void openTerminalRef.current();
  }, [tabs, activeTab]);
  const toggleTerminalRef = useRef(toggleTerminal);
  useEffect(() => { toggleTerminalRef.current = toggleTerminal; }, [toggleTerminal]);
  // Terminal Ctrl+` arrives as an event (xterm eats the raw chord).
  useEffect(() => {
    const on = () => toggleTerminalRef.current();
    window.addEventListener("atlas:toggle-terminal", on);
    return () => window.removeEventListener("atlas:toggle-terminal", on);
  }, []);

  /* Harness switch: the session list re-filters to the new agent. If the
     open pane is an unsent draft, it simply becomes a draft for the new
     harness (same tab position, fresh greeting) — switching back and
     forth never creates sessions or list entries. A real conversation
     is left untouched. */
  const switchAgent = (name: string) => {
    if (!name) return;
    setMultiActive(false);
    setActiveAgent(name);
    const cur = getDraft(activeTab);
    if (cur && cur.agent !== name && slotA.sid === cur.id && slotA.messages.length === 0) {
      clearDraft(cur.id);
      const draft = createDraft(name, displayOf(name), cur.cwd || "");
      if (cur.permission_mode) draft.permission_mode = cur.permission_mode;
      setTabs((prev) =>
        prev.map((t) =>
          t.id === cur.id
            ? { kind: "agent", id: draft.id, agent: name, label: draft.title, status: "idle" }
            : t,
        ),
      );
      setActiveTab(draft.id);
      setSlotA({ ...emptySlot(), sid: draft.id });
    }
  };

  /* Edit-and-resend / retry: paint the truncated transcript at once
     (the backend truncates for real and the truncated/status frames
     then reload the authoritative copy), queue the resend, and roll
     back to the server transcript if the request fails. */
  const rewindMessage = async (
    slot: PaneKey, mid: string, text: string | null,
  ) => {
    const cur = slotRef.current[slot];
    const sid = cur.sid;
    if (!sid) return;
    const idx = cur.messages.findIndex((m) => m.id === mid);
    if (idx < 0) return;
    let targetIdx = idx;
    if (text === null && cur.messages[idx].role !== "user") {
      targetIdx = cur.messages
        .slice(0, idx).map((m) => m.role).lastIndexOf("user");
      if (targetIdx < 0) return;
    }
    const target = cur.messages[targetIdx];
    const set = setSlot(slot);
    set((prev) =>
      prev.sid === sid
        ? {
            ...prev,
            messages: prev.messages.slice(0, targetIdx + 1).map((m) => {
              if (text === null || m.id !== target.id) return m;
              const markers = m.content.match(
                /\[\[attachment:[^\]]+\]\]/g) || [];
              return {
                ...m,
                content: markers.length
                  ? `${text}\n\n${markers.join("\n")}` : text,
              };
            }),
            events: prev.events.filter(
              (e) => (typeof e.ts === "number" ? e.ts : 0) <
                (typeof target.ts === "number" ? target.ts : 0)),
            streaming: "",
            activity: "Thinking…",
            busy: true,
          }
        : prev,
    );
    try {
      const r = text !== null
        ? await api.chatEditMessage(sid, mid, text)
        : await api.chatRetryMessage(sid, mid);
      if (r.removed_messages > 0 || r.mechanism !== "fresh")
        toast(r.detail);
      void reload(sid, slot, undefined, undefined, true);
    } catch (e) {
      toast(`Could not resend: ${errorMessage(e)}`, "bad");
      set((prev) =>
        prev.sid === sid ? { ...prev, busy: false, activity: "" } : prev);
      void reload(sid, slot, undefined, undefined, true);
      throw e;
    }
  };

  /* Floating-overlay ask: send straight into an open Atlas pane;
     otherwise switch to Atlas and prefill its composer (never a
     silent send into a session the user hasn't seen). */
  const askAtlas = (text: string) => {
    const cur = sessionFor(activeTab);
    if (!multiActive && cur?.agent === "atlas") {
      void sendInto(text, "a", []);
      return;
    }
    switchAgent("atlas");
    window.setTimeout(() => {
      window.dispatchEvent(
        new window.CustomEvent<string>("atlas:fill-composer", { detail: text }));
      document.querySelector<HTMLElement>(".chat-input")?.focus();
    }, 120);
  };

  /* Wake-word command ("Atlas, …"): talk in place — no menu, no
     page change. Ensure an Atlas conversation is mounted (open
     pane, else most recent Atlas session, else a fresh draft),
     then hand the words to that Conversation's voice-turn path so
     the reply is spoken like a call reply. */
  const voiceCommand = async (text: string) => {
    if (!text.trim()) return;
    /* A wake transcript must never navigate/select away while a
       call is open: route it into the call's own session and let
       the reply land in the call. */
    try {
      const callSid = sessionStorage.getItem("atlas.operator.callOpenSid");
      if (callSid) {
        window.dispatchEvent(
          new window.CustomEvent<{ text: string; sid: string }>(
            "atlas:operator-voice-send", { detail: { text, sid: callSid } }));
        return;
      }
    } catch { /* fall through to normal routing */ }
    const send = (sid = "") => window.dispatchEvent(
      new window.CustomEvent<{ text: string; sid: string }>(
        "atlas:operator-voice-send", { detail: { text, sid } }));
    const openAtlas = paneIds
      .map((id) => sessionFor(id))
      .find((s) => s?.agent === "atlas");
    if (openAtlas && !multiActive) {
      send(openAtlas.id);
      return;
    }
    setMultiActive(false);
    setActiveAgent("atlas");
    let sid = "";
    try {
      const list = await api.chatSessions("atlas", 1, 0);
      const latest = (list.sessions || [])[0];
      if (latest) {
        sid = latest.id;
        await selectSession(latest);
      } else switchAgent("atlas");
    } catch {
      switchAgent("atlas");
    }
    window.setTimeout(() => send(sid), 350);
  };

  /* Dashboard-wide operator routing (App owns the floating logo):
     consume pending ask/talk/select on mount and on live events. */
  const operatorRef = useRef({ askAtlas, switchAgent, selectSession, voiceCommand });
  operatorRef.current = { askAtlas, switchAgent, selectSession, voiceCommand };
  useEffect(() => {
    const take = (key: string): string | null => {
      try {
        const v = sessionStorage.getItem(key);
        if (v !== null) sessionStorage.removeItem(key);
        return v;
      } catch { return null; }
    };
    const doAsk = (text: string) => { if (text) operatorRef.current.askAtlas(text); };
    const doTalk = () => {
      operatorRef.current.switchAgent("atlas");
      window.setTimeout(
        () => window.dispatchEvent(new Event("atlas:operator-open-call")), 180);
    };
    const doSelect = (sess: Session) => {
      setMultiActive(false);
      setActiveAgent(sess.agent);
      void operatorRef.current.selectSession(sess);
    };
    const pendingAsk = take("atlas.operator.pendingAsk");
    if (pendingAsk) doAsk(pendingAsk);
    const pendingVoice = take("atlas.operator.pendingVoiceCommand");
    if (pendingVoice) void operatorRef.current.voiceCommand(pendingVoice);
    const pendingSelect = take("atlas.operator.pendingSelect");
    if (pendingSelect) {
      try { doSelect(JSON.parse(pendingSelect) as Session); }
      catch { /* stale pending copy */ }
    }
    const onAsk = (e: Event) => {
      take("atlas.operator.pendingAsk");
      doAsk((e as Event & { detail?: string }).detail || "");
    };
    const onTalk = () => doTalk();
    const onSelect = (e: Event) => {
      take("atlas.operator.pendingSelect");
      const sess = (e as Event & { detail?: Session }).detail;
      if (sess) doSelect(sess);
    };
    const onVoiceCommand = (e: Event) => {
      take("atlas.operator.pendingVoiceCommand");
      void operatorRef.current.voiceCommand(
        (e as Event & { detail?: string }).detail || "");
    };
    window.addEventListener("atlas:operator-ask", onAsk);
    window.addEventListener("atlas:operator-talk", onTalk);
    window.addEventListener("atlas:operator-select", onSelect);
    window.addEventListener("atlas:operator-voice-command", onVoiceCommand);
    return () => {
      window.removeEventListener("atlas:operator-ask", onAsk);
      window.removeEventListener("atlas:operator-talk", onTalk);
      window.removeEventListener("atlas:operator-select", onSelect);
      window.removeEventListener("atlas:operator-voice-command", onVoiceCommand);
    };
  }, []);

  const renderPane = (slot: PaneKey) => {
    const paneId = paneIds[PANE_KEYS.indexOf(slot)] || "";
    const t = tabs.find((x) => x.id === paneId);
    // Render from state, not slotRef: the ref is refreshed in an effect
    // AFTER commit, so reading it here painted every pane one update
    // behind. The ref remains for event handlers only.
    const data = slots[slot];
    const s = sessionFor(paneId);
    return (
      <PaneView
        conversationKey={identityFor(paneId)}
        slot={slot}
        session={s ?? null}
        tab={t ?? undefined}
        data={data}
        paneError={paneErrors[slot]}
        agents={agents}
        activeAgent={activeAgent}
        send={send}
        subscribe={subscribe}
        unsubscribe={unsubscribe}
        registerOutput={registerOutput}
        onRetry={() => {
          const target = sessions.find((x) => x.id === slotRef.current[slot].sid);
          if (target) void loadInto(target, slot);
        }}
        onShowMore={() => {
          setSlot(slot)((prev) => ({ ...prev, shown: prev.shown + 40 }));
        }}
        onSend={(txt, atts, lane) => sendInto(txt, slot, atts, lane)}
        onCancel={() => { if (s && !s.draft) api.chatCancel(s.id).catch(() => {}); }}
        onRename={() => { if (s && !s.draft) void renameSession(s); }}
        onDelete={() => { if (s && !s.draft) void deleteSession(s); }}
        onSwitchAgent={(name) => {
          if (!name || !s || name === s.agent) return;
          // From an unsent draft, switching harness just retargets the
          // draft; from a real conversation it opens a fresh draft for
          // the new harness (still no session until first send).
          if (s.draft) switchAgent(name);
          else {
            setActiveAgent(name);
            void newSession(name);
          }
        }}
        onQuickTerminal={() => void openTerminalFor(s)}
        onEditMessage={(mid, text) => rewindMessage(slot, mid, text)}
        onRetryMessage={(mid) => rewindMessage(slot, mid, null)}
        chatCwd={
          // Only a terminal linked to a chat can be "behind" its folder;
          // a server-restored terminal has no link and must not claim
          // the folder moved just because another chat is active.
          t?.kind === "terminal" && t.forSession
            ? (sessions.find((x) => x.id === t.forSession) ||
                getDraft(t.forSession))?.cwd || ""
            : ""
        }
        onPermissionChange={(mode: PermissionMode) => {
          if (!s) return;
          if (s.draft) {
            // Unsent draft: mode rides the draft and materialises
            // with the session on first send.
            setDraftMode(s.id, mode);
            setDraftTick((n) => n + 1);
            return;
          }
          // Owned or history row: update locally at once (history
          // rows have no backend row yet — the mode rides the next
          // send and lands on the adopted row), PATCH owned rows.
          setSessions((prev) =>
            prev.map((x) =>
              x.id === s.id ? { ...x, permission_mode: mode } : x,
            ),
          );
          if (s.source !== "history") {
            api.chatSetPermissionMode(s.id, mode).catch((e) => {
              toast(`Permission change failed: ${String(e)}`, "bad");
              void loadSessions(activeAgent, true);
            });
          }
        }}
        onModelChange={(model: string) => {
          if (!s) return;
          if (s.draft) {
            setDraftModel(s.id, model);
            setDraftTick((n) => n + 1);
            return;
          }
          setSessions((prev) =>
            prev.map((x) => (x.id === s.id ? { ...x, model } : x)),
          );
          if (s.source !== "history") {
            api.chatSetModel(s.id, model).catch((e) => {
              toast(`Model change failed: ${String(e)}`, "bad");
              void loadSessions(activeAgent, true);
            });
          }
        }}
        onFolderChange={(path: string) => {
          if (!s) return;
          if (s.draft) {
            // Unsent draft: folder rides the draft, materialises as
            // the session cwd on first send (recent already recorded
            // by the picker).
            setDraftCwd(s.id, path);
            setDraftTick((n) => n + 1);
            return;
          }
          setSessions((prev) =>
            prev.map((x) =>
              x.id === s.id ? { ...x, cwd: path, cwd_picked: true } : x,
            ),
          );
          if (s.source !== "history") {
            api.chatSetCwd(s.id, path).catch((e) => {
              toast(`Folder change failed: ${String(e)}`, "bad");
              void loadSessions(activeAgent, true);
            });
          }
        }}
        onNewSession={() => newSession()}
        onGoHarnesses={() => go("harnesses")}
        user={user}
        loading={!agentsLoaded || sessionsLoading}
        agentsError={agentsError}
        onRetryAgents={() => void loadAgents()}
        proxyDown={proxyDown}
        onShortcuts={() => setShortcutsOpen(true)}
        onSelectSession={(s) => { setActiveAgent(s.agent); void selectSession(s); }}
      />
    );
  };

  // Palette actions ("Chat - new session/terminal") land here via sessionStorage.
  useEffect(() => {
    try {
      const act = sessionStorage.getItem("atlas.palette-action");
      if (!act) return;
      sessionStorage.removeItem("atlas.palette-action");
      if (act === "new-session") void newSession();
      else if (act === "new-terminal") void openTerminalRef.current();
    } catch {
      /* best-effort */
    }
    // Runs when the agent changes (palette actions target the then-
    // current agent); newTerminalTab is reached via its effect-committed
    // ref (it is not memoised), newSession is a stable useCallback.
  }, [activeAgent, newSession]);

  // Opening Chat with nothing open starts a fresh chat for the current
  // harness automatically — no dead "New session" placeholder pane.
  // Once per mount, and only when there are genuinely no tabs (a restored
  // workspace or an intentionally open terminal is left alone).
  const autoOpened = useRef(false);
  useEffect(() => {
    if (autoOpened.current || sessionsLoading) return;
    if (!activeAgent || tabs.length > 0) return;
    const agent = agents.find((x) => x.name === activeAgent);
    if (!agent?.installed) return;
    autoOpened.current = true;
    void newSession();
  }, [activeAgent, agents, tabs.length, sessionsLoading, newSession]);

  useEffect(() => {
    if (!splitPicker) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setSplitPicker(false);
        document.querySelector<HTMLElement>(".chat-ctl")?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [splitPicker]);

  // Session search: title matches are instant/local; content search is
  // debounced against the backend (owned sessions' stored messages).
  useEffect(() => {
    const q = query.trim();
    if (q.length < 2) {
      setSearchResults(null);
      setSearching(false);
      return;
    }
    setSearching(true);
    let live = true;
    const t = setTimeout(() => {
      api.chatSearch(q, activeAgent)
        .then((r) => {
          if (!live) return;
          setSearchResults(
            (r.results || [])
              .filter((s) => s && typeof s.id === "string" && s.id && typeof s.agent === "string" && s.agent)
              .map((s) => ({ ...s, display: displayOf(s.agent) })),
          );
        })
        .catch(() => { if (live) setSearchResults([]); })
        .finally(() => { if (live) setSearching(false); });
    }, 250);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [query, activeAgent, displayOf]);

  // Keyboard shortcuts. Plain keys never fire while typing in the
  // composer, search box, terminal or any form field; modifier combos
  // (not typing) still work, and Escape always closes the overlay.
  useEffect(() => {
    const inField = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (!el) return false;
      const tag = el.tagName;
      return (
        tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" ||
        el.isContentEditable || !!el.closest(".xterm")
      );
    };
    const onKey = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (e.key === "Escape" && shortcutsOpen) {
        e.preventDefault();
        setShortcutsOpen(false);
        return;
      }
      if (mod && (e.key === "/" || e.key === "?")) {
        e.preventDefault();
        setShortcutsOpen((v) => !v);
        return;
      }
      if (mod && e.shiftKey && (e.key === "O" || e.key === "o")) {
        e.preventDefault();
        void newSession();
        return;
      }
      // Ctrl/Cmd+K is the app command palette; session search gets
      // Ctrl/Cmd+Shift+F and plain "/" (outside fields).
      if ((mod && e.shiftKey && (e.key === "F" || e.key === "f")) ||
          (!mod && !e.altKey && e.key === "/" && !inField(e))) {
        e.preventDefault();
        setSessionsCollapsed(false);
        requestAnimationFrame(() => {
          const el = document.getElementById("chat-session-search") as
            HTMLInputElement | null;
          el?.focus();
          el?.select();
        });
        return;
      }
      if (mod && e.shiftKey && (e.key === "A" || e.key === "a")) {
        const card = document.querySelector<HTMLElement>('[data-approval-pending="true"]');
        if (card) { e.preventDefault(); card.focus(); card.scrollIntoView({ block: "nearest" }); }
        return;
      }
      if (mod && e.key === "`") {
        e.preventDefault();
        toggleTerminalRef.current();
        return;
      }
      if (!mod && !e.altKey && e.key === "?" && !inField(e)) {
        e.preventDefault();
        setShortcutsOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [shortcutsOpen, newSession]);

  return (
    <div className={`chat-page ${multiActive ? "chat-page-multi" : ""}`}>
      {/* One chrome row (swarm3): title + agent chips + bell
          share a line on desktop instead of stacking three bands
          before any content. Phone keeps the stacked layout. */}
      <div className="chat-chrome-row">
      <div className="chat-pagehead">
        {!multiActive && (
          <button className="chat-bell chat-sessions-fab" onClick={() => setSessionsCollapsed((v) => !v)}
            aria-expanded={!sessionsCollapsed} aria-label={sessionsCollapsed ? "Show chats" : "Hide chats"} title="Chats">
            <PanelLeft size={18} strokeWidth={1.75} />
          </button>
        )}
        <h1 className="chat-h1 sr-only">{multiActive ? "Multi-Chat" : "Chat"}</h1>
        <div className="chat-pagehead-right">
          <button
            className="chat-bell"
            onClick={() => setNotifOpen((v) => !v)}
            aria-label={displayUnread > 0 ? `Notifications, ${displayUnread} unread` : "Notifications"}
            aria-expanded={notifOpen}
          >
            <Bell size={18} strokeWidth={1.75} />
            {displayUnread > 0 && (
              <span className="chat-bell-badge" title={`${displayUnread} unread`}>
                {displayUnread > 99 ? "99+" : displayUnread}
              </span>
            )}
          </button>
          <NotificationCentre
            open={notifOpen}
            notifications={notifications}
            onClose={() => setNotifOpen(false)}
            onRead={async (ids) => {
              await api.chatReadNotifications(ids).catch(() => {});
              if (ids) setUnread((n) => Math.max(0, n - ids.length));
              const n = await api.chatNotifications().catch(() => null);
              if (n) setNotifications((n.notifications || []).slice(0, 200));
            }}
            onReadAll={async () => {
              await api.chatReadNotifications(null).catch(() => {});
              setUnread(0);
              setNotifications((prev) => prev.map((x) => ({ ...x, read: 1 })));
            }}
            onOpenSession={openFromNotification}
          />
        </div>
      </div>

      <AgentPills
        agents={agents}
        active={activeAgent}
        onSelect={switchAgent}
        onPrefetchAgent={(name) => prefetchSessions(name, PAGE_SIZE)}
        multiActive={multiActive}
        onMulti={() => setMultiActive(true)}
        proxyDown={proxyDown}
        loading={!agentsLoaded}
        error={agentsError}
        onRetry={() => void loadAgents()}
      />
      <div className="chat-meta">
        <span className="chat-meta-left" title={!multiActive && activeSession?.cwd ? activeSession.cwd : undefined}>
          <strong>{multiActive ? "Multi-Chat" : activeSession?.title || "New chat"}</strong>
          {!multiActive && activeSession?.cwd ? <span className="chat-meta-path"> · {shortPath(activeSession.cwd)}</span> : null}
        </span>
        {/* No agent name here: the pills above already say which agent is
            active — repeating "Claude Code" small by the bell was stray. */}
        <span className="chat-meta-right">
          {multiActive ? (
            "One room, every agent"
          ) : activeAgent === "atlas" || activeSession?.agent === "atlas" ? (
            <BrainPill lane="voice" onClick={() => window.dispatchEvent(new window.CustomEvent<string>("atlas:operator-open-panel", { detail: "settings" }))} />
          ) : (
            activeSession?.model || ""
          )}
        </span>
      </div>
      </div>

      {proxyDown && (
        <div className="chat-proxy-banner" role="alert">
          <span className="chat-proxy-banner-dot" aria-hidden="true" />
          <span className="chat-proxy-banner-text">
            <strong>
              {proxy?.running
                ? "The Atlas proxy is running but not answering."
                : "The Atlas proxy is stopped."}
            </strong>{" "}
            Agents routed through Atlas cannot reply until it is{" "}
            {proxy?.running ? "restarted" : "started"} — sending fails
            fast and keeps your draft.
          </span>
          <ProxyAction
            action={proxy?.running ? "restart" : "start"}
            onDone={() => { void loadAgents(); }}
          />
        </div>
      )}

      {multiActive ? (
        <Suspense fallback={<div className="skeleton" style={{ height: 420 }} aria-busy="true" />}><RoomWorkspace user={user} proxyDown={proxyDown} /></Suspense>
      ) : (
        <>

      <TabBar
        tabs={tabs}
        activeId={activeTab}
        paneIds={paneIds}
        onActivate={(id) => {
          // Already open in an added pane: focus it, never duplicate
          // it into the main pane.
          const paneIdx = paneIds.indexOf(id);
          if (paneIdx > 0) {
            setFocusedPane(PANE_KEYS[paneIdx]);
            return;
          }
          setActiveTab(id);
          setFocusedPane("a");
          const t = tabs.find((x) => x.id === id);
          if (t?.kind === "agent") {
            const draft = getDraft(id);
            if (draft) {
              // Reopen the unsent draft: empty pane, greeting, composer.
              if (slotRef.current.a.sid && slotRef.current.a.sid !== id) {
                unsubscribe(slotRef.current.a.sid);
              }
              setSlotA({ ...emptySlot(), sid: id });
              return;
            }
            const sess = sessionFor(id);
            if (sess) loadInto(sess, "a");
          }
        }}
        onSplit={() => {
          // Picker lives in the sessions rail: make sure it is visible
          // (phone starts collapsed; split rail is icon-width on iPad).
          setSessionsCollapsed(false);
          toggleSplit();
        }}
        onClose={(id) => {
          clearDraft(id);
          closeTab(id);
        }}
        onNewTab={() => void openTerminalFor()}
      />

      <div className={`chat-body ${split ? "is-split" : ""} ${splitPicker ? "split-picking" : ""} ${paneCount >= 3 ? "many-panes" : ""}`}>
        <SessionSidebar
          sessions={sessions}
          activeId={activeTab}
          query={query}
          onQuery={setQuery}
          searchResults={searchResults}
          searching={searching}
          onSelect={selectSession}
          onPrefetch={prefetch}
          onNew={() => newSession()}
          onRename={renameSession}
          onDelete={deleteSession}
          splitPicker={splitPicker}
          openPaneIds={paneIds}
          paneCount={paneCount}
          onPickRight={(sess) => {
            addPane(sess);
            if (window.innerWidth <= 700) setSessionsCollapsed(true);
          }}
          onCancelSplitPick={() => setSplitPicker(false)}
          collapsed={sessionsCollapsed}
          onToggleCollapse={() => setSessionsCollapsed((v) => !v)}
          loading={sessionsLoading}
          loadingMore={sessionsLoadingMore}
          hasMore={sessionsHasMore}
          onLoadMore={() => void loadMoreSessions(activeAgent, PAGE_SIZE)}
          onOpenOperator={(view) => window.dispatchEvent(new window.CustomEvent<string>("atlas:operator-open-panel", { detail: view }))}
        />
        <div
          className={`chat-main panes-${paneCount}`}
          style={
            paneCount === 2
              ? { gridTemplateColumns: `minmax(0, ${splitRatio}fr) 6px minmax(0, ${1 - splitRatio}fr)` }
              : undefined
          }
        >
          {PANE_KEYS.slice(0, paneCount).map((key, i) => {
            const sess = sessionFor(paneIds[i] || "");
            const tab = tabs.find((x) => x.id === paneIds[i]);
            return (
              <Fragment key={key}>
                {i === 1 && paneCount === 2 && (
                  <div
                    className="chat-split-bar"
                    role="separator"
                    aria-orientation="vertical"
                    aria-label="Resize split panes"
                    aria-valuenow={Math.round(splitRatio * 100)}
                    aria-valuemin={20}
                    aria-valuemax={80}
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === "ArrowLeft") {
                        e.preventDefault();
                        setSplitRatio((r) => Math.max(0.2, r - 0.04));
                      }
                      if (e.key === "ArrowRight") {
                        e.preventDefault();
                        setSplitRatio((r) => Math.min(0.8, r + 0.04));
                      }
                    }}
                    onMouseDown={(e) => {
                      const bar = e.currentTarget;
                      const parent = bar.parentElement;
                      if (!parent) return;
                      const move = (ev: MouseEvent) => {
                        const rect = parent.getBoundingClientRect();
                        const r = (ev.clientX - rect.left) / rect.width;
                        setSplitRatio(Math.min(0.8, Math.max(0.2, r)));
                      };
                      const up = () => {
                        window.removeEventListener("mousemove", move);
                        window.removeEventListener("mouseup", up);
                        document.body.style.cursor = "";
                        document.body.style.userSelect = "";
                      };
                      document.body.style.cursor = "col-resize";
                      document.body.style.userSelect = "none";
                      window.addEventListener("mousemove", move);
                      window.addEventListener("mouseup", up);
                    }}
                  />
                )}
                <div
                  className={`chat-pane pane-${key} ${split && focusedPane === key ? "focused" : ""}`}
                  onMouseDown={() => split && setFocusedPane(key)}
                >
                  {split && (
                    <div className="chat-pane-bar">
                      <AgentIcon agent={sess?.agent || tab?.agent || ""} size={13} />
                      <span className="chat-pane-bar-title">
                        {sess?.title || tab?.label || "Chat"}
                      </span>
                      <span className="chat-pane-bar-agent">
                        {sess?.display || displayOf(sess?.agent || tab?.agent || "")}
                      </span>
                      <span className="chat-pane-bar-ctl">
                        <button
                          type="button"
                          disabled={i === 0}
                          onClick={() => movePane(key, -1)}
                          aria-label="Move pane left"
                          title="Move pane left"
                        >
                          <ChevronLeft size={14} strokeWidth={1.75} aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          disabled={i === paneCount - 1}
                          onClick={() => movePane(key, 1)}
                          aria-label="Move pane right"
                          title="Move pane right"
                        >
                          <ChevronRight size={14} strokeWidth={1.75} aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          onClick={() => closePane(key)}
                          aria-label={`Close pane ${sess?.title || tab?.label || ""}`}
                          title="Close pane"
                        >
                          <X size={14} strokeWidth={1.75} aria-hidden="true" />
                        </button>
                      </span>
                    </div>
                  )}
                  {renderPane(key)}
                </div>
              </Fragment>
            );
          })}
        </div>
      </div>

        </>
      )}

      <Shortcuts
        open={shortcutsOpen}
        onClose={() => setShortcutsOpen(false)}
        notifyOn={notifyOn}
        onToggleNotify={(on) => {
          setNotifyOn(on);
          setNotifyEnabled(on);
        }}
      />

      {prompt && (
        <PromptModal
          title={prompt.title}
          label={prompt.label}
          placeholder={prompt.placeholder}
          secret={prompt.secret}
          confirmOnly={prompt.confirmOnly}
          confirmLabel={prompt.confirm}
          onCancel={() => settlePrompt("")}
          onSubmit={(v) => settlePrompt(v)}
        />
      )}
    </div>
  );
}
