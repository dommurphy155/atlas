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

let tabSeq = 1;

type Slot = {
  sid: string;
  messages: Message[];
  events: ChatEvent[];
  streaming: string;
  activity: string;
  busy: boolean;
  after: number; // last seq applied, for reconnect
  shown: number; // how many trailing messages are rendered
};

// How many trailing messages to render before "Show more" is offered.
const PAGE = 40;

// Last-loaded transcript per session id, so reopening or switching back is
// instant while the fresh copy loads behind it.
const transcriptCache = new Map<string, { messages: Message[]; events: ChatEvent[] }>();
// Ids with a load in flight, so hover-prefetch and click don't double-fetch.
const loading = new Set<string>();

const emptySlot = (): Slot => ({
  sid: "",
  messages: [],
  events: [],
  streaming: "",
  activity: "",
  busy: false,
  after: 0,
  shown: PAGE,
});

/* The workspace is the tabs, the open session and the split. A reload keeps
   them: a refresh lands you back on the same conversation in the same pane,
   not on an empty page that reads as "it forgot where I was". Transcripts are
   re-fetched from the DB on mount, so only ids are kept — never message
   bodies, which would go stale the moment the agent answers. */
type ChatState = { tabs: Tab[]; activeTab: string; split: boolean; splitId: string };
const CHAT_KEY = "atlas.chat.v1";

