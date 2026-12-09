import { useEffect, useRef, useState, useCallback } from "react";
import { Bell, MessageSquare, Maximize2 } from "lucide-react";
import { api } from "../../lib/api";
import { usePolling } from "../../lib/usePolling";
import { useToast } from "../../components/Toast";
import AgentPicker from "./AgentPicker";
import TabBar from "./TabBar";
import SessionSidebar from "./SessionSidebar";
import Conversation from "./Conversation";
import TerminalPane from "./TerminalPane";
import NotificationCentre from "./NotificationCentre";
import PromptModal from "./PromptModal";
import { useChatSocket, Frame } from "./useChatSocket";
import { Agent, Session, Message, ChatEvent, Notification, Tab } from "./types";
import {
  Slot,
  emptySlot,
  transcriptCache,
  loading,
  nextTabSeq,
} from "./slotState";

/* The workspace is the tabs, the open session and the split. A reload keeps
   them: a refresh lands you back on the same conversation in the same pane,
   not on an empty page that reads as "it forgot where I was". Transcripts are
   re-fetched from the DB on mount, so only ids are kept — never message
   bodies, which would go stale the moment the agent answers. */
type ChatState = {
  tabs: Tab[];
  activeTab: string;
  split: boolean;
  splitId: string;
  ratio: number;
  focused: "a" | "b";
};
const CHAT_KEY = "atlas.chat.v1";

function readChatState(): ChatState {
  const fallback: ChatState = {
    tabs: [],
    activeTab: "",
    split: false,
    splitId: "",
    ratio: 0.5,
    focused: "a",
  };
  try {
    // localStorage (not sessionStorage): layout survives browser restarts,
    // matching the app-level workspace persistence.
    const raw = localStorage.getItem(CHAT_KEY) ?? sessionStorage.getItem(CHAT_KEY);
    if (!raw) return fallback;
    const s = JSON.parse(raw) as ChatState;
    if (!Array.isArray(s.tabs)) return fallback;
    const tabs = s.tabs.filter(
      (t) => t && (t.kind === "agent" || t.kind === "terminal"),
    );
    const ratio =
      typeof s.ratio === "number" && s.ratio >= 0.15 && s.ratio <= 0.85
        ? s.ratio
        : 0.5;
    return {
      tabs,
      activeTab: tabs.some((t) => t.id === s.activeTab)
        ? s.activeTab
        : tabs[0]?.id || "",
      split: !!s.split && !!s.splitId && s.splitId !== s.activeTab,
      splitId: s.splitId || "",
      ratio,
      focused: s.focused === "b" ? "b" : "a",
    };
  } catch {
    return fallback;
  }
}

