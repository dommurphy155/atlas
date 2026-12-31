import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Mic,
  MoreHorizontal,
  Plus,
  ArrowUp,
  Pencil,
  RefreshCw,
  SendHorizontal,
  Square,
  SquareTerminal,
  ArrowLeftRight,
  Keyboard,
  X,
  Phone,
  KanbanSquare,
  BrainCircuit,
  Settings2,
} from "lucide-react";
import { Agent, Message, Session, ChatEvent, PermissionMode, statusColor, statusLabel, absTime, isoTime } from "./types";
import { toEpochSeconds } from "../../lib/dates";
import AgentIcon from "./AgentIcon";
import Composer from "./Composer";
import { LongUserMessage } from "./PastedTextChips";
import {
  composeWithPasted, loadPastedBlocks, savePastedBlocks,
  type PastedBlock,
} from "./pastedText";
import Greeting from "./Greeting";
import AmbientThinking from "./AmbientThinking";
import { busyStatusText, meaningfulThinking } from "./busyStatus";
import ModelPicker from "./ModelPicker";
import ActivityRow, { ErrorRow, NoticeRow, Call } from "./ActivityRow";
import Markdown from "./Markdown";
import Menu from "./Menu";
import PermissionsButton, { normalizeMode } from "./permissions";
import FolderPicker from "./FolderPicker";
import ApprovalCard, {
  approvalsFromEvents, pendingApprovals, APPROVAL_DECISION_NOTE,
  type Approval,
} from "./ApprovalCard";
import { buildTrail } from "./trail";
import { api, errorMessage, BASE, type SessionUsage } from "../../lib/api";
import { useScrollFade } from "../../lib/useScrollFade";
import {
  ACCEPT, capabilityNote, splitMarkers, speechCtor, validateFile,
  voiceUnavailableReason, type Attachment,
  type SpeechRecognitionLike,
} from "./attachments";
import BrainPill from "./atlas/BrainPill";
import PushToTalk from "./atlas/PushToTalk";
import OperatorPanel, {
  loadLocalSettings,
  type OperatorView,
} from "./atlas/OperatorPanel";
import VoiceCall from "./atlas/VoiceCall";
import {
  isIOS,
  markMicNoteSeen,
  micNoteSeen,
  useOperatorVoice,
} from "./atlas/useOperatorVoice";
import { MIC_IOS_NOTE } from "./atlas/operator";
import { callCaptions, remainderToSpeak } from "./atlas/speech";
import { unspokenSentences } from "./atlas/vad";

function fmtTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}k`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(2)}k`;
  return String(n);
}

function ToolStack({ calls }: { calls: Call[] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className={`chat-stack ${open ? "open" : ""}`}>
      <button
        className="chat-stack-head"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
      >
        {open ? <ChevronDown size={13} strokeWidth={1.75} /> : <ChevronRight size={13} strokeWidth={1.75} />}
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

/* Later messages removed by an edit/retry at or below this count go
   straight through; above it the inline confirm spells out the loss. */
const CONFIRM_LATER_THRESHOLD = 4;

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    ta.remove();
    return ok;
  }
}

/* One message bubble + its action row (copy underneath both roles,
   edit for the user, retry for the agent). Holding a message down
   (touch long-press, or right-click) opens a floating menu instead:
   user = Edit message / Copy / Resend, agent = Copy full reply /
   Retry. Cancelled by movement/scroll or an active text selection,
   so it never fights selecting or scrolling. */
