import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { MicOff, PhoneOff } from "lucide-react";
import atlasLogo from "../../../assets/atlas-logo.png";
import BrainPill from "./BrainPill";
import PushToTalk from "./PushToTalk";
import { MIC_IOS_NOTE } from "./operator";
import { isIOS, type OperatorVoice } from "./useOperatorVoice";

/* Realtime call screen (Phase 4 UI over the cascaded pipeline):
   orb + waveform + live captions + task chip. Tap the orb (or the
   stop button) to interrupt — speech stops instantly and a running
   turn is cancelled. Hold-to-talk is the same PTT as the composer;
   captions are the same transcript, never a separate silo. */
const BARS = [14, 26, 42, 30, 52, 36, 22, 46, 58, 34, 24, 44, 28, 16];

export default function VoiceCall({
  voice,
  busy,
  activity,
  userCaption,
  assistantCaption,
  taskChip,
  onInterrupt,
  onClose,
}: {
  voice: OperatorVoice;
  busy: boolean;
  activity: string;
  userCaption: string;
  assistantCaption: string;
  taskChip: string;
  onInterrupt: () => void;
  onClose: () => void;
}) {
  const [muted, setMuted] = useState(false);
  const closeRef = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKey);
    };
  }, [onClose]);

  const state =
    voice.phase === "recording" || voice.phase === "dictating"
      ? "Listening"
      : voice.phase === "transcribing"
        ? "Transcribing"
        : voice.phase === "speaking"
          ? "Speaking — tap orb to interrupt"
          : busy
            ? activity || "Thinking"
            : muted
              ? "Muted"
              : "Hold to talk";

  const end = () => {
    voice.cancelCapture();
    voice.stopSpeaking();
    onClose();
  };

  return createPortal(
    <div className="atlas-call" role="dialog" aria-modal="true" aria-label="Atlas voice call">
      <div className="atlas-call-top">
        <BrainPill lane="voice" />
      </div>
      <div className="atlas-call-state" role="status" aria-live="polite">
        {state}
        {(voice.phase === "recording" || voice.phase === "dictating") &&
          ` · ${voice.seconds}s`}
      </div>
      <button
        type="button"
        className={`atlas-orb-wrap ${voice.phase} ${busy ? "busy" : ""}`}
        aria-label={
          voice.phase === "speaking" || busy
            ? "Interrupt Atlas"
            : "Atlas operator orb"
        }
        title={voice.phase === "speaking" || busy ? "Tap to interrupt" : undefined}
        onClick={() => {
          if (voice.phase === "speaking" || busy) onInterrupt();
        }}
      >
        <span className="atlas-ring" aria-hidden="true" />
        <span className="atlas-ring r2" aria-hidden="true" />
        <span className="atlas-ring r3" aria-hidden="true" />
        <img className="atlas-orb agent-logo" src={atlasLogo} alt="" aria-hidden="true" draggable={false} />
      </button>
      <h2 className="atlas-call-title">Atlas Operator</h2>

      <div
        className={`atlas-wave ${voice.phase} ${busy ? "busy" : ""}`}
        aria-hidden="true"
      >
        {BARS.map((h, i) => (
          <i
            key={i}
            style={{
              height: `${Math.round(
                voice.phase === "recording"
                  ? 8 + h * (0.25 + voice.level)
                  : h,
              )}px`,
              animationDelay: `${i * 70}ms`,
            }}
          />
        ))}
      </div>

      <div className="atlas-captions" aria-live="polite">
        {voice.interim ? (
          <p><span>You:</span> “{voice.interim}”</p>
        ) : userCaption ? (
          <p><span>You:</span> “{userCaption}”</p>
        ) : null}
        {assistantCaption && <p className="atlas-caption-atlas">{assistantCaption}</p>}
        {!userCaption && !assistantCaption && !voice.interim && (
          <p className="atlas-caption-dim">
            Ask what your agents are doing, or tell Atlas what to delegate.
          </p>
        )}
      </div>

      {taskChip && (
        <div className="atlas-task-chip" role="status">
          <span className="atlas-brain-dot free" aria-hidden="true" />
          {taskChip}
        </div>
      )}
      {(voice.error || voice.note) && (
        <div className="atlas-call-note" role="alert">
          {voice.error || voice.note}
        </div>
      )}
      {isIOS() && <p className="atlas-call-ios">{MIC_IOS_NOTE}</p>}

      <div className="atlas-call-btns">
        <div className="atlas-call-btn-wrap">
          <button
            type="button"
            className={`atlas-call-btn ${muted ? "muted" : ""}`}
            aria-label={muted ? "Unmute microphone" : "Mute microphone"}
            aria-pressed={muted}
            onClick={() => {
              setMuted((m) => !m);
              if (!muted) voice.cancelCapture();
            }}
          >
            <MicOff size={20} strokeWidth={1.75} aria-hidden="true" />
          </button>
          <span>{muted ? "Unmute" : "Mute"}</span>
        </div>
        <div className="atlas-call-btn-wrap">
          <PushToTalk
            voice={voice}
            disabled={muted}
            size={24}
            className="atlas-call-ptt"
            label="Hold to talk"
          />
          <span>Hold to talk</span>
        </div>
        <div className="atlas-call-btn-wrap">
          <button
            ref={closeRef}
            type="button"
            className="atlas-call-btn end"
            aria-label="End voice call"
            onClick={end}
          >
            <PhoneOff size={22} strokeWidth={1.75} aria-hidden="true" />
          </button>
          <span>End</span>
        </div>
      </div>
    </div>,
    document.body,
  );
}
