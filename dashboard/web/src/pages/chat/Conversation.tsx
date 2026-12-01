import { memo, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  MoreHorizontal,
  Send,
  SquareTerminal,
  ArrowLeftRight,
} from "lucide-react";
import { Agent, Message, Session, ChatEvent, statusColor, statusLabel } from "./types";
import AgentIcon from "./AgentIcon";
import ActivityRow from "./ActivityRow";
import Menu from "./Menu";

// Minimal, safe markdown-ish renderer: splits fenced code blocks out and
// renders prose as pre-wrapped text. No HTML injection — everything is React
// text nodes, so strict CSP is preserved and agent output can't XSS.
function Rendered({ text }: { text: string }) {
  const blocks = text.split(/```/);
  return (
    <>
      {blocks.map((b, i) => {
        if (i % 2 === 1) {
          // code block (strip a leading language line)
          const nl = b.indexOf("\n");
          const lang = nl > 0 ? b.slice(0, nl).trim() : "";
          const code = nl > 0 ? b.slice(nl + 1) : b;
          return (
            <pre key={i} className="chat-code">
              {lang && <span className="chat-code-lang">{lang}</span>}
              <code>{code}</code>
            </pre>
          );
        }
        return (
          <div key={i} className="chat-prose">
            {b.split("\n").map((line, j) => {
              const h = line.match(/^(#{1,3})\s+(.*)$/);
              if (h)
                return (
                  <div key={j} className={`chat-h chat-h${h[1].length}`}>
                    {h[2]}
                  </div>
                );
              const bullet = line.match(/^\s*[-*]\s+(.*)$/);
              if (bullet)
                return (
                  <div key={j} className="chat-li">
                    • {bullet[1]}
                  </div>
                );
              if (!line.trim()) return <div key={j} className="chat-gap" />;
              return (
                <div key={j} className="chat-line">
                  {line}
                </div>
              );
            })}
          </div>
        );
      })}
    </>
  );
}

type Trail =
  | { type: "msg"; msg: Message }
  | { type: "ev"; ev: ChatEvent };

// Collapse a run of adjacent activity rows into one expandable stack, so a
// burst of tool calls reads as a single "3 actions" row instead of a wall.
type Group =
  | { kind: "single"; key: string; item: Trail }
  | { kind: "stack"; key: string; events: ChatEvent[] };

function groupTrail(trail: Trail[]): Group[] {
  const out: Group[] = [];
  let run: ChatEvent[] = [];
  const flush = () => {
    if (!run.length) return;
    if (run.length === 1) {
      out.push({ kind: "single", key: run[0].id, item: { type: "ev", ev: run[0] } });
    } else {
      out.push({ kind: "stack", key: `s-${run[0].id}`, events: run });
    }
    run = [];
  };
  for (const item of trail) {
    if (item.type === "ev") {
      run.push(item.ev);
    } else {
      flush();
      out.push({ kind: "single", key: item.msg.id, item });
    }
  }
  flush();
  return out;
}

function ToolStack({ events }: { events: ChatEvent[] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className={`chat-stack ${open ? "open" : ""}`}>
      <button
        className="chat-stack-head"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
        <span className="chat-stack-label">
          {events.length} tool {events.length === 1 ? "call" : "calls"}
        </span>
      </button>
      {open && (
        <div className="chat-stack-body">
          {events.map((ev) => (
            <ActivityRow key={ev.id} ev={ev} />
          ))}
        </div>
      )}
    </div>
  );
}

export default function Conversation({
  session,
  agents,
  messages,
  events,
  streaming,
  activity,
  shown,
  onShowMore,
  onSend,
  onCancel,
  onRename,
  onDelete,
  onQuickTerminal,
  onSwitchAgent,
}: {
  session: Session;
  agents: Agent[];
  messages: Message[];
  events: ChatEvent[];
  streaming: string;
  activity: string;
  shown: number;
  onShowMore: () => void;
  onSend: (text: string) => void;
  onCancel: () => void;
  onRename: () => void;
  onDelete: () => void;
  onQuickTerminal: () => void;
  onSwitchAgent: (agent: string) => void;
}) {
  // Keyed by session id from the parent, so a draft typed for one conversation
  // cannot be delivered to another when the pane is reused.
  const [draft, setDraft] = useState("");
  const [sessionMenu, setSessionMenu] = useState(false);
  const [agentMenu, setAgentMenu] = useState(false);
  const scroller = useRef<HTMLDivElement>(null);
  const ta = useRef<HTMLTextAreaElement>(null);
  const stick = useRef(true);

  useEffect(() => {
    if (stick.current) scroller.current?.scrollTo({ top: 1e9 });
  }, [messages, streaming, events]);

  // Autosize the composer: grow with content up to the CSS max-height, then
  // scroll internally. Keeps the pinned composer from ever eating the pane.
  useEffect(() => {
    const el = ta.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight}px`;
  }, [draft]);

  function onScroll() {
    const el = scroller.current;
    if (!el) return;
    stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  }

  function submit() {
    const t = draft.trim();
    if (!t || readOnly) return;
    setDraft("");
    onSend(t);
  }

  const busy = session.status === "active";
  // A discovered transcript that cannot be resumed is display-only. Those
  // that can be resumed are adopted by the backend on first send.
  const readOnly = session.resumable === false;
  const otherAgents = agents.filter((a) => a.name !== session.agent);
  // Only the trailing window is rendered; older turns load on demand.
  const hidden = Math.max(0, messages.length - shown);
  const visible = hidden > 0 ? messages.slice(hidden) : messages;
  const firstTs = visible.length ? visible[0].ts : 0;
  // Activity rows render in stream order alongside the prose they belong to.
  const trail: (
    { type: "msg"; msg: Message } | { type: "ev"; ev: ChatEvent }
  )[] = [
    ...visible.map((msg) => ({ type: "msg" as const, msg })),
    ...events
      .filter((e) => e.kind !== "raw" && (e.ts || 0) >= firstTs)
      .map((ev) => ({ type: "ev" as const, ev })),
  ].sort((a, b) => {
    const ta = a.type === "msg" ? a.msg.ts : a.ev.ts || 0;
    const tb = b.type === "msg" ? b.msg.ts : b.ev.ts || 0;
    return ta - tb;
  });

  const renderItem = (item: Trail) =>
    item.type === "msg" ? (
      <div key={item.msg.id} className={`chat-msg ${item.msg.role}`}>
        {item.msg.role === "assistant" && (
          <div className="chat-avatar">
            <AgentIcon agent={session.agent} size={16} />
          </div>
        )}
        <div className="chat-bubble">
          <Rendered text={item.msg.content} />
        </div>
      </div>
    ) : (
      <ActivityRow key={item.ev.id} ev={item.ev} />
    );

  const rendered = useMemo(
    () =>
      groupTrail(trail).map((group) =>
        group.kind === "single" ? (
          <div key={group.key}>{renderItem(group.item)}</div>
        ) : (
          <ToolStack key={group.key} events={group.events} />
        ),
      ),
    // trail is rebuilt every render; key on its contents so a keystroke that
    // only changes the draft does not re-render every row.
    [trail.length, streaming],
  );
  return (
    <div className="chat-conv">
      <div className="chat-conv-head">
        <AgentIcon agent={session.agent} size={20} />
        <div className="chat-conv-titlewrap">
          <div className="chat-conv-title">
            {session.title}
            <span
              className="chat-pill"
              style={{ color: statusColor(session.status) }}
            >
              {statusLabel(session.status)}
            </span>
          </div>
          <div className="chat-conv-sub">
            {session.model || "default model"}
            {session.history && " · continuing from history"}
          </div>
        </div>
        <div className="chat-conv-actions">
          <div className="chat-menu-wrap">
            <button
              className="chat-hbtn chat-hbtn-ic"
              onClick={() => setSessionMenu((v) => !v)}
              aria-label="Session options"
              aria-haspopup="menu"
              aria-expanded={sessionMenu}
            >
              <MoreHorizontal size={16} />
            </button>
            <Menu
              open={sessionMenu}
              onClose={() => setSessionMenu(false)}
              items={[
                { label: "Rename session", onClick: onRename },
                {
                  label: "Stop current turn",
                  onClick: onCancel,
                  disabled: !busy,
                },
                { label: "Delete session", onClick: onDelete, danger: true },
              ]}
            />
          </div>
        </div>
      </div>

      <div
        className="chat-messages"
        role="log"
        aria-live="polite"
        ref={scroller}
        onScroll={onScroll}
      >
        {messages.length === 0 && !streaming && events.length === 0 && (
          <div className="chat-empty">
            Message {session.display || session.agent} to begin.
          </div>
        )}
        {hidden > 0 && (
          <button className="chat-more" onClick={onShowMore}>
            Show {Math.min(hidden, 40)} earlier messages
          </button>
        )}
        {rendered}
        {streaming && (
          <div className="chat-msg assistant">
            <div className="chat-avatar">
              <AgentIcon agent={session.agent} size={16} />
            </div>
            <div className="chat-bubble">
              <Rendered text={streaming} />
            </div>
          </div>
        )}
        {busy && (
          <div className="chat-thinking">
            <span className="chat-spin" /> {activity || "Thinking…"}
          </div>
        )}
      </div>

      <div className="chat-composer">
        <div className="chat-composer-box">
          <textarea
            ref={ta}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                submit();
              }
            }}
            placeholder={
              readOnly
                ? "This transcript can't be continued"
                : session.source === "history"
                  ? "Continue this conversation…"
                  : "Type your message…"
            }
            aria-label="Message"
            rows={1}
            disabled={busy || readOnly}
          />
          <div className="chat-composer-bar">
            <div className="chat-quick">
              <button
                onClick={onQuickTerminal}
                title="Open a new terminal"
                aria-label="Open a new terminal"
              >
                <SquareTerminal size={14} /> <span>Terminal</span>
              </button>
              <div className="chat-menu-wrap">
                <button
                  onClick={() => setAgentMenu((v) => !v)}
                  title="Start a new session with another agent"
                  aria-label="Start a new session with another agent"
                  aria-haspopup="menu"
                  aria-expanded={agentMenu}
                >
                  <ArrowLeftRight size={14} /> <span>New agent</span>
                </button>
                <Menu
                  open={agentMenu}
                  onClose={() => setAgentMenu(false)}
                  placement="up"
                  items={
                    otherAgents.length
                      ? otherAgents.map((a) => ({
                          label: a.display,
                          hint: a.configured
                            ? "routed"
                            : a.installed
                              ? "not configured"
                              : "not installed",
                          disabled: !a.installed,
                          onClick: () => onSwitchAgent(a.name),
                        }))
                      : [
                          {
                            label: "No other agents installed",
                            disabled: true,
                            onClick: () => {},
                          },
                        ]
                  }
                />
              </div>
            </div>
            <div className="chat-composer-right">
              <span className="chat-composer-agent">
                <AgentIcon agent={session.agent} size={14} />
                {session.display || session.agent}
              </span>
              {busy ? (
                <button
                  className="chat-send stop"
                  onClick={onCancel}
                  title="Stop"
                >
                  <span className="chat-stop-sq" />
                </button>
              ) : (
                <button
                  className="chat-send"
                  onClick={submit}
                  disabled={!draft.trim() || readOnly}
                  title={readOnly ? "This transcript is read-only" : "Send"}
                >
                  <Send size={16} />
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
