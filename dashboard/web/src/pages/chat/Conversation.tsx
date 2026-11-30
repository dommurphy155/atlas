import { useEffect, useRef, useState } from "react";
import { Message, Session, statusColor, statusLabel } from "./types";

// Conversation pane — message stream + composer for one agent session.
export default function Conversation({
  session,
  messages,
  streaming,
  onSend,
  onCancel,
}: {
  session: Session;
  messages: Message[];
  streaming: string;
  onSend: (text: string) => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState("");
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, streaming]);

  function submit() {
    const text = draft.trim();
    if (!text) return;
    setDraft("");
    onSend(text);
  }

  const busy = session.status === "active";

  return (
    <div className="chat-conv">
      <div className="chat-conv-head">
        <span
          className="chat-dot"
          style={{ background: statusColor(session.status) }}
        />
        <span className="chat-conv-title">{session.title}</span>
        <span className="chat-conv-status" aria-live="polite">
          {statusLabel(session.status)}
        </span>
      </div>

      <div className="chat-messages" role="log" aria-live="polite">
        {messages.length === 0 && !streaming && (
          <div className="chat-empty">Send a message to begin.</div>
        )}
        {messages.map((m) => (
          <div key={m.id} className={`chat-msg ${m.role}`}>
            <div className="chat-bubble">{m.content}</div>
          </div>
        ))}
        {streaming && (
          <div className="chat-msg assistant">
            <div className="chat-bubble">{streaming}</div>
          </div>
        )}
        {busy && !streaming && (
          <div className="chat-thinking">
            <span className="chat-spin" /> Thinking…
          </div>
        )}
        <div ref={endRef} />
      </div>

      <div className="chat-composer">
        <textarea
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          placeholder="Type your message…"
          rows={2}
          disabled={busy}
        />
        {busy ? (
          <button className="btn btn-danger" onClick={onCancel}>
            Stop
          </button>
        ) : (
          <button
            className="btn btn-primary"
            onClick={submit}
            disabled={!draft.trim()}
          >
            Send
          </button>
        )}
      </div>
    </div>
  );
}