function readChatState(): ChatState {
  const fallback: ChatState = { tabs: [], activeTab: "", split: false, splitId: "" };
  try {
    const raw = sessionStorage.getItem(CHAT_KEY);
    if (!raw) return fallback;
    const s = JSON.parse(raw) as ChatState;
    if (!Array.isArray(s.tabs)) return fallback;
    const tabs = s.tabs.filter((t) => t && (t.kind === "agent" || t.kind === "terminal"));
    return {
      tabs,
      activeTab: tabs.some((t) => t.id === s.activeTab) ? s.activeTab : tabs[0]?.id || "",
      split: !!s.split && !!s.splitId && s.splitId !== s.activeTab,
      splitId: s.splitId || "",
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
  const [tabs, setTabs] = useState<Tab[]>(boot.tabs);
  const [activeTab, setActiveTab] = useState(boot.activeTab);
  const [split, setSplit] = useState(boot.split);
  const [splitId, setSplitId] = useState(boot.splitId);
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

  const termSinks = useRef<Map<string, (d: string) => void>>(new Map());
  const seenNotifications = useRef<Set<string>>(new Set());
  const slotRef = useRef<{ a: Slot; b: Slot }>({
    a: emptySlot(),
    b: emptySlot(),
  });
  slotRef.current = { a: slotA, b: slotB };

  const ask = useCallback(
    (opts: Omit<NonNullable<typeof prompt>, "resolve">) =>
      new Promise<string>((resolve) => setPrompt({ ...opts, resolve })),
    [],
  );

  // All frames for a stream are applied to whichever slot owns it. Nothing is
  // dropped because a session is not one of the two visible panes: the event
  // is folded into that slot's state so switching tabs shows the whole turn.
  const apply = useCallback((f: Frame) => {
    if (f.t === "terminal_output" && f.tid) {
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
      setNotifications((prev) =>
        prev.some((n) => n.id === f.id) ? prev : [f as any, ...prev],
      );
      setUnread((n) => n + 1);
      return;
    }
    if (f.t === "resync") {
      // The hub dropped us behind: refetch the authoritative transcript for
      // every live slot rather than guessing what we missed.
      (["a", "b"] as const).forEach((k) => {
        const cur = slotRef.current[k];
        if (cur.sid) void reload(cur.sid, k);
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
          break; // refetch path handles it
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

  async function reload(sid: string, key: "a" | "b", atSeq?: number) {
    try {
      const r = await api.chatSession(sid);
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

  const loadSessions = useCallback(
    async (agent: string, quiet = false) => {
      if (!agent) return;
      try {
        const r = await api.chatSessions(agent);
        setSessions(
          (r.sessions || []).map((s: Session) => ({
            ...s,
            display: displayOf(s.agent),
          })),
        );
      } catch {
        if (!quiet) setSessions([]);
      }
      // eslint-disable-next-line react-hooks/exhaustive-deps
    },
    [agents],
  );

  useEffect(() => {
    loadSessions(activeAgent);
  }, [activeAgent, loadSessions]);

  /* Keep the workspace across a reload. Ids only — the transcript itself is
     re-fetched, so a stale body can never be shown as if it were current. */
  useEffect(() => {
    try {
      sessionStorage.setItem(
        CHAT_KEY,
        JSON.stringify({ tabs, activeTab, split, splitId } satisfies ChatState),
      );
    } catch {
      /* a blocked store costs persistence, not the session */
    }
  }, [tabs, activeTab, split, splitId]);

  /* A reload restores the tabs but not the panes: reopen whatever was on
     screen, in the right slot, once the session list has arrived. */
  const restored = useRef(false);
  useEffect(() => {
    if (restored.current || !sessions.length) return;
    restored.current = true;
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

  async function loadInto(s: Session, slot: "a" | "b") {
    const set = slot === "a" ? setSlotA : setSlotB;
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
    } catch {
      loading.delete(s.id);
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
          label: s.title || `${s.agent}-${tabSeq++}`,
          status: s.status,
        },
      ];
    });
  }

  /* Clicking a session always targets the left (active) pane. The right pane is
     chosen by the split control, not by whichever row you happen to click. */
  async function selectSession(s: Session) {
    ensureTab(s);
    setActiveTab(s.id);
    await loadInto(s, "a");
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
    setSlotA({ ...emptySlot(), sid: localId, busy: true, activity: "Starting…" });
    setBusy(true);
    try {
      const r = await api.chatNewSession(agent);
      const s: Session = { ...r.session, display: displayOf(agent) };
      setSessions((prev) => [s, ...prev]);
      // Swap the placeholder tab for the real session, keeping its position.
      setTabs((prev) =>
        prev.map((t) =>
          t.id === localId
            ? {
                kind: "agent",
                id: s.id,
                agent: s.agent,
                label: s.title || `${s.agent}-${tabSeq++}`,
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
      setPrompt(null);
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
              label: s.title || `${s.agent}-${tabSeq++}`,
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

  async function newTerminalTab() {
    // No password: signing in is the only gate. A terminal is not a step-up
    // operation, and re-asking for the password on every open was pure friction.
    try {
      const r = await api.chatNewTerminal("", "", "");
      const id = r.id || r.tid;
      if (!id) throw new Error("no terminal id returned");
      const label = `Terminal-${tabSeq++}`;
      setTabs((prev) => [
        ...prev,
        { kind: "terminal", id, agent: "", label, status: "active" },
      ]);
      setActiveTab(id);
    } catch (e: any) {
      toast(`Terminal failed: ${e.message || e}`, "bad");
    }
  }

  function removeTabLocal(id: string) {
    setTabs((prev) => prev.filter((x) => x.id !== id));
    if (split && splitId === id) {
      setSplit(false);
      setSplitId("");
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
    // A terminal is a real PTY, but closing one is not a step-up operation:
    // the session is the proof. No password prompt.
    void (async () => {
      try {
        await api.chatDeleteTerminal(id, "");
        termSinks.current.delete(id);
        removeTabLocal(id);
      } catch (e: any) {
        toast(`Could not close terminal: ${e.message || e}`, "bad");
      }
    })();
  }

  /* Split is two panes over two tabs: the left pane is the tab you are on, the
     right pane is any other agent tab. Both are loaded explicitly — no
     selectSession side effects, no shared slotRef guessing which pane is which.
     That indirection is what made split feel random. */
  async function toggleSplit(id: string) {
    if (split) {
      setSplit(false);
      setSplitId("");
      setSlotB(emptySlot());
      return;
    }
    if (!id) {
      toast("Pick a tab first.", "warn");
      return;
    }
    const left = sessions.find((s) => s.id === id);
    const other = tabs.find((t) => t.kind === "agent" && t.id !== id);
    const right = other ? sessions.find((s) => s.id === other.id) : null;
    if (!left) {
      toast("That tab has no session yet.", "warn");
      return;
    }
    if (!right) {
      toast("Open a second agent tab to split the view.", "warn");
      return;
    }
    setActiveTab(left.id);
    setSplitId(right.id);
    setSplit(true);
    await loadInto(left, "a");
    await loadInto(right, "b");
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
      await api.chatDelete(s.id, "");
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
    if (!s) {
      const available = agents.filter((a) => a.installed);
      return (
        <div className="chat-placeholder">
          <div className="chat-placeholder-ic">
            <MessageSquare size={26} />
          </div>
          {available.length ? (
            <>
              <p>Pick a conversation on the left, or start a new one.</p>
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
              <button className="btn btn-primary" onClick={() => go("harnesses")}>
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

  return (
    <div className={`chat-page ${expanded ? "expanded" : ""}`}>
      <div className="chat-pagehead">
        <div className="chat-pageicon">
          <MessageSquare size={22} />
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
            <Bell size={18} />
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
            title={expanded ? "Restore workspace" : "Expand workspace"}
          >
            <Maximize2 size={15} />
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
        />
        <div className="chat-main">
          <div className="chat-pane">{renderPane("a")}</div>
          {split && (
            <div className="chat-pane chat-pane-2">{renderPane("b")}</div>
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
          onCancel={() => {
            prompt.resolve("");
            setPrompt(null);
          }}
          onSubmit={(v) => {
            prompt.resolve(v);
            setPrompt(null);
          }}
        />
      )}
    </div>
  );
}
