import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  MoreHorizontal,
  Send,
  SquareTerminal,
  ArrowLeftRight,
} from "lucide-react";
import { Agent, Message, Session, ChatEvent, statusColor, statusLabel, absTime, isoTime } from "./types";
import { toEpochSeconds } from "../../lib/dates";
import AgentIcon from "./AgentIcon";
import Composer from "./Composer";
import ActivityRow, { ErrorRow, Call } from "./ActivityRow";
import Markdown from "./Markdown";
import Menu from "./Menu";
import { buildTrail } from "./trail";

function ToolStack({ calls }: { calls: Call[] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className={`chat-stack ${open ? "open" : ""}`}>
      <button
        className="chat-stack-head"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        {open ? <ChevronDown size={13} strokeWidth={1.5} /> : <ChevronRight size={13} strokeWidth={1.5} />}
        <span className="chat-stack-label">
          {calls.length} tool {calls.length === 1 ? "call" : "calls"}
        </span>
      </button>
      {open && (
        <div className="chat-stack-body">
          {calls.map((c) => (
            <ActivityRow key={c.id} call={c} />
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
  const stickRaf = useRef(0);

  // Bottom anchoring, done deliberately:
  // - On mount / session change: jump to the LATEST message after paint
  //   (double rAF covers layout + fonts; the previous effect ran before the
  //   async transcript arrived and landed at the top).
  // - While streaming / new messages: follow ONLY if the user is already
  //   at (near) the bottom; reading history is never hijacked.
  // - "Show earlier" grows upward: preserve the reading position.
  const scrollToBottom = useCallback((behavior: ScrollBehavior = "auto") => {
    const el = scroller.current;
    if (!el) return;
    el.scrollTo({ top: el.scrollHeight, behavior });
  }, []);

  const scheduleBottom = useCallback(() => {
    cancelAnimationFrame(stickRaf.current);
    stickRaf.current = requestAnimationFrame(() => {
      stickRaf.current = requestAnimationFrame(() => scrollToBottom("auto"));
    });
  }, [scrollToBottom]);

  useEffect(() => {
    stick.current = true;
    scheduleBottom();
    return () => cancelAnimationFrame(stickRaf.current);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session.id]);

  useEffect(() => {
    if (stick.current) scheduleBottom();
  }, [messages, streaming, events, scheduleBottom]);

  // Resize (mobile rotate, sidebar toggle, split drag): re-anchor if stuck.
  useEffect(() => {
    const el = scroller.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    let lastH = el.clientHeight;
    const ro = new ResizeObserver(() => {
      if (el.clientHeight === lastH) return;
      lastH = el.clientHeight;
      if (stick.current) scheduleBottom();
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [scheduleBottom]);

  // Focus into the conversation should not fight the anchor.
  useEffect(() => {
    const el = scroller.current;
    if (!el) return;
    const onFocusIn = () => {
      if (stick.current) scheduleBottom();
    };
    el.addEventListener("focusin", onFocusIn);
    return () => el.removeEventListener("focusin", onFocusIn);
  }, [scheduleBottom]);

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
  const firstTs = visible.length ? toEpochSeconds(visible[0].ts) || 0 : 0;
  // Messages and activity in one stream, tool calls already folded with their
  // results, so a call reads once and a finished call never says "running".
  const items = useMemo(
    () =>
      buildTrail(
        visible,
        events.filter((e) => (toEpochSeconds(e.ts) || 0) >= firstTs),
      ),
    // Keyed on the arrays themselves, not their lengths: a same-length
    // replacement (reload/snapshot) must re-render, and streaming must not
    // rebuild the whole trail per token.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [visible, events, firstTs],
  );

  const rendered = useMemo(
    () =>
      items.map((it) => {
        if (it.kind === "msg")
          return (
            <div key={it.key} className={`chat-msg ${it.msg.role}`}>
              {it.msg.role === "assistant" && (
                <div className="chat-avatar">
                  <AgentIcon agent={session.agent} size={16} />
                </div>
              )}
              <div className="chat-bubble">
                <Markdown text={it.msg.content} />
              </div>
              {it.msg.ts ? (
                <time
                  className="chat-msg-time"
                  dateTime={isoTime(it.msg.ts)}
                  title={absTime(it.msg.ts)}
                >
                  {absTime(it.msg.ts)}
                </time>
              ) : null}
            </div>
          );
        if (it.kind === "stack") return <ToolStack key={it.key} calls={it.calls} />;
        if (it.kind === "error")
          return (
            <div key={it.key}>
              <ErrorRow ev={it.ev} />
            </div>
          );
        return (
          <div key={it.key}>
            <ActivityRow call={it.call} />
          </div>
        );
      }),
    [items, session.agent],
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
            {(session.created_at || session.updated_at) ? (
              <>
                {" · "}
                {session.created_at ? (
                  <time dateTime={isoTime(session.created_at)} title={absTime(session.created_at)}>
                    Created {absTime(session.created_at)}
                  </time>
                ) : null}
                {session.updated_at && session.updated_at !== session.created_at ? (
                  <>
                    {" · last active "}
                    <time dateTime={isoTime(session.updated_at)} title={absTime(session.updated_at)}>
                      {absTime(session.updated_at)}
                    </time>
                  </>
                ) : null}
              </>
            ) : null}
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
              <MoreHorizontal size={16} strokeWidth={1.5} />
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
        aria-live="off"
        ref={scroller}
        onScroll={onScroll}
      >
        {/* Inner flex column: the OUTER box must stay display:block - Chromium
            does not touch-scroll a flex-container scroller (user-confirmed
            frozen swipes; wheel worked, touch did not). */}
        <div className="chat-messages-inner">
        {messages.length === 0 && !streaming && events.length === 0 && (
          <div className="chat-empty">
            Message {session.display || session.agent} to begin.
          </div>
        )}
        {hidden > 0 && (
          <button
            className="chat-more"
            onClick={() => {
              const el = scroller.current;
              const before = el ? el.scrollHeight - el.scrollTop : 0;
              onShowMore();
              if (el) {
                requestAnimationFrame(() => {
                  requestAnimationFrame(() => {
                    el.scrollTop = el.scrollHeight - before;
                  });
                });
              }
            }}
          >
            Show {Math.min(hidden, 40)} earlier messages
          </button>
        )}
        {rendered}
        {streaming && (
          <div className="chat-msg assistant" aria-hidden="true">
            <div className="chat-avatar">
              <AgentIcon agent={session.agent} size={16} />
            </div>
            <div className="chat-bubble">
              <Markdown text={streaming} />
            </div>
          </div>
        )}
        {busy && (
          <div className="chat-thinking">
            <span className="chat-spin" /> {activity || "Thinking…"}
          </div>
        )}
        </div>
      </div>

      <div className="chat-composer">
        <div className="chat-composer-box">
          <Composer
            value={draft}
            onChange={setDraft}
            onSend={submit}
            busy={busy || readOnly}
            inputRef={ta}
            placeholder={
              readOnly
                ? "This transcript can't be continued"
                : session.source === "history"
                  ? "Continue this conversation…"
                  : "Type your message…  / for agents, skills, plugins"
            }
          />
          <div className="chat-composer-bar">
            <div className="chat-quick">
              <button
                onClick={onQuickTerminal}
                title="Open a new terminal"
                aria-label="Open a new terminal"
              >
                <SquareTerminal size={14} strokeWidth={1.5} /> <span>Terminal</span>
              </button>
              <div className="chat-menu-wrap">
                <button
                  onClick={() => setAgentMenu((v) => !v)}
                  title="Start a new session with another agent"
                  aria-label="Start a new session with another agent"
                  aria-haspopup="menu"
                  aria-expanded={agentMenu}
                >
                  <ArrowLeftRight size={14} strokeWidth={1.5} /> <span>New agent</span>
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
                  <Send size={16} strokeWidth={1.5} />
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
