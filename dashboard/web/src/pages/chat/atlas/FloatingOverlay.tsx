import { useEffect, useRef, useState } from "react";
import { ArrowUp, X } from "lucide-react";
import atlasLogo from "../../../assets/atlas-logo.png";
import { speechCtor, type SpeechRecognitionLike } from "../attachments";
import BrainPill from "./BrainPill";
import { wakePhraseHeard } from "./operator";
import type { OperatorView } from "./OperatorPanel";

/* Floating operator overlay: summon Atlas from any chat without
   leaving it. Quick actions and the ask box route into the Atlas
   session (the parent owns sending); board/memory/settings open the
   operator panel. */
const QUICK = [
  "What's blocked?",
  "What are my agents doing?",
  "Summarise the latest work",
  "Delegate a task: ",
];

export default function FloatingOverlay({
  open,
  onOpenChange,
  onAsk,
  onOpenPanel,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAsk: (text: string) => void;
  onOpenPanel: (view: OperatorView) => void;
}) {
  const [draft, setDraft] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (open) inputRef.current?.focus();
  }, [open ]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onOpenChange(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onOpenChange]);

  if (!open)
    return (
      <button
        type="button"
        className="atlas-fab"
        aria-label="Open Atlas Operator overlay"
        title="Atlas Operator — ask, delegate, check what's blocked"
        onClick={() => onOpenChange(true)}
      >
        <img src={atlasLogo} alt="" aria-hidden="true" draggable={false} />
      </button>
    );

  const submit = () => {
    const text = draft.trim();
    if (!text) return;
    setDraft("");
    onOpenChange(false);
    onAsk(text);
  };

  return (
    <aside className="atlas-overlay" aria-label="Atlas Operator overlay">
      <header className="atlas-overlay-head">
        <img src={atlasLogo} alt="" aria-hidden="true" draggable={false} />
        <div>
          <h3>Atlas Operator</h3>
          <p>Ask, delegate, or check what's blocked</p>
        </div>
        <button
          type="button"
          className="chat-hbtn chat-hbtn-ic"
          aria-label="Close Atlas Operator overlay"
          onClick={() => onOpenChange(false)}
        >
          <X size={16} strokeWidth={1.75} aria-hidden="true" />
        </button>
      </header>
      <BrainPill lane="voice" onClick={() => { onOpenChange(false); onOpenPanel("settings"); }} />
      <div className="atlas-overlay-quick">
        {QUICK.map((q) => (
          <button
            key={q}
            type="button"
            onClick={() => {
              if (q.endsWith(": ")) {
                setDraft(q);
                inputRef.current?.focus();
              } else {
                onOpenChange(false);
                onAsk(q);
              }
            }}
          >
            {q.trim()}
          </button>
        ))}
      </div>
      <div className="atlas-overlay-links">
        <button type="button" className="chat-link" onClick={() => { onOpenChange(false); onOpenPanel("board"); }}>
          Delegation board
        </button>
        <button type="button" className="chat-link" onClick={() => { onOpenChange(false); onOpenPanel("memory"); }}>
          Memory
        </button>
        <button type="button" className="chat-link" onClick={() => { onOpenChange(false); onOpenPanel("settings"); }}>
          Brain &amp; caps
        </button>
      </div>
      <form
        className="atlas-overlay-ask"
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
      >
        <label className="sr-only" htmlFor="atlas-overlay-input">Ask Atlas</label>
        <input
          id="atlas-overlay-input"
          ref={inputRef}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder="Ask Atlas…"
        />
        <button
          type="submit"
          className="chat-send"
          disabled={!draft.trim()}
          aria-label="Ask Atlas"
        >
          <ArrowUp size={16} strokeWidth={2} aria-hidden="true" />
        </button>
      </form>
    </aside>
  );
}

/* Foreground wake word, opt-in only. Runs browser speech recognition
   ONLY while enabled and the page is visible; stops on hide, on
   disable, and the moment "Atlas" is heard. No background mic exists
   in a PWA — the settings copy says so plainly. */
export function useWakeWord(enabled: boolean, onWake: () => void): void {
  const onWakeRef = useRef(onWake);
  onWakeRef.current = onWake;

  useEffect(() => {
    if (!enabled) return;
    const Ctor = speechCtor();
    if (!Ctor) return;
    let stopped = false;
    let rec: SpeechRecognitionLike | null = null;
    let restartTimer = 0;

    const start = () => {
      if (stopped || document.hidden || rec) return;
      const r = new Ctor();
      rec = r;
      r.lang = navigator.language || "en-GB";
      r.interimResults = true;
      r.continuous = true;
      r.onresult = (e) => {
        for (let i = e.resultIndex; i < e.results.length; i++) {
          if (wakePhraseHeard(e.results[i][0].transcript)) {
            stop();
            onWakeRef.current();
            return;
          }
        }
      };
      r.onerror = () => {
        rec = null;
        schedule();
      };
      r.onend = () => {
        if (rec === r) rec = null;
        schedule();
      };
      try {
        r.start();
      } catch {
        rec = null;
        schedule();
      }
    };
    const schedule = () => {
      if (stopped) return;
      window.clearTimeout(restartTimer);
      restartTimer = window.setTimeout(start, 1200);
    };
    const stop = () => {
      const r = rec;
      rec = null;
      try { r?.stop(); } catch { /* noop */ }
    };
    const onVisibility = () => {
      if (document.hidden) stop();
      else start();
    };
    document.addEventListener("visibilitychange", onVisibility);
    start();
    return () => {
      stopped = true;
      window.clearTimeout(restartTimer);
      document.removeEventListener("visibilitychange", onVisibility);
      stop();
    };
  }, [enabled]);
}
