import { MessageSquare } from "lucide-react";
import Conversation from "./Conversation";
import TerminalPane from "./TerminalPane";
import type { Agent, PermissionMode, Session, Tab } from "./types";
import type { Slot } from "./slotState";

export type PaneViewProps = {
  slot: "a" | "b";
  session: Session | null;
  tab: Tab | undefined;
  data: Slot;
  paneError?: string;
  agents: Agent[];
  activeAgent: string;
  send: (f: Record<string, unknown>) => void;
  subscribe: (sid: string, after?: number) => void;
  unsubscribe: (sid: string) => void;
  registerOutput: (tid: string, fn: (d: string) => void) => () => void;
  onRetry: () => void;
  onShowMore: () => void;
  onSend: (text: string,
           attachments: import("./attachments").Attachment[]) => void;
  onCancel: () => void;
  onRename: () => void;
  onDelete: () => void;
  onSwitchAgent: (name: string) => void;
  onQuickTerminal: () => void;
  /** Current folder of the chat this terminal was opened from. */
  chatCwd?: string;
  onPermissionChange: (mode: PermissionMode) => void;
  onFolderChange: (path: string) => void;
  onEditMessage: (mid: string, text: string) => Promise<void>;
  onRetryMessage: (mid: string) => Promise<void>;
  onNewSession: () => void;
  onGoHarnesses: () => void;
  user?: string;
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
        <TerminalPane
          key={t.id}
          tid={t.id}
          send={p.send}
          subscribe={p.subscribe}
          unsubscribe={p.unsubscribe}
          registerOutput={p.registerOutput}
        />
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
    return (
      <div className="chat-placeholder">
        <div className="chat-placeholder-ic">
          <MessageSquare size={26} strokeWidth={1.75} />
        </div>
        {available.length ? (
          <>
            <p>Opening a new chat…</p>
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
      key={s.id}
      session={{ ...s, status: data.busy
        && s.status !== "done" && s.status !== "failed"
        ? "active" : s.status }}
      agents={p.agents}
      messages={data.messages}
      events={data.events}
      streaming={data.streaming}
      activity={data.activity}
      shown={data.shown}
      onShowMore={p.onShowMore}
      onSend={p.onSend}
      onCancel={p.onCancel}
      onRename={p.onRename}
      onDelete={p.onDelete}
      onSwitchAgent={p.onSwitchAgent}
      onQuickTerminal={p.onQuickTerminal}
      onPermissionChange={p.onPermissionChange}
      onFolderChange={p.onFolderChange}
      onEditMessage={p.onEditMessage}
      onRetryMessage={p.onRetryMessage}
      user={p.user}
    />
  );
}