function MessageRow({
  msg,
  agent,
  canModify,
  laterCount,
  hasPrecedingUser,
  onEdit,
  onRetry,
}: {
  msg: Message;
  agent: string;
  canModify: boolean;
  laterCount: number;
  hasPrecedingUser: boolean;
  onEdit: (mid: string, text: string) => Promise<void>;
  onRetry: (mid: string) => Promise<void>;
}) {
  const { text, attachments } = splitMarkers(msg.content);
  const isUser = msg.role === "user";
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(text);
  const [confirming, setConfirming] = useState<"edit" | "retry" | "resend" | null>(null);
  const [copied, setCopied] = useState(false);
  const [acting, setActing] = useState(false);
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);
  const [pressing, setPressing] = useState(false);
  const pressTimer = useRef(0);
  const pressAt = useRef<{ x: number; y: number } | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const editTa = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (editing) {
      const el = editTa.current;
      if (el) {
        el.focus();
        el.setSelectionRange(el.value.length, el.value.length);
        el.style.height = "auto";
        el.style.height = `${el.scrollHeight}px`;
      }
    }
  }, [editing]);

  const openEdit = () => {
    if (!canModify || !isUser) return;
    setDraft(text);
    setConfirming(null);
    setEditing(true);
  };

  async function doEdit() {
    const next = draft.trim();
    if (!next && !attachments.length) return;
    if (laterCount > CONFIRM_LATER_THRESHOLD && confirming !== "edit") {
      setConfirming("edit");
      return;
    }
    setActing(true);
    try {
      await onEdit(msg.id, next);
      setEditing(false);
      setConfirming(null);
    } finally {
      setActing(false);
    }
  }

  async function doRetry() {
    if (laterCount > CONFIRM_LATER_THRESHOLD && confirming !== "retry") {
      setConfirming("retry");
      return;
    }
    setActing(true);
    try {
      await onRetry(msg.id);
      setConfirming(null);
    } finally {
      setActing(false);
    }
  }

  async function doResend() {
    if (laterCount > CONFIRM_LATER_THRESHOLD && confirming !== "resend") {
      setConfirming("resend");
      return;
    }
    setActing(true);
    try {
      await onEdit(msg.id, text);
      setConfirming(null);
    } finally {
      setActing(false);
    }
  }

  function doCopy() {
    void copyText(text).then((ok) => {
      if (ok) {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1500);
      }
    });
  }

  function clearPress() {
    window.clearTimeout(pressTimer.current);
    pressAt.current = null;
    setPressing(false);
  }

  function openMenu(x: number, y: number) {
    window.getSelection()?.removeAllRanges();
    try { navigator.vibrate?.(10); } catch { /* unsupported */ }
    setMenu({ x, y });
  }

  // Floating menu dismiss: tap/click anywhere else, Escape, or scroll.
  useEffect(() => {
    if (!menu) return;
    const onDown = (e: PointerEvent) => {
      if (!menuRef.current?.contains(e.target as Node)) setMenu(null);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenu(null);
    };
    const onScroll = () => setMenu(null);
    window.addEventListener("pointerdown", onDown, true);
    window.addEventListener("keydown", onKey);
    window.addEventListener("scroll", onScroll, true);
    return () => {
      window.removeEventListener("pointerdown", onDown, true);
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", onScroll, true);
    };
  }, [menu]);

  return (
    <div
      className={`chat-msg ${msg.role} ${pressing ? "pressing" : ""}`}
      onContextMenu={(e) => {
        if (editing) return;
        if (window.getSelection()?.toString()) return; // keep native menu
        e.preventDefault();
        openMenu(e.clientX, e.clientY);
      }}
      onPointerDown={(e) => {
        if (e.pointerType === "mouse" || editing) return;
        if ((e.target as HTMLElement).closest(
          "button, a, input, textarea, select")) return;
        pressAt.current = { x: e.clientX, y: e.clientY };
        setPressing(true);
        pressTimer.current = window.setTimeout(() => {
          if (window.getSelection()?.toString()) {
            setPressing(false);
            return;
          }
          const at = pressAt.current;
          clearPress();
          if (at) openMenu(at.x, at.y);
        }, 500);
      }}
      onPointerMove={(e) => {
        const at = pressAt.current;
        if (at && Math.hypot(e.clientX - at.x, e.clientY - at.y) > 10)
          clearPress();
      }}
      onPointerUp={clearPress}
      onPointerCancel={clearPress}
      onPointerLeave={clearPress}
    >
      {!isUser && (
        <div className="chat-avatar">
          <AgentIcon agent={agent} size={16} />
        </div>
      )}
      <div className="chat-msg-main">
        {editing ? (
          <div className="chat-edit-box">
            <textarea
              ref={editTa}
              value={draft}
              onChange={(e) => {
                setDraft(e.target.value);
                e.target.style.height = "auto";
                e.target.style.height = `${e.target.scrollHeight}px`;
              }}
              onKeyDown={(e) => {
                if (e.key === "Escape") setEditing(false);
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey))
                  void doEdit();
              }}
              aria-label="Edit message"
              rows={2}
            />
            {confirming === "edit" ? (
              <div className="chat-edit-confirm" role="alert">
                <span>
                  This removes {laterCount} later messages and resends
                  from here.
                </span>
                <button
                  type="button"
                  className="chat-edit-save"
                  disabled={acting}
                  onClick={() => void doEdit()}
                >
                  Remove and resend
                </button>
                <button
                  type="button"
                  className="chat-edit-cancel"
                  onClick={() => setConfirming(null)}
                >
                  Keep
                </button>
              </div>
            ) : (
              <div className="chat-edit-row">
                <button
                  type="button"
                  className="chat-edit-save"
                  disabled={acting || (!draft.trim() && !attachments.length)}
                  onClick={() => void doEdit()}
                >
                  Save &amp; resend
                </button>
                <button
                  type="button"
                  className="chat-edit-cancel"
                  disabled={acting}
                  onClick={() => setEditing(false)}
                >
                  Cancel
                </button>
              </div>
            )}
          </div>
        ) : (
          <div className="chat-bubble">
            {text && (isUser ? <LongUserMessage text={text} /> : <Markdown text={text} />)}
            {attachments.length > 0 && (
              <div className="chat-msg-atts">
                {attachments.map((a) => (
                  <a
                    key={a.id}
                    href={`${BASE}/api/chat/attachments/${a.id}`}
                    target="_blank"
                    rel="noreferrer"
                    title={a.name}
                  >
                    <img
                      src={`${BASE}/api/chat/attachments/${a.id}${a.kind === "video" ? "?thumb=1" : ""}`}
                      alt={a.name}
                      loading="lazy"
                    />
                    {a.kind === "video" && (
                      <span className="chat-msg-att-tag">video</span>
                    )}
                  </a>
                ))}
              </div>
            )}
          </div>
        )}
        {!editing && (
          <div className="chat-msg-actions">
            <button
              type="button"
              className="chat-msg-act"
              title="Copy message"
              aria-label="Copy message"
              onClick={doCopy}
            >
              {copied
                ? <Check size={14} strokeWidth={1.75} />
                : <Copy size={14} strokeWidth={1.75} />}
            </button>
            {isUser && canModify && (
              <button
                type="button"
                className="chat-msg-act"
                title="Edit and resend"
                aria-label="Edit and resend"
                onClick={openEdit}
              >
                <Pencil size={14} strokeWidth={1.75} />
              </button>
            )}
            {!isUser && canModify && hasPrecedingUser && (
              <button
                type="button"
                className="chat-msg-act"
                title="Retry — regenerate this reply"
                aria-label="Retry — regenerate this reply"
                disabled={acting}
                onClick={() => void doRetry()}
              >
                <RefreshCw size={14} strokeWidth={1.75} />
              </button>
            )}
            {msg.ts ? (
              <time
                className="chat-msg-time"
                dateTime={isoTime(msg.ts)}
                title={absTime(msg.ts)}
              >
                {absTime(msg.ts)}
              </time>
            ) : null}
          </div>
        )}
        {confirming === "retry" && !editing && (
          <div className="chat-edit-confirm" role="alert">
            <span>
              Retrying removes this reply and {laterCount} later
              messages.
            </span>
            <button
              type="button"
              className="chat-edit-save"
              disabled={acting}
              onClick={() => void doRetry()}
            >
              Retry anyway
            </button>
            <button
              type="button"
              className="chat-edit-cancel"
              onClick={() => setConfirming(null)}
            >
              Keep
            </button>
          </div>
        )}
        {confirming === "resend" && !editing && (
          <div className="chat-edit-confirm" role="alert">
            <span>
              Resending removes {laterCount} later messages and sends
              this again from here.
            </span>
            <button
              type="button"
              className="chat-edit-save"
              disabled={acting}
              onClick={() => void doResend()}
            >
              Remove and resend
            </button>
            <button
              type="button"
              className="chat-edit-cancel"
              onClick={() => setConfirming(null)}
            >
              Keep
            </button>
          </div>
        )}
      </div>
      {menu && createPortal(
        <div
          ref={menuRef}
          className="chat-msg-menu"
          role="menu"
          aria-label={isUser ? "Message actions" : "Reply actions"}
          style={{
            left: Math.min(
              Math.max(8, isUser ? menu.x - 212 : menu.x - 8),
              window.innerWidth - 228),
            top: menu.y > window.innerHeight - 220
              ? Math.max(8, menu.y - (isUser && canModify ? 168 : 120))
              : menu.y + 10,
          }}
        >
          {isUser && canModify && (
            <button
              type="button"
              role="menuitem"
              className="chat-msg-menu-item"
              onClick={() => { setMenu(null); openEdit(); }}
            >
              <Pencil size={15} strokeWidth={1.75} /> Edit message
            </button>
          )}
          <button
            type="button"
            role="menuitem"
            className="chat-msg-menu-item"
            onClick={() => { setMenu(null); doCopy(); }}
          >
            {copied
              ? <Check size={15} strokeWidth={1.75} />
              : <Copy size={15} strokeWidth={1.75} />}
            {isUser ? "Copy" : "Copy full reply"}
          </button>
          {isUser && canModify && (
            <button
              type="button"
              role="menuitem"
              className="chat-msg-menu-item"
              disabled={acting}
              onClick={() => { setMenu(null); void doResend(); }}
            >
              <SendHorizontal size={15} strokeWidth={1.75} /> Resend
            </button>
          )}
          {!isUser && canModify && hasPrecedingUser && (
            <button
              type="button"
              role="menuitem"
              className="chat-msg-menu-item"
              disabled={acting}
              onClick={() => { setMenu(null); void doRetry(); }}
            >
              <RefreshCw size={15} strokeWidth={1.75} /> Retry
            </button>
          )}
        </div>,
        document.body,
      )}
    </div>
  );
}


