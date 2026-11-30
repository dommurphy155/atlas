import { useEffect, useRef, useState, useCallback } from "react";
import { Bell, MessageSquare, RefreshCw } from "lucide-react";
import { api } from "../../lib/api";
import { PageHead } from "../../components/ui";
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
  const [messages, setMessages] = useState<Message[]>([]);
  const [streaming, setStreaming] = useState("");
  const [notifications, setNotifications] = useState<Notification[]>([]);
  const [unread, setUnread] = useState(0);
  const [notifOpen, setNotifOpen] = useState(false);
  const [busy, setBusy] = useState(false);

  // Per-terminal output sinks registered by mounted TerminalPanes.
  const termSinks = useRef<Map<string, (d: string) => void>>(new Map());
  const activeSessionRef = useRef<string>("");
  const streamBuf = useRef<string>("");
  // Tracks whether the active session is mid-turn, so a ring-buffer snapshot
  // only seeds the stream view while a turn is genuinely running (otherwise a
  // re-subscribe to a finished session would resurrect old output).
  const activeIsBusy = useRef<boolean>(false);

  // --- socket frame handler -------------------------------------------------
  const onFrame = useCallback((f: Frame) => {
    if (f.t === "output" && f.sid === activeSessionRef.current) {
      streamBuf.current += f.delta || "";
      setStreaming(streamBuf.current);
    } else if (f.t === "snapshot" && f.sid === activeSessionRef.current) {
      // recent replay — only seed the stream view mid-turn (reconnect).
      if (activeIsBusy.current && !streamBuf.current) {
        streamBuf.current = f.data || "";
        setStreaming(streamBuf.current);
      }
    } else if (f.t === "status" && f.sid) {
      if (f.sid === activeSessionRef.current) {
        activeIsBusy.current = f.status === "active";
      }
      setSessions((prev) =>
        prev.map((s) => (s.id === f.sid ? { ...s, status: f.status } : s)),
      );
      if (f.sid === activeSessionRef.current && f.status !== "active") {
        // turn finished — fold the streamed text into the message list
        const done = streamBuf.current.trim();
        streamBuf.current = "";
        setStreaming("");
        if (done) {
          setMessages((prev) => [
            ...prev,
            {
              id: `tmp-${Date.now()}`,
              session_id: f.sid,
              role: "assistant",
              content: done,
              ts: Date.now() / 1000,
            },
          ]);
        }
      }
    } else if (f.t === "terminal_output" && f.tid) {
      termSinks.current.get(f.tid)?.(f.data || "");
    } else if (f.t === "terminal_exit" && f.tid) {
      termSinks.current.get(f.tid)?.(`\r\n[process exited: ${f.code}]\r\n`);
    } else if (f.t === "notification") {
      setNotifications((prev) => [f as any, ...prev]);
      setUnread((n) => n + 1);
    }
  }, []);

  const { send, subscribe } = useChatSocket(onFrame);

  // --- initial load ---------------------------------------------------------
  useEffect(() => {
    (async () => {
      try {
        const [a, n] = await Promise.all([
          api.chatAgents(),
          api.chatNotifications(),
        ]);
        setAgents(a.agents || []);
        setNotifications(n.notifications || []);
        setUnread(n.unread || 0);
        if (a.agents?.length) setActiveAgent(a.agents[0].name);
      } catch {
        /* not logged in / offline */
      }
    })();
  }, []);

  const loadSessions = useCallback(async (agent: string) => {
    if (!agent) return;
    try {
      const r = await api.chatSessions(agent);
      setSessions(r.sessions || []);
    } catch {
      setSessions([]);
    }
  }, []);

  useEffect(() => {
    loadSessions(activeAgent);
  }, [activeAgent, loadSessions]);

  // --- helpers --------------------------------------------------------------
  function openAgentTab(s: Session) {
    const existing = tabs.find((t) => t.kind === "agent" && t.id === s.id);
    if (!existing) {
      setTabs((prev) => [
        ...prev,
        {
          kind: "agent",
          id: s.id,
          agent: s.agent,
          label: `${s.agent}-${tabSeq++}`,
        },
      ]);
    }
    setActiveTab(s.id);
  }

  async function selectSession(s: Session) {
    activeSessionRef.current = s.id;
    streamBuf.current = "";
    activeIsBusy.current = s.status === "active";
    setStreaming("");
    openAgentTab(s);
    try {
      const r = await api.chatSession(s.id);
      setMessages(r.messages || []);
    } catch {
      setMessages([]);
    }
    subscribe(s.id);
  }

  async function newSession() {
    if (!activeAgent) return;
    setBusy(true);
    try {
      const r = await api.chatNewSession(activeAgent);
      const s: Session = r.session;
      setSessions((prev) => [s, ...prev]);
      await selectSession(s);
    } catch (e) {
      alert(`Could not create session: ${e}`);
    } finally {
      setBusy(false);
    }
  }

  async function sendMessage(text: string) {
    const sid = activeSessionRef.current;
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
    activeIsBusy.current = true;
    setStreaming("");
    try {
      await api.chatSend(sid, text);
    } catch (e) {
      alert(`Send failed: ${e}`);
    }
  }

  async function newTerminalTab() {
    let password = "";
    try {
      // terminals require password re-auth (security gate)
      password =
        window.prompt("Confirm your dashboard password to open a terminal:") ||
        "";
      if (!password) return;
      const r = await api.chatNewTerminal("", "", password);
      setTabs((prev) => [
        ...prev,
        { kind: "terminal", id: r.id, agent: "", label: `term-${tabSeq++}` },
      ]);
      setActiveTab(r.id);
    } catch (e) {
      alert(`Terminal failed: ${e}`);
    }
  }

  function closeTab(id: string) {
    const t = tabs.find((x) => x.id === id);
    setTabs((prev) => prev.filter((x) => x.id !== id));
    if (t?.kind === "terminal") {
      const pw = window.prompt("Confirm password to close terminal:") || "";
      api.chatDeleteTerminal(id, pw).catch(() => {});
    }
    if (activeTab === id) setActiveTab("");
  }

  async function renameSession(s: Session) {
    const title = window.prompt("Rename session:", s.title);
    if (!title) return;
    await api.chatRename(s.id, title).catch(() => {});
    setSessions((prev) =>
      prev.map((x) => (x.id === s.id ? { ...x, title } : x)),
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
    else loadSessions(agent).then(() => {});
  }

  const registerOutput = useCallback((tid: string, fn: (d: string) => void) => {
    termSinks.current.set(tid, fn);
    return () => termSinks.current.delete(tid);
  }, []);

  const activeSession = sessions.find((s) => s.id === activeTab);
  const activeTabObj = tabs.find((t) => t.id === activeTab);

  return (
    <div className="chat-page">
      <PageHead
        title="Chat"
        sub="Chat with your AI agents — Claude Code, Codex, Hermes and more, all in one place."
        actions={
          <div className="chat-top-actions">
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
                else setUnread(0);
                const n = await api.chatNotifications().catch(() => null);
                if (n) setNotifications(n.notifications || []);
              }}
              onOpenSession={openFromNotification}
            />
          </div>
        }
      />

      <AgentPicker
        agents={agents}
        active={activeAgent}
        onSelect={setActiveAgent}
      />

      <TabBar
        tabs={tabs}
        activeId={activeTab}
        onActivate={(id) => {
          setActiveTab(id);
          const t = tabs.find((x) => x.id === id);
          if (t?.kind === "agent") {
            activeSessionRef.current = id;
            subscribe(id);
            api
              .chatSession(id)
              .then((r) => setMessages(r.messages || []))
              .catch(() => {});
          }
        }}
        onClose={closeTab}
        onNewTab={newTerminalTab}
      />

      <div className="chat-body">
        <SessionSidebar
          sessions={sessions}
          activeId={activeSessionRef.current}
          onSelect={selectSession}
          onNew={newSession}
          onRename={renameSession}
          onDelete={deleteSession}
        />

        <div className="chat-main">
          {!activeTabObj && (
            <div className="chat-placeholder">
              <MessageSquare size={40} />
              <p>Select a session or open a terminal to begin.</p>
              <button
                className="btn btn-primary"
                onClick={newSession}
                disabled={busy || !activeAgent}
              >
                + New Session
              </button>
            </div>
          )}

          {activeTabObj?.kind === "agent" && activeSession && (
            <Conversation
              session={activeSession}
              messages={messages}
              streaming={streaming}
              onSend={sendMessage}
              onCancel={() => api.chatCancel(activeSession.id).catch(() => {})}
            />
          )}

          {activeTabObj?.kind === "terminal" && (
            <div className="chat-conv">
              <div className="chat-conv-head">
                <RefreshCw size={14} />
                <span className="chat-conv-title">Terminal</span>
              </div>
              <TerminalPane
                key={activeTabObj.id}
                tid={activeTabObj.id}
                send={send}
                subscribe={subscribe}
                registerOutput={registerOutput}
              />
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
