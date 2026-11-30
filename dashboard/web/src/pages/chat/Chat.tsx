import { useEffect, useRef, useState, useCallback } from "react";
import { Bell, MessageSquare, Maximize2 } from "lucide-react";
import { api } from "../../lib/api";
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

export default function Chat({ go }: { go: (p: string) => void }) {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [activeAgent, setActiveAgent] = useState("");
  const [sessions, setSessions] = useState<Session[]>([]);
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [activeTab, setActiveTab] = useState("");
  const [split, setSplit] = useState(false);
  const [splitId, setSplitId] = useState("");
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
    confirm?: string;
    resolve: (v: string) => void;
  } | null>(null);

  const termSinks = useRef<Map<string, (d: string) => void>>(new Map());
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
      // A replayed frame must not inflate the unread count.
      let isNew = false;
      setNotifications((prev) => {
        if (prev.some((n) => n.id === f.id)) return prev;
        isNew = true;
        return [f as any, ...prev];
      });
      if (isNew) setUnread((n) => n + 1);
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

  const { send, subscribe } = useChatSocket(apply);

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
        setAgents(a.agents || []);
        if (a.agents?.length) setActiveAgent(a.agents[0].name);
      } catch (e) {
        console.error("chat agents load failed", e);
      }
    })();
    (async () => {
      try {
        const n = await api.chatNotifications();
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
    async (agent: string) => {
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
        setSessions([]);
      }
      // eslint-disable-next-line react-hooks/exhaustive-deps
    },
    [agents],
  );

  useEffect(() => {
    loadSessions(activeAgent);
  }, [activeAgent, loadSessions]);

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
    const r = await api.chatSession(s.id, s.history ? s.agent : "");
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
    // Paint the cached transcript immediately, then refresh in place.
    const cached = transcriptCache.get(s.id);
    set({
      ...emptySlot(),
      sid: s.id,
      busy: s.status === "active",
      messages: cached?.messages ?? [],
      events: cached?.events ?? [],
    });
    subscribe(s.id, 0);
    if (cached) prefetch(s);
    else loading.add(s.id);
    try {
      const data = cached ? await fetchTranscript(s) : await (async () => {
        const d = await fetchTranscript(s);
        return d;
      })();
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

  async function selectSession(s: Session) {
    if (split && slotRef.current.b.sid && s.id !== slotRef.current.b.sid) {
      await loadInto(s, "b");
      setSplitId(s.id);
      return;
    }
    ensureTab(s);
    setActiveTab(s.id);
    await loadInto(s, "a");
  }

  async function newSession(agentOverride?: string) {
    const agent = agentOverride || activeAgent;
    if (!agent) return;
    setBusy(true);
    try {
      const r = await api.chatNewSession(agent);
      const s: Session = { ...r.session, display: displayOf(agent) };
      setSessions((prev) => [s, ...prev]);
      ensureTab(s);
      setActiveTab(s.id);
      await loadInto(s, "a");
    } catch (e: any) {
      setPrompt(null);
      alert(`Could not create session: ${e.message || e}`);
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
    try {
      const r = await api.chatSend(sid, text);
      if (r?.adopted && r.session_id && r.session_id !== sid) {
        // The backend adopted this history row; follow it to the owned id.
        const s = sessions.find((x) => x.id === r.session_id);
        if (s) {
          ensureTab(s);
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
      alert(`Send failed: ${e.message || e}`);
    }
  }

  async function newTerminalTab() {
    const password = await ask({
      title: "Open a terminal",
      label: "Confirm with your dashboard password",
      secret: true,
      confirm: "Open terminal",
    });
    if (!password) return;
    try {
      const r = await api.chatNewTerminal("", "", password);
      const id = r.id || r.tid;
      if (!id) throw new Error("no terminal id returned");
      const label = `Terminal-${tabSeq++}`;
      setTabs((prev) => [
        ...prev,
        { kind: "terminal", id, agent: "", label, status: "active" },
      ]);
      setActiveTab(id);
    } catch (e: any) {
      alert(`Terminal failed: ${e.message || e}`);
    }
  }

  function closeTab(id: string) {
    const t = tabs.find((x) => x.id === id);
    setTabs((prev) => prev.filter((x) => x.id !== id));
    if (split && splitId === id) {
      setSplit(false);
      setSplitId("");
    }
    if (t?.kind === "terminal") {
      termSinks.current.delete(id);
      void (async () => {
        const pw = await ask({
          title: "Close terminal",
          label: "Confirm with your dashboard password",
          secret: true,
          confirm: "Close terminal",
        });
        try {
          await api.chatDeleteTerminal(id, pw);
        } catch {
          /* already gone */
        }
      })();
    }
    if (activeTab === id) setActiveTab("");
  }

  async function toggleSplit(id: string) {
    if (split) {
      setSplit(false);
      setSplitId("");
      return;
    }
    const other = tabs.find((t) => t.kind === "agent" && t.id !== id);
    const target = sessions.find((s) => s.id === id);
    const left = other ? sessions.find((s) => s.id === other.id) : null;
    if (!other || !target || !left) {
      alert("Open a second agent tab to split.");
      return;
    }
    setSplit(true);
    setSplitId(id);
    // Await the left pane: it mutates the same slotRef the right pane reads.
    await selectSession(left);
    setActiveTab(left.id);
    await loadInto(target, "b");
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
    const pw = await ask({
      title: "Delete session",
      label: "Confirm with your dashboard password",
      secret: true,
      confirm: "Delete",
    });
    try {
      await api.chatDelete(s.id, pw);
      setSessions((prev) => prev.filter((x) => x.id !== s.id));
      setTabs((prev) => prev.filter((x) => x.id !== s.id));
    } catch (e: any) {
      alert(`Delete failed: ${e.message || e}`);
    }
  }

  function openFromNotification(agent: string, sessionId: string) {
    setActiveAgent(agent);
    const s = sessions.find((x) => x.id === sessionId);
    if (s) selectSession(s);
    else loadSessions(agent);
  }

  const registerOutput = useCallback((tid: string, fn: (d: string) => void) => {
    termSinks.current.set(tid, fn);
    return () => {
      termSinks.current.delete(tid);
    };
  }, []);

  const activeSession =
    sessions.find(
      (s) => s.id === (split && splitId ? slotRef.current.a.sid : activeTab),
    ) || null;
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
            registerOutput={registerOutput}
          />
        </div>
      );
    }
    if (!s) {
      return (
        <div className="chat-placeholder">
          <MessageSquare size={38} />
          <p>Select a session or open a terminal to begin.</p>
          <button
            className="btn btn-primary"
            onClick={() => newSession()}
            disabled={busy || !activeAgent}
          >
            + New Session
          </button>
        </div>
      );
    }
    return (
      <Conversation
        session={{ ...s, status: data.busy ? "active" : s.status }}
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
        onOpenTab={() => {
          ensureTab(s);
          setActiveTab(s.id);
        }}
        onMenu={async () => {
          const action = await ask({
            title: `Session: ${s.title}`,
            placeholder: "rename / delete / cancel",
            confirm: "Apply",
          });
          if (action === "rename") renameSession(s);
          else if (action === "delete") deleteSession(s);
          else if (action === "cancel") api.chatCancel(s.id).catch(() => {});
        }}
        onQuickTerminal={newTerminalTab}
        onSwitchAgent={async () => {
          const others = agents
            .filter((a) => a.name !== s.agent)
            .map((a) => a.name);
          const pick = await ask({
            title: `Switch to agent (${others.join(" / ")})`,
            confirm: "Switch",
          });
          if (pick && others.includes(pick)) newSession(pick);
        }}
        onViewSessions={() => setQuery("")}
        onCheckStatus={() =>
          alert(
            `Agent: ${s.agent}\nSession: ${s.id}\nStatus: ${s.status}\nModel: ${s.model || "default"}`,
          )
        }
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
            Chat with your AI agents — Claude Code, Codex, Hermes and more, all
            in one place.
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
            onViewAll={() => {
              setNotifOpen(false);
              setQuery("");
            }}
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
        onExpand={() => setExpanded((v) => !v)}
      />

      <div className={`chat-body ${split ? "is-split" : ""}`}>
        <SessionSidebar
          sessions={sessions}
          activeId={slotRef.current.a.sid}
          query={query}
          onQuery={setQuery}
          onSelect={selectSession}
          onPrefetch={prefetch}
          onNew={() => newSession()}
          onRename={renameSession}
          onDelete={deleteSession}
          onViewAll={() => setQuery("")}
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