/* Effort/reasoning selector: persisted per session (PATCH), drafts
   carry it in localStorage into first send. Wired per harness:
   Claude --effort, Codex effort/model_reasoning_effort, Hermes
   reasoning_effort overlay. */
function EffortSelect({ session, disabled }: { session: Session; disabled?: boolean }) {
  const [effort, setEffort] = useState(
    () => session.effort || localStorage.getItem(`atlas-effort-${session.id}`) || "");
  useEffect(() => {
    setEffort(session.effort || localStorage.getItem(`atlas-effort-${session.id}`) || "");
  }, [session.id, session.effort]);
  return (
    <label className="effort-wrap" title="Reasoning effort for this chat">
      <span>Effort</span>
      <select
        value={effort}
        disabled={disabled}
        aria-label="Reasoning effort"
        onChange={(e) => {
          const v = e.target.value;
          setEffort(v);
          if (v) localStorage.setItem(`atlas-effort-${session.id}`, v);
          else localStorage.removeItem(`atlas-effort-${session.id}`);
          if (!session.draft && session.source !== "history")
            api.chatSetEffort(session.id, v).catch(() => {});
        }}
      >
        <option value="">Default</option>
        <option value="low">Low</option>
        <option value="medium">Medium</option>
        <option value="high">High</option>
        <option value="xhigh">XHigh</option>
        <option value="max">Max</option>
      </select>
    </label>
  );
}

