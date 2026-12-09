import { MessageSquare } from "lucide-react";
import Conversation from "./Conversation";
import TerminalPane from "./TerminalPane";
import type { Agent, Session, Tab } from "./types";
import type { Slot } from "./slotState";

export type PaneViewProps = {
  slot: "a" | "b";
  session: Session | null;
  tab: Tab | undefined;
  data: Slot;
  paneError?: string;
  agents: Agent[];
  busy: boolean;
  activeAgent: string;
  send: (f: Record<string, unknown>) => void;
  subscribe: (sid: string, after?: number) => void;
  unsubscribe: (sid: string) => void;
  registerOutput: (tid: string, fn: (d: string) => void) => () => void;
  onRetry: () => void;
  onShowMore: () => void;
  onSend: (text: string) => void;
  onCancel: () => void;
  onRename: () => void;
  onDelete: () => void;
  onSwitchAgent: (name: string) => void;
  onQuickTerminal: () => void;
  onNewSession: () => void;
  onGoHarnesses: () => void;
};

export default function PaneView(p: PaneViewProps) {
  const s = p.session;
  const t = p.tab;
  const data = p.data;
  if (t?.kind === "terminal") {
    return (
      <div className="chat-conv chat-term-pane">
        <div className="chat-conv-head">
          <span className="chat-conv-title">{t.label}</span>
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
          <MessageSquare size={26} strokeWidth={1.5} />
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
          <MessageSquare size={26} strokeWidth={1.5} />
        </div>
        {available.length ? (
          <>
            <p>Pick a conversation, or start a new one.</p>
            <button className="btn btn-primary" onClick={p.onNewSession} disabled={p.busy || !p.activeAgent}>
              New session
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
      session={{ ...s, status: data.busy ? "active" : s.status }}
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
    />
  );
}
