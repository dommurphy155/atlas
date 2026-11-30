import { useEffect, useRef, useState, useCallback } from "react";
import { Bell, MessageSquare, Maximize2 } from "lucide-react";
import { api } from "../../lib/api";
import AgentPicker from "./AgentPicker";
import TabBar from "./TabBar";
import SessionSidebar from "./SessionSidebar";
import Conversation from "./Conversation";
import TerminalPane from "./TerminalPane";
import NotificationCentre from "./NotificationCentre";
import { useChatSocket, Frame } from "./useChatSocket";
import { Agent, Session, Message, Notification, Tab } from "./types";

let tabSeq = 1;

export default function Chat({ go }: { go: (p: string) => void }) {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [activeAgent, setActiveAgent] = useState("");
  const [sessions, setSessions] = useState<Session[]>([]);
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [activeTab, setActiveTab] = useState("");
  const [split, setSplit] = useState(false);
  const [splitId, setSplitId] = useState("");
  const [expanded, setExpanded] = useState(false);
  const [messages, setMessages] = useState<Message[]>([]);
  const [messages2, setMessages2] = useState<Message[]>([]);
  const [streaming, setStreaming] = useState("");
  const [streaming2, setStreaming2] = useState("");
  const [activity, setActivity] = useState("");
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [unread, setUnread] = useState(0);
  const [notifOpen, setNotifOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);

  const termSinks = useRef<Map<string, (d: string) => void>>(new Map());
  const activeRef = useRef<string>("");
  const active2Ref = useRef<string>("");
  const streamBuf = useRef<string>("");
  const streamBuf2 = useRef<string>("");
  const busyRef = useRef(false);
  const busy2Ref = useRef(false);

  const onFrame = useCallback((f: Frame) => {
    if (f.t === "output") {
      if (f.sid === activeRef.current) {
        streamBuf.current += f.delta || "";
        setStreaming(streamBuf.current);
      } else if (f.sid === active2Ref.current) {
        streamBuf2.current += f.delta || "";
        setStreaming2(streamBuf2.current);
      }
    } else if (f.t === "snapshot") {
      if (
        f.sid === activeRef.current &&
        busyRef.current &&
        !streamBuf.current
      ) {
        streamBuf.current = f.data || "";
        setStreaming(streamBuf.current);
      } else if (
        f.sid === active2Ref.current &&
        busy2Ref.current &&
        !streamBuf2.current
      ) {
        streamBuf2.current = f.data || "";
        setStreaming2(streamBuf2.current);
      }
    } else if (f.t === "status" && f.sid) {
      const isA = f.sid === activeRef.current;
      const isB = f.sid === active2Ref.current;
      if (isA) busyRef.current = f.status === "active";
      if (isB) busy2Ref.current = f.status === "active";
      setSessions((prev) =>
        prev.map((s) => (s.id === f.sid ? { ...s, status: f.status } : s)),
      );
      setTabs((prev) =>
        prev.map((t) => (t.id === f.sid ? { ...t, status: f.status } : t)),
      );
      if (f.status !== "active") {
        if (isA) {
          streamBuf.current = "";
          setStreaming("");
          setActivity("");
        }
        if (isB) {
          streamBuf2.current = "";
          setStreaming2("");
        }
        // The server persists the assistant message and the turn is done.
        // Re-fetch the authoritative transcript for the affected slot instead
        // of fabricating a temp message from the stream buffer — that buffer
        // is also replayed as snapshots and would otherwise duplicate output.
        const sid = f.sid;
        api
          .chatSession(sid)
          .then((r) => {
            const msgs = (r.messages || []) as Message[];
            if (sid === activeRef.current) setMessages(msgs);
            else if (sid === active2Ref.current) setMessages2(msgs);
          })
          .catch(() => {});
      }
    } else if (f.t === "terminal_output" && f.tid) {
      termSinks.current.get(f.tid)?.(f.data || "");
    } else if (f.t === "terminal_exit" && f.tid) {
      termSinks.current.get(f.tid)?.(`\r\n[process exited: ${f.code}]\r\n`);
    } else if (f.t === "notification") {
      setNotifications((prev) => [f as any, ...prev]);
      setUnread((n) => n + 1);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const { send, subscribe } = useChatSocket(onFrame);

  useEffect(() => {
    // Load agents first and independently — a notifications hiccup must never
    // blank the agent picker.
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

  async function loadInto(s: Session, slot: 1 | 2) {
    const ref = slot === 1 ? activeRef : active2Ref;
    const buf = slot === 1 ? streamBuf : streamBuf2;
    const busyRefCur = slot === 1 ? busyRef : busy2Ref;
    ref.current = s.id;
    buf.current = "";
    busyRefCur.current = s.status === "active";
    if (slot === 1) {
      setStreaming("");
      setActivity("");
    } else setStreaming2("");
    try {
      // Discovered (read-only history) sessions need ?agent= so the backend
      // reads the harness transcript; owned sessions ignore it.
      const r = await api.chatSession(s.id, s.agent);
      const raw = (r.messages || []) as any[];
      const msgs: Message[] = raw.map((m, i) => ({
        id: m.id || `h-${s.id}-${i}`,
        session_id: s.id,
        role: m.role,
        content: m.content ?? "",
        ts:
          typeof m.ts === "number"
            ? m.ts
            : m.ts
              ? Date.parse(String(m.ts)) / 1000
              : 0,
      }));
      if (slot === 1) setMessages(msgs);
      else setMessages2(msgs);
    } catch {
      if (slot === 1) setMessages([]);
      else setMessages2([]);
    }
    subscribe(s.id);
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
          label: `${s.agent}-${tabSeq++}`,
          status: s.status,
        },
      ];
    });
  }

  async function selectSession(s: Session) {
    if (split && active2Ref.current && s.id !== active2Ref.current) {
      await loadInto(s, 2);
      setSplitId(s.id);
      return;
    }
    activeRef.current = s.id;
    ensureTab(s);
    setActiveTab(s.id);
    await loadInto(s, 1);
  }

  async function newSession(agentOverride?: string) {
    const agent = agentOverride || activeAgent;
    if (!agent) return;
    setBusy(true);
    try {
      const r = await api.chatNewSession(agent);
      const s: Session = { ...r.session, display: displayOf(agent) };
      setSessions((prev) => [s, ...prev]);
      activeRef.current = s.id;
      ensureTab(s);
      setActiveTab(s.id);
      await loadInto(s, 1);
    } catch (e) {
      alert(`Could not create session: ${e}`);
    } finally {
      setBusy(false);
    }
  }

  async function sendMessage(text: string) {
    const sid = activeRef.current;
    if (!sid) return;
    setMessages((prev) => [
      ...prev,
      {
        id: `u-${Date.now()}`,
        session_id: sid,
        role: "user",
        content: text,
        ts: Date.now() / 1000,
      },
    ]);
    streamBuf.current = "";
    busyRef.current = true;
    setStreaming("");
    setActivity("Thinking…");
    try {
      await api.chatSend(sid, text);
    } catch (e) {
      alert(`Send failed: ${e}`);
    }
  }

  async function newTerminalTab() {
    const password =
      window.prompt("Confirm your dashboard password to open a terminal:") ||
      "";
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
    } catch (e) {
      alert(`Terminal failed: ${e}`);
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
      const pw = window.prompt("Confirm password to close terminal:") || "";
      api.chatDeleteTerminal(id, pw).catch(() => {});
    }
    if (activeTab === id) setActiveTab("");
  }

  function toggleSplit(id: string) {
    if (split) {
      setSplit(false);
      setSplitId("");
      return;
    }
    // The double-clicked tab goes to the right pane, the first remaining agent
    // tab to the left — both actually load and subscribe, or the right pane
    // renders an empty, dead conversation.
    const other = tabs.find((t) => t.kind === "agent" && t.id !== id);
    const target = sessions.find((s) => s.id === id);
    const left = other ? sessions.find((s) => s.id === other.id) : null;
    if (!other || !target || !left) {
      alert("Open a second agent tab to split.");
      return;
    }
    setSplit(true);
    setSplitId(id);
    selectSession(left);
    setActiveTab(left.id);
    loadInto(target, 2);
  }

  async function renameSession(s: Session) {
    const title = window.prompt("Rename session:", s.title);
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
    const pw = window.prompt("Confirm password to delete session:") || "";
    try {
      await api.chatDelete(s.id, pw);
      setSessions((prev) => prev.filter((x) => x.id !== s.id));
      setTabs((prev) => prev.filter((x) => x.id !== s.id));
    } catch (e) {
      alert(`Delete failed: ${e}`);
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
      (s) => s.id === (split && splitId ? activeRef.current : activeTab),
    ) || null;
  const tabObj = tabs.find((t) => t.id === activeTab);
  const splitSession = split ? sessions.find((s) => s.id === splitId) : null;
  const splitTab = split ? tabs.find((t) => t.id === splitId) : null;

  function renderPane(slot: 1 | 2) {
    const s = slot === 1 ? activeSession : splitSession;
    const t = slot === 1 ? tabObj : splitTab;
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
        session={s}
        messages={slot === 1 ? messages : messages2}
        streaming={slot === 1 ? streaming : streaming2}
        activity={slot === 1 ? activity : ""}
        onSend={
          slot === 1
            ? sendMessage
            : (txt) => {
                const sid = active2Ref.current;
                if (!sid) return;
                setMessages2((prev) => [
                  ...prev,
                  {
                    id: `u2-${Date.now()}`,
                    session_id: sid,
                    role: "user",
                    content: txt,
                    ts: Date.now() / 1000,
                  },
                ]);
                streamBuf2.current = "";
                busy2Ref.current = true;
                setStreaming2("");
                api.chatSend(sid, txt).catch((e) => alert(`Send failed: ${e}`));
              }
        }
        onCancel={() => api.chatCancel(s.id).catch(() => {})}
        onOpenTab={() => {
          ensureTab(s);
          setActiveTab(s.id);
        }}
        onMenu={() => {
          const action = window.prompt(
            `Session: ${s.title}\nType: rename / delete / cancel`,
          );
          if (action === "rename") renameSession(s);
          else if (action === "delete") deleteSession(s);
          else if (action === "cancel") api.chatCancel(s.id).catch(() => {});
        }}
        onQuickTerminal={newTerminalTab}
        onSwitchAgent={() => {
          const others = agents
            .filter((a) => a.name !== s.agent)
            .map((a) => a.name);
          const pick = window.prompt(
            `Switch to agent (${others.join(" / ")}):`,
          );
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
              alert(
                "Notification history is shown in the panel; full history view is on the roadmap.",
              );
            }}
          />
          <button
            className="chat-ctl"
            onClick={() => setExpanded((v) => !v)}
            title="Expand workspace"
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
            if (s) {
              activeRef.current = id;
              loadInto(s, 1);
            }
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
          activeId={activeRef.current}
          query={query}
          onQuery={setQuery}
          onSelect={selectSession}
          onNew={() => newSession()}
          onRename={renameSession}
          onDelete={deleteSession}
          onViewAll={() => setQuery("")}
        />
        <div className="chat-main">
          <div className="chat-pane">{renderPane(1)}</div>
          {split && (
            <div className="chat-pane chat-pane-2">{renderPane(2)}</div>
          )}
        </div>
      </div>
    </div>
  );
}