export default function Conversation({
  session,
  agents,
  messages,
  events,
  streaming,
  thinking = "",
  queued = 0,
  activity,
  shown,
  onShowMore,
  onSend,
  onCancel,
  onRename,
  onDelete,
  onQuickTerminal,
  onSwitchAgent,
  onPermissionChange,
  onModelChange,
  onFolderChange,
  onEditMessage,
  onRetryMessage,
  user,
  proxyDown = false,
  onShortcuts,
  onSelectSession,
}: {
  session: Session;
  agents: Agent[];
  messages: Message[];
  events: ChatEvent[];
  streaming: string;
  thinking?: string;
  queued?: number;
  activity: string;
  shown: number;
  onShowMore: () => void;
  onSend: (text: string, attachments: Attachment[], lane?: "" | "voice" | "planner") => void;
  onCancel: () => void;
  onRename: () => void;
  onDelete: () => void;
  onQuickTerminal: () => void;
  onSwitchAgent: (agent: string) => void;
  onPermissionChange: (mode: PermissionMode) => void;
  onModelChange: (model: string) => void;
  onFolderChange: (path: string) => void;
  onEditMessage: (mid: string, text: string) => Promise<void>;
  onRetryMessage: (mid: string) => Promise<void>;
  user?: string;
  /** Proxy stopped: send fails fast in-place, draft kept. */
  proxyDown?: boolean;
  /** Keyboard-shortcuts overlay, relocated into the composer bar. */
  onShortcuts?: () => void;
  /** Open a session from the delegation board. */
  onSelectSession?: (s: Session) => void;
}) {
  // Keyed by session id from the parent, so a draft typed for one conversation
  // cannot be delivered to another when the pane is reused.
  const [draft, setDraft] = useState("");
  // Large pasted text lives as attachment-like chips, persisted per
  // session so a refresh/pane switch never silently drops it.
  const pastedKey = `atlas.chat.pasted.${session.id}`;
  const [pastedBlocks, setPastedBlocksState] = useState<PastedBlock[]>(
    () => loadPastedBlocks(pastedKey));
  const setPastedBlocks = useCallback((blocks: PastedBlock[]) => {
    setPastedBlocksState(blocks);
    savePastedBlocks(pastedKey, blocks);
  }, [pastedKey]);
  // Composer attachments: uploaded eagerly so send is just ids, with
  // a local object-URL preview until the bubble renders the stored
  // copy from the auth-gated endpoint.
  const [pending, setPending] = useState<
    { att: Attachment; preview: string }[]>([]);
  const [uploading, setUploading] = useState(0);
  const [attachError, setAttachError] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  // Voice dictation state. Interim transcripts show in the composer
  // but only final results commit, and everything stays editable
  // before send — dictation never auto-sends.
  const [listening, setListening] = useState(false);
  const [voiceError, setVoiceError] = useState("");
  const recog = useRef<SpeechRecognitionLike | null>(null);
  const voiceBase = useRef("");
  const [usage, setUsage] = useState<SessionUsage | null>(null);
  /* Ambient thinking visibility: open while reasoning/progress is
     actively arriving, then collapse completely once it stops.
     A later thinking delta reopens it. The height transition lets
     tool calls settle into / out of the space smoothly. */
  const [thinkingOpen, setThinkingOpen] = useState(false);
    const thinkingTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  /* Atlas Operator: panel (board/memory/settings), voice call screen,
     push-to-talk capture and spoken replies. Voice transcripts send as
     normal messages through the same onSend path as typed text. */
  const isAtlas = session.agent === "atlas";
  const [operatorView, setOperatorView] = useState<OperatorView | null>(null);
  const [callOpen, setCallOpen] = useState(false);
  const [callSpeakerOn, setCallSpeakerOn] = useState(true);
  /* Clean slate per call: captions only from messages after this
     floor (last message at entry) — never seeded from history. */
  const [callFloor, setCallFloor] = useState<
    { floorId: string; streamingAtEntry: boolean } | null>(null);
  const [voiceReplies, setVoiceReplies] = useState(
    () => loadLocalSettings().voice_replies);
  const [showMicNote, setShowMicNote] = useState(
    () => isAtlas && isIOS() && !micNoteSeen());
  const voiceTurnAfter = useRef<string | null>(null);
  /* Wake-word turn: reply is spoken even if voice-replies is off —
     he talked to Atlas, Atlas talks back (in place, no menu). */
  const wakeTurn = useRef(false);
  const spokenUpTo = useRef(0);
  /* Stable spoken-reply identity: every voice turn gets a sequence
     number so sentence ids (turn + offset) dedupe across panes and
     paths, and the whole reply shares one TTS provider lock. */
  const voiceTurnSeq = useRef(0);
  // Seen sentence ids outlive a pane remount; nonce keeps a fresh
  // mount's turn 1 from colliding with the previous mount's.
  const voiceMountNonce = useRef(Date.now().toString(36));
  const streamedText = useRef("");
  const sessionActiveRef = useRef(false);
  sessionActiveRef.current = session.status === "active";
  const sendRef = useRef(onSend);
  sendRef.current = onSend;
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;
  const handleVoiceText = (text: string, wake = false) => {
    // Deterministic local "stop": never model-mediated (kill-switch
    // rule). Interrupts speech and any running turn instead of
    // sending the word as a message.
    if (/^(atlas[, ]+)?stop[.!]?$/i.test(text.trim())) {
      voiceTurnAfter.current = null;
      spokenUpTo.current = 0;
      voiceRef.current.stopSpeaking();
      onCancelRef.current();
      return;
    }
    if (proxyDownRef.current) {
      setAttachError(
        "The Atlas proxy is stopped, so that voice message cannot be sent yet. Start it from the banner above.");
      return;
    }
    const lastAssistant = [...messagesRef.current]
      .reverse().find((m) => m.role !== "user");
    voiceTurnAfter.current = lastAssistant?.id ?? "";
    wakeTurn.current = wake;
    spokenUpTo.current = 0;
    voiceTurnSeq.current += 1;
    streamedText.current = "";
    // Voice turns MUST carry lane=voice: without it the backend
    // planner lane answered calls (GLM dogfood bug).
    sendRef.current(text, [], "voice");
  };
  const voice = useOperatorVoice({
    busy: session.status === "active",
    // Barge-in (talking over Atlas speaking/thinking): cancel the
    // busy turn and drop its pending spoken reply, so the old
    // answer never speaks over the redirect that follows.
    onBargeIn: () => {
      voiceTurnAfter.current = null;
      spokenUpTo.current = 0;
      if (sessionActiveRef.current) onCancelRef.current();
    },
    onTranscript: (text) => handleVoiceText(text),
  });
  const voiceRef = useRef(voice);
  voiceRef.current = voice;
  const proxyDownRef = useRef(proxyDown);
  proxyDownRef.current = proxyDown;
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  /* Wake-word command routed by Chat (App captured it in place):
     same voice-turn path as a call transcript, reply spoken. */
  const handleVoiceTextRef = useRef(handleVoiceText);
  handleVoiceTextRef.current = handleVoiceText;
  useEffect(() => {
    if (!isAtlas) return;
    const onVoiceSend = (e: Event) => {
      const detail = (e as Event & {
        detail?: { text?: string; sid?: string };
      }).detail;
      if (!detail?.text) return;
      if (detail.sid && detail.sid !== session.id) return;
      handleVoiceTextRef.current(detail.text, true);
    };
    window.addEventListener("atlas:operator-voice-send", onVoiceSend);
    return () =>
      window.removeEventListener("atlas:operator-voice-send", onVoiceSend);
  }, [isAtlas, session.id]);
  /* Speak the reply to a voice turn sentence-by-sentence AS IT
     STREAMS (first sentence is audible while the brain writes the
     rest), then flush the remainder when the turn lands. Server
     TTS first, speechSynthesis fallback — useOperatorVoice owns it. */
  useEffect(() => {
    if (!isAtlas || voiceTurnAfter.current === null ||
        (callOpen && !callSpeakerOn) ||
        (!voiceReplies && !callOpen && !wakeTurn.current)) return;
    const group =
      `${session.id}:turn${voiceTurnSeq.current}:${voiceMountNonce.current}`;
    if (streaming) {
      streamedText.current = streaming;
      const { sentences, spokenUpTo: next } =
        unspokenSentences(streaming, spokenUpTo.current);
      if (sentences.length) {
        const offset = spokenUpTo.current;
        spokenUpTo.current = next;
        voiceRef.current.enqueueSpeech(sentences.join(" "), {
          dedupeKey: `${group}@${offset}`,
          group,
        });
      }
      return;
    }
    if (session.status === "active") return;
    const lastAssistant = [...messages]
      .reverse().find((m) => m.role !== "user" && m.content.trim());
    if (!lastAssistant || lastAssistant.id === voiceTurnAfter.current) return;
    voiceTurnAfter.current = null;
    wakeTurn.current = false;
    // Offset is into the streamed text; if the final message
    // diverged from it, never re-speak sentences already heard.
    const remainder = remainderToSpeak(
      lastAssistant.content, streamedText.current, spokenUpTo.current);
    const offset = spokenUpTo.current;
    spokenUpTo.current = 0;
    streamedText.current = "";
    if (remainder)
      voiceRef.current.enqueueSpeech(remainder, {
        dedupeKey: `${group}@final${offset}`,
        group,
      });
  }, [isAtlas, messages, session.id, session.status, streaming, voiceReplies, callOpen, callSpeakerOn]);
  /* Delegation watcher outcomes: speak them when a voice call is
     open (or voice replies are on), deduped per watch+state so a
     replayed frame never speaks twice. The message itself is already
     in the transcript via the watcher's append + pane reload. */
  /* "Talk to Atlas" from the dashboard-wide floating panel: App sets
     a pending flag + Chat switches to Atlas; this pane opens the
     call when it is (or becomes) the Atlas conversation. */
  useEffect(() => {
    if (!isAtlas) return;
    const open = () => {
      try { sessionStorage.removeItem("atlas.operator.pendingCall"); }
      catch { /* noop */ }
      setCallOpen(true);
    };
    try {
      if (sessionStorage.getItem("atlas.operator.pendingCall") === "1") open();
    } catch { /* noop */ }
    window.addEventListener("atlas:operator-open-call", open);
    return () => window.removeEventListener("atlas:operator-open-call", open);
  }, [isAtlas]);
  const callOpenRef = useRef(false);
  useEffect(() => {
    callOpenRef.current = callOpen;
    /* Wake routing reads this: while a call is open a wake
       transcript goes to this session in place, never navigating
       or selecting another conversation out from under the call. */
    try {
      if (callOpen && isAtlas)
        sessionStorage.setItem("atlas.operator.callOpenSid", session.id);
      else if (sessionStorage.getItem("atlas.operator.callOpenSid") === session.id)
        sessionStorage.removeItem("atlas.operator.callOpenSid");
    } catch { /* best-effort */ }
    return () => {
      try {
        if (sessionStorage.getItem("atlas.operator.callOpenSid") === session.id)
          sessionStorage.removeItem("atlas.operator.callOpenSid");
      } catch { /* best-effort */ }
    };
  }, [callOpen, isAtlas, session.id]);
  const callSpeakerRef = useRef(callSpeakerOn);
  useEffect(() => { callSpeakerRef.current = callSpeakerOn; }, [callSpeakerOn]);
  const voiceRepliesRef = useRef(voiceReplies);
  useEffect(() => { voiceRepliesRef.current = voiceReplies; }, [voiceReplies]);
  const spokenDelegations = useRef<Set<string>>(new Set());
  useEffect(() => {
    if (!isAtlas) return;
    const onDelegation = (e: Event) => {
      const detail = (e as Event & {
        detail?: { sid?: string; watchId?: string; state?: string;
                   speakText?: string };
      }).detail;
      if (!detail || detail.sid !== session.id || !detail.speakText) return;
      if (callOpenRef.current && !callSpeakerRef.current) return;
      if (!callOpenRef.current && !voiceRepliesRef.current) return;
      const key = `${detail.watchId || ""}:${detail.state || ""}`;
      if (spokenDelegations.current.has(key)) return;
      spokenDelegations.current.add(key);
      void voiceRef.current.speak(detail.speakText, {
        dedupeKey: `watch:${key}`,
        group: `watch:${key}`,
      });
    };
    window.addEventListener("atlas:delegation", onDelegation);
    return () => window.removeEventListener("atlas:delegation", onDelegation);
  }, [isAtlas, session.id]);
  const [sessionMenu, setSessionMenu] = useState(false);
  const [moreMenu, setMoreMenu] = useState(false);
  const quickFade = useScrollFade<HTMLDivElement>([session.agent]);
  const scroller = useRef<HTMLDivElement>(null);
  const ta = useRef<HTMLTextAreaElement>(null);
  const stick = useRef(true);
  const stickRaf = useRef(0);
  /* Composer focus on arrival / new chat / skip link — keyboard users
     should not Tab 156 times to type. Fine-pointer only: autofocusing
     on touch pops the on-screen keyboard over the greeting. */
  const focusComposer = useCallback(() => {
    // Skip only coarse-pointer phones (keyboard would cover the chat);
    // desktop/iPad/headless all get composer focus.
    if (window.matchMedia("(pointer: coarse)").matches && window.innerWidth <= 640)
      return;
    const el = ta.current;
    if (!el || el.closest(".pane[aria-hidden='true']")) return;
    if (document.querySelector('[aria-modal="true"]')) return;
    el.focus();
  }, []);
  useEffect(() => {
    const t = setTimeout(focusComposer, 60);
    const on = () => focusComposer();
    window.addEventListener("atlas:focus-composer", on);
    const onFill = (e: Event) => {
      if (!isAtlas) return;
      const text = (e as Event & { detail?: string }).detail;
      if (typeof text === "string" && text) setDraft(text);
    };
    window.addEventListener("atlas:fill-composer", onFill);
    return () => {
      clearTimeout(t);
      window.removeEventListener("atlas:focus-composer", on);
      window.removeEventListener("atlas:fill-composer", onFill);
    };
  }, [session.id, focusComposer, isAtlas]);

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
      stickRaf.current = requestAnimationFrame(() => {
        // Empty chat = greeting: anchoring to the bottom clipped its
        // top and left the void below it (swarm4 1920).
        if (!messages.length && !streaming) {
          scroller.current?.scrollTo({ top: 0 });
          return;
        }
        scrollToBottom("auto");
      });
    });
  }, [scrollToBottom, messages.length, streaming]);

  useEffect(() => {
    stick.current = true;
    scheduleBottom();
    return () => cancelAnimationFrame(stickRaf.current);
  }, [session.id, scheduleBottom]);

  useEffect(() => {
    if (stick.current) scheduleBottom();
  }, [messages, streaming, thinking, events, scheduleBottom]);

  /* Ambient collapse/expand animates height; keep the bottom anchor
     through the transition so tool calls glide into the freed space
     (or back up when thinking resumes) instead of snapping. */
  useEffect(() => {
    if (!stick.current) return;
    scheduleBottom();
    const t1 = setTimeout(scheduleBottom, 180);
    const t2 = setTimeout(scheduleBottom, 480);
    return () => { clearTimeout(t1); clearTimeout(t2); };
  }, [thinkingOpen, scheduleBottom]);

  // Approval cards: pending only, pinned above the composer. The
  // instant the user decides (allow/deny/remember) or a card
  // expires it vanishes — no lingering stacked resolved cards —
  // leaving a brief note. locallyResolved hides it before the
  // server decision frame lands, so the call-screen count and
  // every other surface update on the tap, not on the round-trip.
  const approvals = useMemo(() => approvalsFromEvents(events), [events]);
  const [locallyResolved, setLocallyResolved] = useState<ReadonlySet<string>>(
    () => new Set());
  const [approvalNote, setApprovalNote] = useState("");
  const approvalNoteTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const visibleApprovals = pendingApprovals(approvals, locallyResolved);
  const showApprovalNote = useCallback((text: string) => {
    setApprovalNote(text);
    if (approvalNoteTimer.current) clearTimeout(approvalNoteTimer.current);
    approvalNoteTimer.current = setTimeout(() => setApprovalNote(""), 4000);
  }, []);
  const onApprovalResolved = useCallback(
    (approval: Approval, decision: string) => {
      setLocallyResolved((prev) => new Set([...prev, ...approval.ids]));
      showApprovalNote(
        `${APPROVAL_DECISION_NOTE[decision] || decision} — ${approval.title}`);
    }, [showApprovalNote]);
  const onApprovalResolveFailed = useCallback(
    (approval: Approval, error: string) => {
      setLocallyResolved((prev) => {
        const next = new Set(prev);
        approval.ids.forEach((id) => next.delete(id));
        return next;
      });
      showApprovalNote(`Could not send that decision: ${error}`);
    }, [showApprovalNote]);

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

  // Composer autosize lives in Composer (useLayoutEffect, pre-paint):
  // doing it here after paint collapsed + regrew the box every keystroke,
  // which moved the caret and the buttons under the user's finger.

  function onScroll() {
    const el = scroller.current;
    if (!el) return;
    stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
  }

  function submit() {
    const t = composeWithPasted(draft, pastedBlocks);
    if ((!t && !pending.length) || readOnly || uploading > 0) return;
    if (proxyDown) {
      // Fail fast where the complaint is (swarm3): no optimistic
      // bubble, no "Thinking…" hang, draft and attachments kept.
      setAttachError(
        "The Atlas proxy is stopped, so this cannot be sent yet. " +
        "Start it from the banner above — your message is kept here.");
      return;
    }
    stopVoice();
    setDraft("");
    setPastedBlocks([]);
    const atts = pending.map((p) => p.att);
    pending.forEach((p) => URL.revokeObjectURL(p.preview));
    setPending([]);
    setAttachError("");
    onSend(t, atts);
  }

  async function addFiles(files: File[]) {
    if (readOnly) return;
    setAttachError("");
    let count = pending.length;
    for (const file of files) {
      const problem = validateFile(file.name, file.type, file.size, count);
      if (problem) {
        setAttachError(problem);
        continue;
      }
      count += 1;
      setUploading((n) => n + 1);
      try {
        const buf = await file.arrayBuffer();
        let bin = "";
        const bytes = new Uint8Array(buf);
        for (let i = 0; i < bytes.length; i += 0x8000)
          bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
        const { attachment } = await api.chatUploadAttachment(
          file.name, btoa(bin));
        setPending((prev) => [...prev, {
          att: attachment,
          preview: URL.createObjectURL(file),
        }]);
        if (attachment.note) setAttachError(attachment.note);
      } catch (e) {
        setAttachError(`${file.name}: ${errorMessage(e)}`);
      } finally {
        setUploading((n) => n - 1);
      }
    }
  }

  function removePending(id: string) {
    setPending((prev) => {
      prev.filter((p) => p.att.id === id)
        .forEach((p) => URL.revokeObjectURL(p.preview));
      return prev.filter((p) => p.att.id !== id);
    });
  }

  const voiceReason = voiceUnavailableReason();

  function stopVoice() {
    const rec = recog.current;
    recog.current = null;
    try { (rec?.abort ?? rec?.stop)?.call(rec); } catch { /* stopped */ }
    setListening(false);
  }

  function toggleVoice() {
    if (listening) {
      stopVoice();
      return;
    }
    if (document.hidden) return;
    const Ctor = speechCtor();
    if (!Ctor) return; // button is disabled with the reason instead
    setVoiceError("");
    const rec = new Ctor();
    rec.lang = navigator.language || "en-GB";
    rec.interimResults = true;
    rec.continuous = true;
    voiceBase.current = draft ? `${draft.replace(/\s+$/, "")} ` : "";
    rec.onresult = (e) => {
      let finalText = "";
      let interim = "";
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) finalText += r[0].transcript;
        else interim += r[0].transcript;
      }
      if (finalText)
        voiceBase.current += `${finalText.trim()} `;
      setDraft(voiceBase.current + interim);
    };
    rec.onerror = (e) => {
      setVoiceError(
        e.error === "not-allowed"
          ? "Microphone permission was denied."
          : `Dictation stopped (${e.error}).`);
      stopVoice();
    };
    rec.onend = () => {
      recog.current = null;
      setListening(false);
      setDraft(voiceBase.current.trimEnd());
    };
    recog.current = rec;
    try {
      rec.start();
      setListening(true);
    } catch {
      setVoiceError("Dictation could not start.");
      recog.current = null;
    }
  }

  /* Leaving the PWA stops composer dictation immediately; return
     does not reopen it, the mic button tap starts it again. */
  useEffect(() => {
    const stopOnExit = () => {
      const rec = recog.current;
      recog.current = null;
      try { (rec?.abort ?? rec?.stop)?.call(rec); } catch { /* noop */ }
      setListening(false);
    };
    const onVisibility = () => { if (document.hidden) stopOnExit(); };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", stopOnExit);
    document.addEventListener("freeze", stopOnExit);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", stopOnExit);
      document.removeEventListener("freeze", stopOnExit);
    };
  }, []);

  // Never leave the mic running past unmount/session switch.
  useEffect(() => () => {
    const rec = recog.current;
    recog.current = null;
    try { (rec?.abort ?? rec?.stop)?.call(rec); } catch { /* noop */ }
  }, []);

  const busy = session.status === "active";
  /* Busy indicator contract (all agents): while busy the spinner +
     current activity label are ALWAYS visible. The ambient window is
     separate and only ever shows real reasoning summary text — never
     a status fallback like a lone italic "Working…". */
  const lastUser = [...messages].reverse().find((m) => m.role === "user");
  const statusText = busyStatusText({
    events,
    sinceTs: lastUser ? toEpochSeconds(lastUser.ts) || 0 : 0,
    streaming,
    thinking,
    activity,
  });
  const ambientText = thinking;
  const hasAmbient = meaningfulThinking(thinking);

  useEffect(() => {
    if (!busy || !hasAmbient) {
      setThinkingOpen(false);
      return;
    }
    setThinkingOpen(true);
    if (thinkingTimer.current) clearTimeout(thinkingTimer.current);
    /* AmbientThinking adds its own collapse delay on top; together
       the window holds ~2.4s after thinking stops, never blinking. */
    thinkingTimer.current = setTimeout(() => setThinkingOpen(false), 900);
    return () => {
      if (thinkingTimer.current) clearTimeout(thinkingTimer.current);
    };
  }, [busy, thinking, hasAmbient]);

  // Per-session token/cost totals from provider-reported usage stored on
  // done events. Drafts and history rows have no owned usage: the header
  // shows an honest dash. Refetch when a turn finishes (busy flips off).
  useEffect(() => {
    if (session.draft || session.source === "history") {
      setUsage(null);
      return;
    }
    let live = true;
    api.chatUsage(session.id)
      .then((r) => { if (live) setUsage(r.usage); })
      .catch(() => { if (live) setUsage(null); });
    return () => { live = false; };
  }, [session.id, session.draft, session.source, busy]);
  // A discovered transcript that cannot be resumed is display-only. Those
  // that can be resumed are adopted by the backend on first send.
  const readOnly = session.resumable === false;
  const otherAgents = agents.filter((a) => a.name !== session.agent);
  // Only the trailing window is rendered; older turns load on demand.
  const hidden = Math.max(0, messages.length - shown);
  const visible = hidden > 0 ? messages.slice(hidden) : messages;
  // Earliest VISIBLE message time, not visible[0]: stored order can put
  // the assistant row first (queued send), and keying off it filtered
  // out every tool event of the turn.
  const firstTsRaw = visible.length
    ? Math.min(...visible.map((m) => toEpochSeconds(m.ts) || Infinity))
    : 0;
  const firstTs = Number.isFinite(firstTsRaw) ? firstTsRaw : 0;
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
    [visible, events, firstTs],
  );

  // Stable handlers for MessageRow: parent callbacks arrive inline,
  // and busting the rendered memo per render would rebuild the trail.
  const editRef = useRef(onEditMessage);
  editRef.current = onEditMessage;
  const retryRef = useRef(onRetryMessage);
  retryRef.current = onRetryMessage;
  const stableEdit = useCallback(
    (mid: string, text: string) => editRef.current(mid, text), []);
  const stableRetry = useCallback(
    (mid: string) => retryRef.current(mid), []);
  const canModifyBase = !readOnly && !session.draft &&
    session.source !== "history";
  const rendered = useMemo(
    () => {
      const indexOf = new Map(messages.map((m, i) => [m.id, i]));
      return items.map((it) => {
        if (it.kind === "msg") {
          const idx = indexOf.get(it.msg.id) ?? messages.length - 1;
          return (
            <MessageRow
              key={it.key}
              msg={it.msg}
              agent={session.agent}
              canModify={canModifyBase && typeof it.msg.id === "string" && !it.msg.id.startsWith("u-")}
              laterCount={Math.max(0, messages.length - idx - 1)}
              hasPrecedingUser={messages
                .slice(0, idx).some((m) => m.role === "user")}
              onEdit={stableEdit}
              onRetry={stableRetry}
            />
          );
        }
        if (it.kind === "stack") return <ToolStack key={it.key} calls={it.calls} />;
        if (it.kind === "notice")
          return (
            <div key={it.key} className="chat-trail-row">
              <NoticeRow ev={it.ev} />
            </div>
          );
        if (it.kind === "error")
          return (
            <div key={it.key} className="chat-trail-row">
              <ErrorRow ev={it.ev} />
            </div>
          );
        return (
          <div key={it.key} className="chat-trail-row">
            <ActivityRow call={it.call} />
          </div>
        );
      });
    },
    [items, messages, session.agent, canModifyBase, stableEdit, stableRetry],
  );
  const busyBlock = busy ? (
    <div className="chat-busy" role="status" aria-label={statusText}
      data-testid="chat-busy">
      <AmbientThinking text={ambientText} open={thinkingOpen} />
      <div className="chat-thinking">
        <span className="chat-spin" aria-hidden="true" />
        <span className="chat-thinking-label">{statusText}</span>
        {queued > 0 && (
          <span className="chat-queued-chip">
            {queued} queued — sends next
          </span>
        )}
      </div>
    </div>
  ) : null;
  return (
    <div className="chat-conv">
      <div className="chat-conv-head">
        {/* One compact line: the session title lives in the tab (it was
            repeated in tab + header + greeting). Status, the routing
            model picker and usage are what the header earns. */}
        <AgentIcon agent={session.agent} size={16} />
        <span className="sr-only">{session.title}</span>
        <span
          className="chat-pill"
          style={{ color: statusColor(session.status) }}
        >
          {statusLabel(session.status)}
        </span>
        {usage?.has_usage ? (
          <span
            className="chat-usage mono"
            title={
              `${usage.input_tokens.toLocaleString()} input tokens` +
              (usage.cache_read_tokens
                ? ` (${usage.cache_read_tokens.toLocaleString()} cache read)`
                : "") +
              `, ${usage.output_tokens.toLocaleString()} output tokens` +
              ` over ${usage.turns} reported turn${usage.turns === 1 ? "" : "s"}` +
              (usage.cost_usd != null
                ? `, provider-reported cost $${usage.cost_usd.toFixed(4)}`
                : ", cost not reported by this provider")
            }
          >
            {fmtTokens(usage.input_tokens)} in ·{" "}
            {fmtTokens(usage.output_tokens)} out
            {usage.cost_usd != null &&
              ` · $${usage.cost_usd < 0.01
                ? usage.cost_usd.toFixed(4)
                : usage.cost_usd.toFixed(2)}`}
          </span>
        ) : null}
        {session.history && <span className="chat-conv-tag">from history</span>}
        {session.draft && <span className="chat-conv-tag">new chat</span>}
        <div className="chat-conv-actions">
          {isAtlas && (
            <span className="atlas-conv-actions" role="group" aria-label="Atlas Operator">
              <button type="button" className="chat-hbtn chat-hbtn-ic"
                aria-label="Voice call with Atlas" title="Voice call" data-atlas-call
                onClick={() => {
                  setCallFloor({
                    floorId: messages[messages.length - 1]?.id ?? "",
                    streamingAtEntry: Boolean(streaming),
                  });
                  setCallOpen(true);
                }}>
                <Phone size={15} strokeWidth={1.75} aria-hidden="true" />
              </button>
              <button type="button" className="chat-hbtn chat-hbtn-ic"
                aria-label="Delegation board" title="Delegation board"
                onClick={() => setOperatorView("board")}>
                <KanbanSquare size={15} strokeWidth={1.75} aria-hidden="true" />
              </button>
              <button type="button" className="chat-hbtn chat-hbtn-ic"
                aria-label="Atlas memory" title="Memory"
                onClick={() => setOperatorView("memory")}>
                <BrainCircuit size={15} strokeWidth={1.75} aria-hidden="true" />
              </button>
              <button type="button" className="chat-hbtn chat-hbtn-ic"
                aria-label="Operator settings: brain, caps, kill switch"
                title="Brain, caps, kill switch"
                onClick={() => setOperatorView("settings")}>
                <Settings2 size={15} strokeWidth={1.75} aria-hidden="true" />
              </button>
            </span>
          )}
          <div className="chat-menu-wrap">
            <button
              className="chat-hbtn chat-hbtn-ic"
              onClick={() => { setMoreMenu(false); setSessionMenu((v) => !v); }}
              aria-label="Session options"
              aria-haspopup="menu"
              aria-expanded={sessionMenu}
            >
              <MoreHorizontal size={16} strokeWidth={1.75} />
            </button>
            <Menu
              open={sessionMenu}
              onClose={() => setSessionMenu(false)}
              items={
                session.draft
                  ? [
                      {
                        label: "Stop current turn",
                        onClick: onCancel,
                        disabled: true,
                      },
                    ]
                  : [
                      { label: "Rename session", onClick: onRename },
                      {
                        label: "Stop current turn",
                        onClick: onCancel,
                        disabled: !busy,
                      },
                      { label: "Delete session", onClick: onDelete, danger: true },
                    ]
              }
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
        <div className={`chat-messages-inner${rendered.length > 60 ? " virtualised" : ""}`}>
        {messages.length === 0 && !streaming && events.length === 0 && (
          <Greeting
            agent={session.agent}
            display={session.display}
            user={user}
            sessionId={session.id}
            onPick={(text) => {
              setDraft(text);
              requestAnimationFrame(() => ta.current?.focus());
            }}
          />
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
        {busyBlock}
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
        </div>
      </div>

      {visibleApprovals.length > 0 && (
        <div className="approval-stack">
          {visibleApprovals.map((a) => (
            <ApprovalCard
              key={a.id}
              sessionId={session.id}
              approval={a}
              onResolved={onApprovalResolved}
              onResolveFailed={onApprovalResolveFailed}
            />
          ))}
        </div>
      )}
      {approvalNote && (
        <div className="approval-note" role="status">{approvalNote}</div>
      )}

      <div className="chat-composer">
        <div
          className={`chat-composer-box ${dragOver ? "drag-over" : ""}`}
          onDragOver={(e) => {
            if (e.dataTransfer.types.includes("Files")) {
              e.preventDefault();
              setDragOver(true);
            }
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragOver(false);
            const files = Array.from(e.dataTransfer.files || []);
            if (files.length) void addFiles(files);
          }}
        >
          {(pending.length > 0 || uploading > 0) && (
            <div className="chat-attach-row">
              {pending.map(({ att, preview }) => (
                <div key={att.id} className="chat-attach-chip" title={att.name}>
                  {att.kind === "video" ? (
                    <video src={preview} muted preload="metadata" />
                  ) : (
                    <img src={preview} alt={att.name} />
                  )}
                  <span className="chat-attach-name">
                    {att.kind === "video"
                      ? `${att.name} · ${att.frames} frame${att.frames === 1 ? "" : "s"}`
                      : att.name}
                  </span>
                  <button
                    type="button"
                    className="chat-attach-remove"
                    onClick={() => removePending(att.id)}
                    aria-label={`Remove ${att.name}`}
                    title="Remove attachment"
                  >
                    <X size={12} strokeWidth={2} />
                  </button>
                </div>
              ))}
              {uploading > 0 && (
                <span className="chat-attach-uploading">
                  <span className="chat-spin" /> Uploading…
                </span>
              )}
            </div>
          )}
          {isAtlas && (voice.phase !== "idle" || voice.error || voice.note || showMicNote) && (
            <div className="chat-composer-note atlas-voice-note" role="status" aria-live="polite">
              <span>
                {voice.phase === "recording" &&
                  `Listening… ${voice.seconds}s — release to send.`}
                {voice.phase === "dictating" &&
                  `Dictating (browser speech)… ${voice.seconds}s${voice.interim ? ` — “${voice.interim}”` : ""}`}
                {voice.phase === "transcribing" && "Transcribing…"}
                {voice.phase === "speaking" && "Atlas is speaking."}
                {voice.phase === "idle" && (voice.error || voice.note ||
                  (showMicNote ? MIC_IOS_NOTE : ""))}
              </span>
              {voice.phase === "speaking" && (
                <button type="button" className="chat-link" onClick={voice.stopSpeaking}>
                  Stop speaking
                </button>
              )}
              {(voice.phase === "recording" || voice.phase === "dictating") && (
                <button type="button" className="chat-link" onClick={voice.cancelCapture}>
                  Cancel
                </button>
              )}
              {showMicNote && voice.phase === "idle" && !voice.error && (
                <button type="button" className="chat-link"
                  onClick={() => { markMicNoteSeen(); setShowMicNote(false); }}>
                  Got it
                </button>
              )}
              {(voice.error || voice.note) && voice.phase === "idle" && (
                <button type="button" className="chat-link" onClick={voice.clearError}>
                  Dismiss
                </button>
              )}
            </div>
          )}
          {(attachError || voiceError || listening) && (
            <div
              className={`chat-composer-note ${listening ? "listening" : ""}`}
              role="status"
            >
              {listening
                ? "Listening… speak now, tap the mic again to stop. Text stays editable before sending."
                : voiceError || attachError}
            </div>
          )}
          <Composer
            value={draft}
            onChange={setDraft}
            onSend={submit}
            busy={readOnly}
            inputRef={ta}
            onPasteFiles={(files) => void addFiles(files)}
            pastedBlocks={pastedBlocks}
            onPastedBlocksChange={setPastedBlocks}
            placeholder={
              readOnly
                ? "This transcript is read-only"
                : isAtlas
                  ? "Ask Atlas, or tell it what to delegate…"
                  : `Message ${session.display || session.agent}…`
            }
            title="Type / for agents, skills and plugins"
          />
          {moreMenu && (
            <div className="chat-composer-overflow" role="group" aria-label="More composer actions">
              <FolderPicker
                cwd={session.cwd || ""}
                onChange={onFolderChange}
                disabled={readOnly}
              />
              {!isAtlas && <EffortSelect session={session} disabled={readOnly} />}
              <button
                type="button"
                className="chat-overflow-btn"
                onClick={() => { setMoreMenu(false); onQuickTerminal(); }}
                title="Open a new terminal"
              >
                <SquareTerminal size={14} strokeWidth={1.75} /> <span>Terminal</span>
              </button>
              {otherAgents.map((a) => (
                <button
                  key={a.name}
                  type="button"
                  className="chat-overflow-btn"
                  disabled={!a.installed}
                  title={a.configured ? "routed" : a.installed ? "not configured" : "not installed"}
                  onClick={() => { setMoreMenu(false); onSwitchAgent(a.name); }}
                >
                  <ArrowLeftRight size={14} strokeWidth={1.75} />
                  <span>Switch to {a.display}</span>
                </button>
              ))}
            </div>
          )}
          <div className="chat-composer-bar">
            <div className={`chat-quick ${quickFade.fadeClass}`} ref={quickFade.ref} onScroll={quickFade.onScroll}>
              <button
                type="button"
                className="chat-attach-btn"
                onClick={() => fileInput.current?.click()}
                disabled={readOnly}
                title={`Attach image or video. ${capabilityNote(session.agent)}`}
                aria-label="Attach image or video"
              >
                <Plus size={17} strokeWidth={1.75} aria-hidden="true" />
              </button>
              <input
                ref={fileInput}
                type="file"
                accept={ACCEPT}
                multiple
                hidden
                onChange={(e) => {
                  const files = Array.from(e.target.files || []);
                  e.target.value = "";
                  if (files.length) void addFiles(files);
                }}
              />
              {isAtlas ? (
                <BrainPill lane="voice" pin={session.model || ""} onPinChange={onModelChange} />
              ) : (
                <ModelPicker agent={session.agent} sessionModel={session.model}
                  onModelChange={onModelChange} />
              )}
              <PermissionsButton
                agent={session.agent}
                mode={normalizeMode(session.permission_mode)}
                onChange={onPermissionChange}
                disabled={readOnly}
              />
              {onShortcuts && (
                <button
                  type="button"
                  className="chat-overflow-toggle"
                  onClick={onShortcuts}
                  title="Keyboard shortcuts (?)"
                  aria-label="Keyboard shortcuts"
                >
                  <Keyboard size={16} strokeWidth={1.75} aria-hidden="true" />
                </button>
              )}
              <button
                type="button"
                className="chat-overflow-toggle"
                onClick={() => setMoreMenu((v) => !v)}
                aria-expanded={moreMenu}
                title="More: folder, effort, terminal, switch agent"
                aria-label="More composer actions: folder, effort, terminal and switch agent"
              >
                <MoreHorizontal size={16} strokeWidth={1.75} aria-hidden="true" />
              </button>
            </div>
            <div className="chat-composer-right">
              {isAtlas ? (
                <PushToTalk voice={voice} disabled={readOnly} size={16} />
              ) : (
              <button
                type="button"
                onClick={toggleVoice}
                disabled={readOnly || !!voiceReason}
                className={`chat-mic-btn ${listening ? "chat-mic-live" : ""}`}
                title={
                  voiceReason ||
                  (listening
                    ? "Stop dictation"
                    : "Dictate with your voice (browser speech recognition; text stays editable)")
                }
                aria-label={listening ? "Stop dictation" : "Dictate with your voice"}
                aria-pressed={listening}
              >
                {listening
                  ? <Square size={15} strokeWidth={1.75} aria-hidden="true" />
                  : <Mic size={16} strokeWidth={1.75} aria-hidden="true" />}
              </button>
              )}
              {busy && (
                <button
                  className="chat-send stop"
                  onClick={onCancel}
                  aria-label="Stop current turn"
                  title="Stop current turn (queued messages still send next)"
                >
                  <span className="chat-stop-sq" />
                </button>
              )}
              <button
                className="chat-send"
                onClick={submit}
                disabled={(!draft.trim() && !pending.length && !pastedBlocks.length) || readOnly || uploading > 0}
                aria-label={proxyDown ? "Send (proxy stopped — start it first)" : busy ? "Queue message — sends when current turn finishes" : "Send message"}
                title={readOnly ? "This transcript is read-only" : proxyDown ? "Proxy stopped — start it from the banner above" : busy ? "Queue — sends next" : "Send"}
              >
                <ArrowUp size={17} strokeWidth={2} aria-hidden="true" />
              </button>
            </div>
          </div>
        </div>
      </div>
      {operatorView && (
        <OperatorPanel
          view={operatorView}
          onView={setOperatorView}
          onClose={() => {
            setOperatorView(null);
            setVoiceReplies(loadLocalSettings().voice_replies);
          }}
          onSelectSession={onSelectSession}
        />
      )}
      {callOpen && isAtlas && (
        <VoiceCall
          voice={voice}
          busy={busy}
          activity={activity}
          userCaption={callCaptions(
            messages, callFloor?.floorId ?? null, streaming,
            callFloor?.streamingAtEntry ?? false).userCaption}
          assistantCaption={callCaptions(
            messages, callFloor?.floorId ?? null, streaming,
            callFloor?.streamingAtEntry ?? false).assistantCaption}
          taskChip={busy && !visibleApprovals.length
            ? activity || "Atlas is working…"
            : ""}
          sessionId={session.id}
          approvals={visibleApprovals}
          approvalNote={approvalNote}
          onApprovalResolved={onApprovalResolved}
          onApprovalResolveFailed={onApprovalResolveFailed}
          pin={session.model || ""}
          onPinChange={onModelChange}
          speakerOn={callSpeakerOn}
          onSpeakerChange={(on) => {
            setCallSpeakerOn(on);
            if (!on) voice.stopSpeaking();
          }}
          onInterrupt={() => {
            voiceTurnAfter.current = null;
            spokenUpTo.current = 0;
            voice.stopSpeaking();
            if (busy) onCancel();
          }}
          onClose={() => setCallOpen(false)}
        />
      )}
    </div>
  );
}