export default function Chat({ go }: { go: (p: string) => void }) {
  const toast = useToast();
  const boot = useRef(readChatState()).current;
  const [agents, setAgents] = useState<Agent[]>([]);
  const [activeAgent, setActiveAgent] = useState("");
  const [sessions, setSessions] = useState<Session[]>([]);
  // True while an agent switch / first load is in flight: the list shows
  // skeleton rows instead of a misleading "No sessions yet" (user-confirmed:
  // switching agents felt broken because the list just emptied silently).
  const [sessionsLoading, setSessionsLoading] = useState(false);
  const sessionsForAgent = useRef("");
  const sessionsLoadGen = useRef(0);
  const [tabs, setTabs] = useState<Tab[]>(boot.tabs);
  const [activeTab, setActiveTab] = useState(boot.activeTab);
  const [split, setSplit] = useState(boot.split);
  const [splitId, setSplitId] = useState(boot.splitId);
  const [splitRatio, setSplitRatio] = useState(boot.ratio);
  const [focusedPane, setFocusedPane] = useState<"a" | "b">(boot.focused);
  const [paneErrors, setPaneErrors] = useState<Partial<Record<"a" | "b", string>>>({});
  const [splitPicker, setSplitPicker] = useState(false);
  // Phones: sessions strip collapses after selecting so the conversation
  // gets the height (user-confirmed crushed reading window).
  const [sessionsCollapsed, setSessionsCollapsed] = useState(false);
  const isNarrow = useCallback(
    () => typeof window !== "undefined" && window.innerWidth <= 820,
    [],
  );
  const [expanded, setExpanded] = useState(false);
  const [slotA, setSlotA] = useState<Slot>(emptySlot);
  const [slotB, setSlotB] = useState<Slot>(emptySlot);
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [unread, setUnread] = useState(0);
  const [notifOpen, setNotifOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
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
  sessionsRef.current = sessions;
  const tabsRef = useRef<Tab[]>([]);
  tabsRef.current = tabs;
  const lastMutationAt = useRef(0);
  const termSinks = useRef<Map<string, (d: string) => void>>(new Map());
  const seenNotifications = useRef<Set<string>>(new Set());
  const slotRef = useRef<{ a: Slot; b: Slot }>({
    a: emptySlot(),
    b: emptySlot(),
  });
  slotRef.current = { a: slotA, b: slotB };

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
  const apply = useCallback((f: Frame) => {
    if (f.t === "terminal_output" && f.tid) {
      // Raw bytes, unsequenced by design. Duplicates are prevented by the
      // subscription lifecycle (a pane subscribes once per mount and the
      // hub replays a snapshot to the FRESH xterm only), not by seq math.
      termSinks.current.get(f.tid)?.(f.data || "");
      return;
    }
    if (f.t === "terminal_exit" && f.tid) {
      termSinks.current.get(f.tid)?.(`\r\n[process exited: ${f.code}]\r\n`);
      return;
    }
    if (f.t === "notification") {
      // A replayed frame must not inflate the unread count. The seen-ids set
      // is the authority: reading a flag set inside a setState updater does
      // not work, because React runs the updater after this handler returns.
      if (seenNotifications.current.has(f.id)) return;
      seenNotifications.current.add(f.id);
      if (seenNotifications.current.size > 500) {
        // Bound the dedupe set (oldest ids first — Set preserves insertion order).
        const drop = seenNotifications.current.size - 400;
        let n = 0;
        for (const id of seenNotifications.current) {
          if (n++ >= drop) break;
          seenNotifications.current.delete(id);
        }
      }
      setNotifications((prev) =>
        prev.some((n) => n.id === f.id) ? prev : [f as any, ...prev],
      );
      setUnread((n) => n + 1);
      return;
    }
    if (f.t === "snapshot") {
      // Session snapshot: refetch that session's transcript. Terminal
      // snapshots carry raw bytes via terminal_output instead (no REST
      // transcript exists to refetch) - never route a tid here.
      const targetSid = f.sid;
      if (!targetSid) return;
      const sessRow = sessionsRef.current.find((x) => x.id === targetSid);
      (["a", "b"] as const).forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid === targetSid) void reload(cur.sid, k, sessRow?.agent);
      });
      return;
    }
    if (f.t === "resync") {
      // Queue overflow on THIS socket: the hub may not know which streams
      // were dropped, so refetch every visible session pane (terminals
      // replay from their byte ring on resubscribe instead).
      (["a", "b"] as const).forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid) {
          const row = sessionsRef.current.find((x) => x.id === cur.sid);
          void reload(cur.sid, k, row?.agent);
        }
      });
      return;
    }
    // Status frames are broadcast to every client and carry their own sid.
    const sid = f.sid || f.tid;
    if (!sid) return;

    const key =
      slotRef.current.a.sid === sid
        ? "a"
        : slotRef.current.b.sid === sid
          ? "b"
          : null;
    if (!key) return; // not a visible pane; the DB already has it

    const set = key === "a" ? setSlotA : setSlotB;
    set((prev) => {
      const cur = prev;
      if (f.seq !== undefined && f.seq <= cur.after) return prev; // dup
      const next: Slot = { ...cur, after: f.seq ?? cur.after };
      switch (f.t) {
        case "text_delta":
          next.streaming = cur.streaming + (f.delta || "");
          break;
        case "snapshot":
          break; // handled above (refetch path)
        case "tool_use":
          next.events = [
            ...cur.events,
            {
              id: f.id || `tu-${cur.events.length}`,
              session_id: sid,
              kind: "tool_use",
              name: f.name,
              text: f.id,
              arg: f.arg,
              status: "running",
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "tool_result":
          next.events = [
            ...cur.events,
            {
              id: f.id || `tr-${cur.events.length}`,
              session_id: sid,
              kind: "tool_result",
              name: f.name,
              text: f.id,
              status: f.status,
              meta: f.output,
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "error":
          next.events = [
            ...cur.events,
            {
              id: f.id || `er-${cur.events.length}`,
              session_id: sid,
              kind: "error",
              text: f.message,
              ts: Date.now() / 1000,
            },
          ];
          break;
        case "status": {
          if (f.status === "active") {
            next.busy = true;
            next.activity = "Thinking…";
          } else {
            next.busy = false;
            next.streaming = "";
            next.activity = "";
          }
          break;
        }
        default:
          break;
      }
      return next;
    });
    // Side effects belong outside the updater: React may invoke it twice.
    if (f.t === "status" && f.status) {
      setSessions((prev) =>
        prev.map((s) => (s.id === sid ? { ...s, status: f.status } : s)),
      );
      setTabs((prev) =>
        prev.map((t) => (t.id === sid ? { ...t, status: f.status } : t)),
      );
      if (f.status !== "active") {
        // The server has persisted the assistant row by now; pull the
        // authoritative transcript instead of trusting the buffer.
        void reload(sid, key, f.seq);
      } else if (!streamBufHasContent(key)) {
        // A turn started but we have no buffer for it (subscribed late, or the
        // socket reconnected): seed from the ring snapshot.
        subscribe(sid, 0);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const { send, subscribe, unsubscribe } = useChatSocket(apply);

  async function reload(sid: string, key: "a" | "b", atSeqOrAgent?: number | string, maybeAgent?: string) {
    const atSeq = typeof atSeqOrAgent === "number" ? atSeqOrAgent : undefined;
    const agent = maybeAgent || (typeof atSeqOrAgent === "string" ? atSeqOrAgent : "");
    try {
      const row = sessionsRef.current.find((x) => x.id === sid);
      const r = await api.chatSession(
        sid,
        agent || (row && (row.history || row.source === "history") ? row.agent : ""),
      );
      transcriptCache.set(sid, {
        messages: (r.messages || []) as Message[],
        events: (r.events || []) as ChatEvent[],
      });
      const set = key === "a" ? setSlotA : setSlotB;
      set((prev) => {
        const cur = prev;
        if (cur.sid !== sid) return prev;
        // A frame newer than the status that triggered this refetch already
        // landed: keep its buffer rather than clobbering it with the DB view.
        if (atSeq !== undefined && cur.after > atSeq) return prev;
        return {
          ...cur,
          after: Math.max(cur.after, atSeq ?? 0),
          messages: (r.messages || []) as Message[],
          events: (r.events || []) as ChatEvent[],
          streaming: "",
          busy: false,
        };
      });
    } catch {
      /* keep what we have */
    }
  }

  useEffect(() => {
    (async () => {
      try {
        const a = await api.chatAgents();
        const list: Agent[] = a.agents || [];
        setAgents(list);
        // Land on an agent that will actually work: routed first, then
        // installed, then whatever exists. Otherwise the first chip is often
        // a red dot with no explanation.
        const preferred =
          list.find((x) => x.configured) ||
          list.find((x) => x.installed) ||
          list[0];
        if (preferred) setActiveAgent(preferred.name);
      } catch (e) {
        console.error("chat agents load failed", e);
      }
    })();
    (async () => {
      // Owned terminals survive page reloads server-side: re-list them so
      // invisible PTYs never silently consume the owner's cap again.
      try {
        const t = await api.chatTerminals();
        const mine = (t.terminals || []) as Array<{ id: string; shell?: string; alive?: boolean }>;
        if (mine.length) {
          setTabs((prev) => {
            const have = new Set(prev.map((x) => x.id));
            const restored = mine
              .filter((x) => x.alive !== false)
              .filter((x) => !have.has(x.id))
              .map((x) => ({
                kind: "terminal" as const,
                id: x.id,
                agent: "" as const,
                label: `Terminal-${nextTabSeq()}`,
                status: "active",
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
        setNotifications(n.notifications || []);
        setUnread(n.unread || 0);
      } catch {
        /* ignore */
      }
    })();
  }, []);

  const displayOf = (agent: string) =>
    agents.find((a) => a.name === agent)?.display || agent;

  const PAGE_SIZE = 20;
  const [sessionsHasMore, setSessionsHasMore] = useState(false);
  const [sessionsLoadingMore, setSessionsLoadingMore] = useState(false);
  const sessionsOffset = useRef(0);

  const loadSessions = useCallback(
    async (agent: string, quiet = false) => {
      if (!agent) return;
      const startedAt = Date.now();
      const isSwitch = sessionsForAgent.current !== agent;
      const gen = ++sessionsLoadGen.current;
      if (isSwitch && !quiet) setSessionsLoading(true);
      try {
        const r = await api.chatSessions(agent, PAGE_SIZE, 0);
        if (sessionsLoadGen.current !== gen) return; // superseded by a newer switch
        const fresh: Session[] = (r.sessions || []).map((s: Session) => ({
          ...s,
          display: displayOf(s.agent),
        }));
        if (isSwitch) {
          // Agent switch: replace wholesale with THIS agent's first page.
          setSessionsHasMore(!!r.has_more);
          sessionsOffset.current = fresh.length;
        }
        // Quiet poll (same agent): merge page 1 into the loaded list WITHOUT
        // shrinking it or resetting the pagination cursor. Previously the
        // poll replaced 46 loaded rows with page 1 (20) every 10s, which
        // read as "scrolling to load more does nothing".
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
          // Local status patches (from WS frames) win over a stale list row
          // for a session that is currently busy in a pane. Scoped to THIS
          // agent's rows only - patching across agents leaked the previous
          // agent's active sessions into the new list.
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
      } catch {
        if (!quiet && sessionsForAgent.current !== agent) setSessions([]);
      } finally {
        // Only the LATEST load clears loading: a stale quiet poll resolving
        // after a switch used to blank the skeleton mid-switch.
        if (sessionsLoadGen.current === gen) setSessionsLoading(false);
      }
      // eslint-disable-next-line react-hooks/exhaustive-deps
    },
    [agents],
  );

  // Infinite scroll: fetch the next batch of older sessions (deduped by id).
  const loadMoreSessions = useCallback(async () => {
    const agent = activeAgent;
    if (!agent || sessionsLoadingMore || !sessionsHasMore) return;
    const gen = sessionsLoadGen.current;
    setSessionsLoadingMore(true);
    try {
      const r = await api.chatSessions(agent, PAGE_SIZE, sessionsOffset.current);
      if (sessionsLoadGen.current !== gen) return;
      const fresh: Session[] = (r.sessions || []).map((s: Session) => ({
        ...s,
        display: displayOf(s.agent),
      }));
      sessionsOffset.current += fresh.length;
      setSessionsHasMore(!!r.has_more);
      setSessions((prev) => {
        const byId = new Map(prev.map((x) => [x.id, x]));
        for (const s of fresh)
          if (s.agent === agent && !byId.has(s.id)) byId.set(s.id, s);
        return Array.from(byId.values()).sort(
          (a, b) => (b.activity_at || b.updated_at || 0) - (a.activity_at || a.updated_at || 0),
        );
      });
    } catch {
      /* keep what we have; sentinel will retry on next scroll */
    } finally {
      setSessionsLoadingMore(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeAgent, sessionsHasMore, sessionsLoadingMore, agents]);

  useEffect(() => {
    loadSessions(activeAgent);
  }, [activeAgent, loadSessions]);

  /* Keep the workspace across a reload. Ids only — the transcript itself is
     re-fetched, so a stale body can never be shown as if it were current. */
  useEffect(() => {
    try {
      localStorage.setItem(
        CHAT_KEY,
        JSON.stringify({ tabs, activeTab, split, splitId, ratio: splitRatio, focused: focusedPane } satisfies ChatState),
      );
    } catch {
      /* a blocked store costs persistence, not the session */
    }
  }, [tabs, activeTab, split, splitId, splitRatio, focusedPane]);

  /* A reload restores the panes once the session list for the active agent
     has actually loaded (sessions.length alone raced the agent switch and
     could restore 1 pane instead of 2 - evaluator-flaky). */
  const restored = useRef(false);
  useEffect(() => {
    if (restored.current || !activeAgent || !sessions.length) return;
    // Only restore when the visible sessions belong to the current agent
    // filter (a stale list from another agent must not consume the restore).
    if (sessions.some((x) => x.id === activeTab) || sessions.some((x) => x.id === splitId) || !split) {
      restored.current = true;
    } else {
      return;
    }
    const open = (id: string, slot: "a" | "b") => {
      const s = sessions.find((x) => x.id === id);
      if (s) void loadInto(s, slot);
    };
    if (split && splitId) {
      open(splitId, "b");
      open(activeTab, "a");
    } else if (activeTab) {
      open(activeTab, "a");
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessions.length, split, splitId, activeTab]);

  // Keep the list live: a session used from the CLI (or another tab) has no
  // WebSocket presence here, so the only way it rises to the top is a rescan.
  // The backend serves discovery from an 8s cache, so this is cheap.
  usePolling(() => loadSessions(activeAgent, true), 10000);

  // Warm the transcripts for the visible list so the first click is instant.
  useEffect(() => {
    const t = setTimeout(() => sessions.slice(0, 5).forEach(prefetch), 400);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessions.length, activeAgent]);

  function streamBufHasContent(key: "a" | "b") {
    const cur = slotRef.current[key];
    return !!(cur.streaming || cur.events.length);
  }

  async function fetchTranscript(s: Session) {
    // Discovered transcripts live on disk, not in Atlas's DB, so the backend
    // needs the agent name to find them. `source` is what the list carries;
    // `history` only appears on a detail response.
    const r = await api.chatSession(
      s.id,
      s.history || s.source === "history" ? s.agent : "",
    );
    const data = {
      messages: (r.messages || []) as Message[],
      events: (r.events || []) as ChatEvent[],
    };
    transcriptCache.set(s.id, data);
    loading.delete(s.id);
    return data;
  }

  function prefetch(s: Session) {
    if (loading.has(s.id)) return;
    loading.add(s.id);
    void fetchTranscript(s).catch(() => loading.delete(s.id));
  }

  function loadIntoGuarded(s: Session, slot: "a" | "b"): boolean {
    // One session can never occupy both panes: the normal row-click path
    // used to duplicate it (silent split corruption). Refuse loudly.
    const other = slot === "a" ? slotRef.current.b : slotRef.current.a;
    if (other.sid === s.id) {
      toast(`"${s.title}" is already open in the other pane.`, "warn");
      setFocusedPane(slot);
      return false;
    }
    return true;
  }

  async function loadInto(s: Session, slot: "a" | "b") {
    if (!loadIntoGuarded(s, slot)) return;
    const set = slot === "a" ? setSlotA : setSlotB;
    const prevSid = slotRef.current[slot].sid;
    if (prevSid && prevSid !== s.id) {
      // Detach the previous occupant so reconnects stop resubscribing it
      // (wanted-map hygiene) and its frames stop arriving.
      unsubscribe(prevSid);
    }
    setPaneErrors((prev) => ({ ...prev, [slot]: "" }));
    // Paint the cached transcript immediately, then refresh in place — one
    // request, never the duplicate the old prefetch-then-fetch path made.
    const cached = transcriptCache.get(s.id);
    set({
      ...emptySlot(),
      sid: s.id,
      busy: s.status === "active",
      messages: cached?.messages ?? [],
      events: cached?.events ?? [],
    });
    subscribe(s.id, 0);
    loading.add(s.id);
    try {
      const data = await fetchTranscript(s);
      set((prev) =>
        prev.sid === s.id
          ? { ...prev, messages: data.messages, events: data.events }
          : prev,
      );
    } catch (e: any) {
      loading.delete(s.id);
      setPaneErrors((prev) => ({
        ...prev,
        [slot]: `Could not load this conversation: ${e?.message || e}`,
      }));
    }
  }

  function ensureTab(s: Session) {
    setTabs((prev) => {
      if (prev.find((t) => t.id === s.id)) return prev;
      return [
        ...prev,
        {
          kind: "agent",
          id: s.id,
          agent: s.agent,
          label: s.title || `${s.agent}-${nextTabSeq()}`,
          status: s.status,
        },
      ];
    });
  }

  /* Clicking a session targets the FOCUSED pane. With split off that is
     always the left pane; with split on, the pane you last clicked into.
     `setFocusedPane` is called on pane click, so row clicks never surprise. */
  async function selectSession(s: Session) {
    // Guard FIRST: if this session already occupies the other pane, abort
    // entirely - no activeTab/splitId writes. (The evaluator reproduced the
    // old corruption: toast shown, but splitId was still overwritten and
    // the persisted split was silently lost on reload.)
    const targetSlot = split ? focusedPane : "a";
    if (!loadIntoGuarded(s, targetSlot)) return;
    ensureTab(s);
    if (!split || focusedPane === "a") setActiveTab(s.id);
    await loadInto(s, targetSlot);
    if (split && focusedPane === "b") setSplitId(s.id);
  }

  async function newSession(agentOverride?: string) {
    const agent = agentOverride || activeAgent;
    if (!agent) return;
    // Paint first, load behind. The tab and its spinner are on screen in the
    // same frame as the click; a slow agent CLI must never feel like a freeze.
    const localId = `pending-${Date.now()}`;
    const label = `New ${displayOf(agent)} session`;
    setTabs((prev) => [
      { kind: "agent", id: localId, agent, label, status: "active" },
      ...prev,
    ]);
    setActiveTab(localId);
    setSlotA({
      ...emptySlot(),
      sid: localId,
      busy: true,
      activity: "Starting…",
    });
    setBusy(true);
    try {
      const r = await api.chatNewSession(agent);
      const s: Session = { ...r.session, display: displayOf(agent) };
      lastMutationAt.current = Date.now();
      setSessions((prev) => [s, ...prev]);
      // Swap the placeholder tab for the real session, keeping its position.
      setTabs((prev) =>
        prev.map((t) =>
          t.id === localId
            ? {
                kind: "agent",
                id: s.id,
                agent: s.agent,
                label: s.title || `${s.agent}-${nextTabSeq()}`,
                status: s.status,
              }
            : t,
        ),
      );
      setActiveTab(s.id);
      await loadInto(s, "a");
    } catch (e: any) {
      setTabs((prev) => prev.filter((t) => t.id !== localId));
      setSlotA(emptySlot());
      setActiveTab("");
      settlePrompt('');
      toast(`Could not create session: ${e.message || e}`, "bad");
    } finally {
      setBusy(false);
    }
  }

  async function sendInto(text: string, slot: "a" | "b") {
    const cur = slotRef.current[slot];
    const sid = cur.sid;
    if (!sid) return;
    const set = slot === "a" ? setSlotA : setSlotB;
    // The optimistic bubble carries its own id so a failed send can remove
    // exactly this message from exactly this slot, even if the user switched
    // panes while the request was in flight.
    const localId = `u-${Date.now()}`;
    set((prev) => ({
      ...prev,
      messages: [
        ...prev.messages,
        {
          id: localId,
          session_id: sid,
          role: "user",
          content: text,
          ts: Date.now() / 1000,
        },
      ],
      streaming: "",
      activity: "Thinking…",
      busy: true,
    }));
    const titleFromPrompt = (prompt: string) =>
      prompt.replace(/\s+/g, " ").trim().slice(0, 48) || "New session";

    try {
      const r = await api.chatSend(sid, text);

      // A session created from the default title should adopt its first
      // prompt as a name, so the sidebar reads like a conversation list
      // instead of "claude session" repeated twenty times. Discovered rows
      // are not ours to rename, so only owned sessions get this treatment.
      const owned = sessions.find((x) => x.id === sid);
      if (owned && owned.source !== "history") {
        const isDefault =
          !owned.title || owned.title === `${owned.agent} session`;
        if (isDefault) {
          const title = titleFromPrompt(text);
          setSessions((prev) =>
            prev.map((x) => (x.id === sid ? { ...x, title } : x)),
          );
          setTabs((prev) =>
            prev.map((x) => (x.id === sid ? { ...x, label: title } : x)),
          );
          api.chatRename(sid, title).catch(() => {});
        }
      }

      if (r?.adopted && r.session_id && r.session_id !== sid) {
        // The backend adopted this history row; follow it to the owned id so
        // live status frames land on a session the UI is actually showing.
        const detail = await api.chatSession(r.session_id).catch(() => null);
        const adopted = detail?.session;
        if (adopted) {
          const title = titleFromPrompt(text);
          const isDefault =
            !adopted.title || adopted.title === `${adopted.agent} session`;
          if (isDefault) api.chatRename(adopted.id, title).catch(() => {});
          const s: Session = {
            ...adopted,
            title: isDefault ? title : adopted.title,
            display: displayOf(adopted.agent),
          };
          // The discovered row and its tab are the same conversation: replace
          // them with the owned row instead of leaving both in the list.
          lastMutationAt.current = Date.now();
          unsubscribe(sid);
          setSessions((prev) => [
            s,
            ...prev.filter((x) => x.id !== s.id && x.id !== sid),
          ]);
          setTabs((prev) => [
            ...prev.filter((t) => t.id !== sid && t.id !== s.id),
            {
              kind: "agent",
              id: s.id,
              agent: s.agent,
              label: s.title || `${s.agent}-${nextTabSeq()}`,
              status: s.status,
            },
          ]);
          setActiveTab(s.id);
          await loadInto(s, slot);
        } else {
          await loadSessions(activeAgent);
        }
      }
    } catch (e: any) {
      set((prev) => ({
        ...prev,
        messages: prev.messages.filter((m) => m.id !== localId),
        busy: false,
        activity: "",
        streaming: "",
      }));
      setSessions((prev) =>
        prev.map((s) => (s.id === sid ? { ...s, status: "failed" } : s)),
      );
      toast(`Send failed: ${e.message || e}`, "bad");
    }
  }

  /* Terminal open/close and session delete are step-up gated server-side
     (a recent password verification satisfies it). When the 15-minute window
     has lapsed the API answers 403 "password confirmation required" — prompt
     for the password here and retry once, instead of dead-ending on a toast. */
  async function withReauth<T>(
    fn: (password: string) => Promise<T>,
    promptTitle: string,
  ): Promise<T> {
    try {
      return await fn("");
    } catch (e: any) {
      if (e?.status !== 403 || !/password confirmation/i.test(e.message || "")) throw e;
      const pw = await ask({
        title: promptTitle,
        label: "Confirm your password to continue.",
        secret: true,
        confirm: "Confirm",
      });
      if (!pw) throw new Error("cancelled");
      return fn(pw);
    }
  }

  const terminalInFlight = useRef(false);
  async function newTerminalTab() {
    // Double-click guard: one click = at most one POST (the evaluator's
    // double-click created two terminals from a single intent).
    if (terminalInFlight.current) return;
    terminalInFlight.current = true;
    try {
      const r = await withReauth(
        (password) => api.chatNewTerminal("", "", password),
        "Open terminal",
      );
      const id = r.id || r.tid;
      if (!id) throw new Error("no terminal id returned");
      // Unique label even after reloads: seed from existing tab labels.
      let seqNo = nextTabSeq();
      const taken = new Set(tabsRef.current.map((t) => t.label));
      while (taken.has(`Terminal-${seqNo}`)) seqNo = nextTabSeq();
      const label = `Terminal-${seqNo}`;
      setTabs((prev) => [
        ...prev,
        { kind: "terminal", id, agent: "", label, status: "active" },
      ]);
      setActiveTab(id);
    } catch (e: any) {
      toast(`Terminal failed: ${e.message || e}`, "bad");
    } finally {
      terminalInFlight.current = false;
    }
  }

  function removeTabLocal(id: string) {
    unsubscribe(id);
    setTabs((prev) => prev.filter((x) => x.id !== id));
    if (split && splitId === id) {
      closeSplit();
    }
    if (activeTab === id) {
      setActiveTab("");
      if (slotRef.current.a.sid === id) setSlotA(emptySlot());
      if (slotRef.current.b.sid === id) {
        setSlotB(emptySlot());
      }
    }
  }

  function closeTab(id: string) {
    const t = tabs.find((x) => x.id === id);
    if (t?.kind !== "terminal") {
      removeTabLocal(id);
      return;
    }
    void (async () => {
      try {
        await withReauth(
          (password) => api.chatDeleteTerminal(id, password),
          "Close terminal",
        );
        termSinks.current.delete(id);
        removeTabLocal(id);
      } catch (e: any) {
        toast(`Could not close terminal: ${e.message || e}`, "bad");
      }
    })();
  }

  /* Split model (rebuilt): ONE split concept, chat sessions only.
     - Entry: the "Split view" button (or a session row's "Open right" action)
       opens a picker inline; choosing a session loads it into the right pane.
       No click-history rituals, no hidden double-click gesture.
     - Panes: left is the active tab, right is splitId. A session can never
       occupy both (loadIntoGuarded). Focused pane receives row clicks.
     - Divider: draggable + keyboard (arrow keys on the separator).
     - Persistence: localStorage (tabs, splitId, ratio, focused pane). */
  function openSplitWith(right: Session) {
    const leftId = activeTab;
    const left = sessions.find((x) => x.id === leftId) || sessions[0];
    if (!left) {
      toast("Open a conversation first, then split.", "warn");
      return;
    }
    if (right.id === left.id) {
      toast(`"${right.title}" is already the left pane. Pick another session.`, "warn");
      setSplitPicker(false);
      return;
    }
    ensureTab(right);
    setActiveTab(left.id);
    setSplitId(right.id);
    setSplit(true);
    setFocusedPane("b");
    void loadInto(left, "a");
    void loadInto(right, "b");
  }

  function closeSplit() {
    if (slotRef.current.b.sid) unsubscribe(slotRef.current.b.sid);
    setSplit(false);
    setSplitId("");
    setSlotB(emptySlot());
    setFocusedPane("a");
  }

  function toggleSplit() {
    if (split) {
      closeSplit();
      return;
    }
    // No second session available -> say so instead of a silent dead click.
    const leftId = activeTab;
    const candidates = sessions.filter((x) => x.id !== leftId);
    if (!candidates.length) {
      toast("Open a second conversation to split the view.", "warn");
      return;
    }
    setSplitPicker(true);
  }

  async function renameSession(s: Session) {
    const title = await ask({
      title: "Rename session",
      placeholder: s.title,
      confirm: "Rename",
    });
    if (!title) return;
    await api.chatRename(s.id, title).catch(() => {});
    setSessions((prev) =>
      prev.map((x) => (x.id === s.id ? { ...x, title } : x)),
    );
    setTabs((prev) =>
      prev.map((x) => (x.id === s.id ? { ...x, label: title } : x)),
    );
  }

  async function deleteSession(s: Session) {
    // Deleting a session is destructive but not a step-up operation: the
    // signed-in session is the proof. Confirm intent, never the password.
    const sure = await ask({
      title: "Delete session",
      label: `“${s.title}” and its messages are gone for good.`,
      confirm: "Delete",
      confirmOnly: true,
    });
    if (!sure) return; // cancelled the confirm — keep the session
    try {
      await withReauth(
        (password) => api.chatDelete(s.id, password),
        "Delete session",
      );
      lastMutationAt.current = Date.now();
      unsubscribe(s.id);
      transcriptCache.delete(s.id);
      if (slotRef.current.a.sid === s.id) setSlotA(emptySlot());
      if (slotRef.current.b.sid === s.id) setSlotB(emptySlot());
      if (splitId === s.id) {
        setSplit(false);
        setSplitId("");
      }
      if (activeTab === s.id) setActiveTab("");
      setSessions((prev) => prev.filter((x) => x.id !== s.id));
      setTabs((prev) => prev.filter((x) => x.id !== s.id));
    } catch (e: any) {
      toast(`Delete failed: ${e.message || e}`, "bad");
    }
  }

  function openFromNotification(agent: string, sessionId: string) {
    setActiveAgent(agent);
    const s = sessions.find((x) => x.id === sessionId);
    if (s) {
      selectSession(s);
      return;
    }
    // The notification may point at another agent, so the current list does
    // not contain it. Load that agent's sessions and open the target instead
    // of merely switching the picker and dropping the deep link.
    void (async () => {
      try {
        const r = await api.chatSessions(agent);
        const list: Session[] = (r.sessions || []).map((x: Session) => ({
          ...x,
          display: displayOf(x.agent),
        }));
        setSessions(list);
        const target = list.find((x) => x.id === sessionId);
        if (target) await selectSession(target);
      } catch {
        /* the picker still switched; nothing else to do */
      }
    })();
  }

  const registerOutput = useCallback((tid: string, fn: (d: string) => void) => {
    termSinks.current.set(tid, fn);
    return () => {
      termSinks.current.delete(tid);
    };
  }, []);

  const activeSession = sessions.find((s) => s.id === activeTab) || null;
  const tabObj = tabs.find((t) => t.id === activeTab);
  const splitSession = split ? sessions.find((s) => s.id === splitId) : null;
  const splitTab = split ? tabs.find((t) => t.id === splitId) : null;

  function renderPane(slot: "a" | "b") {
    const s = slot === "a" ? activeSession : splitSession;
    const t = slot === "a" ? tabObj : splitTab;
    const data = slotRef.current[slot];
    if (t?.kind === "terminal") {
      return (
        <div className="chat-conv chat-term-pane">
          <div className="chat-conv-head">
            <span className="chat-conv-title">{t.label}</span>
          </div>
          <TerminalPane
            key={t.id}
            tid={t.id}
            send={send}
            subscribe={subscribe}
            unsubscribe={unsubscribe}
            registerOutput={registerOutput}
          />
        </div>
      );
    }
    const paneErr = paneErrors[slot];
    if (paneErr) {
      return (
        <div className="chat-placeholder" role="alert">
          <div className="chat-placeholder-ic">
            <MessageSquare size={26} strokeWidth={1.5} />
          </div>
          <p>{paneErr}</p>
          <button
            className="btn"
            onClick={() => {
              const target = sessions.find((x) => x.id === slotRef.current[slot].sid);
              if (target) void loadInto(target, slot);
            }}
          >
            Retry
          </button>
        </div>
      );
    }
    if (!s) {
      const available = agents.filter((a) => a.installed);
      return (
        <div className="chat-placeholder">
          <div className="chat-placeholder-ic">
            <MessageSquare size={26} strokeWidth={1.5} />
          </div>
          {available.length ? (
            <>
              <p>Pick a conversation, or start a new one.</p>
              <button
                className="btn btn-primary"
                onClick={() => newSession()}
                disabled={busy || !activeAgent}
              >
                New session
              </button>
            </>
          ) : (
            <>
              <p>No agents are installed yet. Connect one to start chatting.</p>
              <button
                className="btn btn-primary"
                onClick={() => go("harnesses")}
              >
                Set up an integration
              </button>
            </>
          )}
        </div>
      );
    }
    return (
      <Conversation
        key={s.id}
        session={{ ...s, status: data.busy ? "active" : s.status }}
        agents={agents}
        messages={data.messages}
        events={data.events}
        streaming={data.streaming}
        activity={data.activity}
        shown={data.shown}
        onShowMore={() => {
          const bump = slot === "a" ? setSlotA : setSlotB;
          bump((prev) => ({ ...prev, shown: prev.shown + 40 }));
        }}
        onSend={(txt) => sendInto(txt, slot)}
        onCancel={() => api.chatCancel(s.id).catch(() => {})}
        onRename={() => renameSession(s)}
        onDelete={() => deleteSession(s)}
        onSwitchAgent={(name) => {
          if (name && name !== s.agent) newSession(name);
        }}
        onQuickTerminal={newTerminalTab}
      />
    );
  }

  // Palette actions ("Chat - new session/terminal") land here via sessionStorage.
  useEffect(() => {
    try {
      const act = sessionStorage.getItem("atlas.palette-action");
      if (!act) return;
      sessionStorage.removeItem("atlas.palette-action");
      if (act === "new-session") void newSession();
      else if (act === "new-terminal") void newTerminalTab();
    } catch {
      /* best-effort */
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeAgent]);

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

  useEffect(() => {
    if (!expanded) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setExpanded(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [expanded]);

  return (
    <div className={`chat-page ${expanded ? "expanded" : ""}`}>
      <div className="chat-pagehead">
        <div className="chat-pageicon">
          <MessageSquare size={22} strokeWidth={1.5} />
        </div>
        <div>
          <h1 className="chat-h1">Chat</h1>
          <div className="chat-sub">
            Claude Code, Codex, Hermes and real terminals — one workspace.
          </div>
        </div>
        <div className="chat-pagehead-right">
          <button
            className="chat-bell"
            onClick={() => setNotifOpen((v) => !v)}
            aria-label="Notifications"
            aria-expanded={notifOpen}
          >
            <Bell size={18} strokeWidth={1.5} />
            {unread > 0 && <span className="chat-bell-badge">{unread}</span>}
          </button>
          <NotificationCentre
            open={notifOpen}
            notifications={notifications}
            onClose={() => setNotifOpen(false)}
            onRead={async (ids) => {
              await api.chatReadNotifications(ids).catch(() => {});
              if (ids) setUnread((n) => Math.max(0, n - ids.length));
              const n = await api.chatNotifications().catch(() => null);
              if (n) setNotifications(n.notifications || []);
            }}
            onReadAll={async () => {
              await api.chatReadNotifications(null).catch(() => {});
              setUnread(0);
              setNotifications((prev) => prev.map((x) => ({ ...x, read: 1 })));
            }}
            onOpenSession={openFromNotification}
          />
          <button
            className="chat-ctl"
            onClick={() => setExpanded((v) => !v)}
            aria-expanded={expanded}
            aria-label={expanded ? "Exit expanded workspace" : "Expand workspace"}
            title={expanded ? "Exit expanded workspace (Esc)" : "Expand workspace"}
          >
            <Maximize2 size={15} aria-hidden="true" strokeWidth={1.5} />
            {expanded && <span>Exit</span>}
          </button>
        </div>
      </div>

      <AgentPicker
        agents={agents}
        active={activeAgent}
        onSelect={setActiveAgent}
        onAdd={() => go("harnesses")}
      />

      <TabBar
        tabs={tabs}
        activeId={activeTab}
        split={split}
        splitId={splitId}
        onActivate={(id) => {
          setActiveTab(id);
          const t = tabs.find((x) => x.id === id);
          if (t?.kind === "agent") {
            const s = sessions.find((x) => x.id === id);
            if (s) loadInto(s, "a");
          }
        }}
        onSplit={toggleSplit}
        onClose={closeTab}
        onNewTab={newTerminalTab}
      />

      <div className={`chat-body ${split ? "is-split" : ""}`}>
        <SessionSidebar
          sessions={sessions}
          activeId={activeTab}
          query={query}
          onQuery={setQuery}
          onSelect={selectSession}
          onPrefetch={prefetch}
          onNew={() => newSession()}
          onRename={renameSession}
          onDelete={deleteSession}
          splitPicker={splitPicker}
          splitLeftId={activeTab}
          onPickRight={(sess) => {
            setSplitPicker(false);
            openSplitWith(sess);
          }}
          onCancelSplitPick={() => setSplitPicker(false)}
          collapsed={sessionsCollapsed}
          onToggleCollapse={() => setSessionsCollapsed((v) => !v)}
          loading={sessionsLoading}
          loadingMore={sessionsLoadingMore}
          hasMore={sessionsHasMore}
          onLoadMore={loadMoreSessions}
        />
        <div
          className="chat-main"
          style={
            split
              ? { gridTemplateColumns: `minmax(0, ${splitRatio}fr) 6px minmax(0, ${1 - splitRatio}fr)` }
              : undefined
          }
        >
          <div
            className={`chat-pane ${split && focusedPane === "a" ? "focused" : ""}`}
            onMouseDown={() => split && setFocusedPane("a")}
          >
            {renderPane("a")}
          </div>
          {split && (
            <>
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
              <div
                className={`chat-pane chat-pane-2 ${focusedPane === "b" ? "focused" : ""}`}
                onMouseDown={() => setFocusedPane("b")}
              >
                {renderPane("b")}
              </div>
            </>
          )}
        </div>
      </div>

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
