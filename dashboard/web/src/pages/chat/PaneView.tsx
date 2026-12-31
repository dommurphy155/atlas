import { Suspense } from "react";
import { safeLazy } from "../../lib/chunkReload";
import { MessageSquare } from "lucide-react";
import Conversation from "./Conversation";
/* xterm only loads when a terminal tab is actually opened. */
const TerminalPane = safeLazy(() => import("./TerminalPane"));
import type { Agent, PermissionMode, Session, Tab } from "./types";
import type { PaneKey, Slot } from "./slotState";

export type PaneViewProps = {
  /* Stable across draft->real id swaps (see Chat identityFor). */
  conversationKey?: string;
  slot: PaneKey;
  session: Session | null;
  tab: Tab | undefined;
  data: Slot;
  paneError?: string;
  agents: Agent[];
  activeAgent: string;
  send: (f: Record<string, unknown>) => void;
  subscribe: (sid: string, after?: number, reset?: boolean) => void;
  unsubscribe: (sid: string) => void;
  registerOutput: (tid: string, fn: (d: string, meta?: { seq?: number; offset?: number; snapshot?: boolean }) => void) => () => void;
  onRetry: () => void;
  onShowMore: () => void;
  onSend: (text: string,
           attachments: import("./attachments").Attachment[],
           lane?: "" | "voice" | "planner") => void;
  onCancel: () => void;
  onRename: () => void;
  onDelete: () => void;
  onSwitchAgent: (name: string) => void;
  onQuickTerminal: () => void;
  /** Current folder of the chat this terminal was opened from. */
  chatCwd?: string;
  onPermissionChange: (mode: PermissionMode) => void;
  onModelChange: (model: string) => void;
  onFolderChange: (path: string) => void;
  onEditMessage: (mid: string, text: string) => Promise<void>;
  onRetryMessage: (mid: string) => Promise<void>;
  onNewSession: () => void;
  onGoHarnesses: () => void;
  user?: string;
  /** Agents/sessions still loading: skeleton, never "no agents". */
  loading?: boolean;
  proxyDown?: boolean;
  agentsError?: string;
  onRetryAgents?: () => void;
  onShortcuts?: () => void;
  onSelectSession?: (s: Session) => void;
};

export default function PaneView(p: PaneViewProps) {
  const s = p.session;
  const t = p.tab;
  const data = p.data;
  if (t?.kind === "terminal") {
    // Folder-change policy: an existing terminal NEVER moves on its own
    // (injecting `cd` could corrupt a running command or half-typed
    // line). It stays put, says so, and offers an explicit cd button.
    // New terminals open in the chat's current folder.
    const moved = !!p.chatCwd && !!t.cwd && p.chatCwd !== t.cwd;
    const cdToChat = () => {
      if (!p.chatCwd) return;
      const quoted = `'${p.chatCwd.replace(/'/g, `'\\''`)}'`;
      p.send({ t: "terminal_input", tid: t.id, data: `cd -- ${quoted}\r` });
    };
    return (
      <div className="chat-conv chat-term-pane">
        <div className="chat-conv-head chat-term-head">
          <span className="chat-conv-title">{t.label}</span>
          {t.cwd ? (
            <span className="chat-term-cwd mono" title={t.cwd}>{t.cwd}</span>
          ) : (
            <span className="chat-term-cwd">folder unknown</span>
          )}
          <span className="chat-term-escape" title="Keyboard: leave the terminal">
            <kbd>Ctrl+]</kbd> leave · <kbd>Ctrl+K</kbd> palette
          </span>
          {moved && (
            <span className="chat-term-moved" role="status">
              Chat folder is now <span className="mono">{p.chatCwd}</span> —
              this terminal stayed put; new terminals open there.
              <button type="button" className="chat-link" onClick={cdToChat}>
                cd to chat folder
              </button>
            </span>
          )}
        </div>
        <Suspense fallback={<div className="skeleton" style={{ height: 300 }} aria-busy="true" />}>
        <TerminalPane
          key={t.id}
          tid={t.id}
          send={p.send}
          subscribe={p.subscribe}
          unsubscribe={p.unsubscribe}
          registerOutput={p.registerOutput}
        />
        </Suspense>
      </div>
    );
  }
  if (p.paneError) {
    return (
      <div className="chat-placeholder" role="alert">
        <div className="chat-placeholder-ic">
          <MessageSquare size={26} strokeWidth={1.75} />
        </div>
        <p>{p.paneError}</p>
        <button className="btn" onClick={p.onRetry}>
          Retry
        </button>
      </div>
    );
  }
  if (!s) {
    const available = p.agents.filter((a) => a.installed);
    // Loading is a skeleton, not a verdict (swarm3): agents=[] before
    // the first fetch flashed "No agents are installed yet", then
    // "Opening a new chat…" with no composer for seconds.
    if (p.loading) {
      return (
        <div className="chat-placeholder" aria-busy="true" aria-label="Loading chat">
          <div className="skeleton" style={{ width: 220, height: 22 }} />
          <div className="skeleton" style={{ width: 320, maxWidth: "80%", height: 14 }} />
          <div className="skeleton" style={{ width: "min(560px, 90%)", height: 72 }} />
        </div>
      );
    }
    if (p.agentsError && !available.length) {
      return (
        <div className="chat-placeholder" role="alert">
          <div className="chat-placeholder-ic"><MessageSquare size={26} strokeWidth={1.75} /></div>
          <p>Couldn’t load agents — the dashboard API didn’t answer ({p.agentsError}). This doesn’t mean no agents are installed.</p>
          <button className="btn btn-primary" onClick={p.onRetryAgents}>Retry</button>
        </div>
      );
    }
    return (
      <div className="chat-placeholder">
        <div className="chat-placeholder-ic">
          <MessageSquare size={26} strokeWidth={1.75} />
        </div>
        {available.length ? (
          <>
            <p>That chat could not be opened — it may belong to another agent or have been deleted.</p>
            <button className="btn btn-primary" onClick={p.onNewSession} disabled={!p.activeAgent}>
              New chat
            </button>
          </>
        ) : (
          <>
            <p>No agents are installed yet. Connect one to start chatting.</p>
            <button className="btn btn-primary" onClick={p.onGoHarnesses}>
              Set up an integration
            </button>
          </>
        )}
      </div>
    );
  }
  return (
    <Conversation
      key={p.conversationKey || s.id}
      session={{ ...s, status: data.busy
        // Slot is the authority on busy, both ways: a stale list row
        // still saying done/failed from the PREVIOUS turn must not
        // hide Thinking…/tool stream mid-turn (it vanished blank),
        // and a stale "active" row (lost status frame) must not keep
        // it spinning after the reply landed and the slot went idle.
        ? "active"
        : s.status === "active" ? "done" : s.status }}
      agents={p.agents}
      messages={data.messages}
      events={data.events}
      streaming={data.streaming}
      thinking={data.thinking}
      activity={data.activity}
      queued={data.queued}
      shown={data.shown}
      onShowMore={p.onShowMore}
      onSend={p.onSend}
      onCancel={p.onCancel}
      onRename={p.onRename}
      onDelete={p.onDelete}
      onSwitchAgent={p.onSwitchAgent}
      onQuickTerminal={p.onQuickTerminal}
      onPermissionChange={p.onPermissionChange}
      onModelChange={p.onModelChange}
      onFolderChange={p.onFolderChange}
      onEditMessage={p.onEditMessage}
      onRetryMessage={p.onRetryMessage}
      user={p.user}
      proxyDown={p.proxyDown}
      onShortcuts={p.onShortcuts}
      onSelectSession={p.onSelectSession}
    />
  );
}
