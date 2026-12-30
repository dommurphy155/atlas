import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Bug, Mic, MicOff, Phone, PhoneOff } from "lucide-react";
import atlasLogo from "../../../assets/atlas-logo.png";
import BrainPill from "./BrainPill";
import PushToTalk from "./PushToTalk";
import { MIC_IOS_NOTE } from "./operator";
import { isIOS, unlockAudio, unlockSpeech, type OperatorVoice } from "./useOperatorVoice";

/* Hands-free call screen: opening it starts the call (one mic
   permission tap), then just talk — silence ends your turn, Atlas
   speaks the reply, talking over Atlas interrupts it. Hold-to-talk
   is a toggle for noisy rooms. Captions are the same transcript as
   the chat, never a separate silo. */
const DEBUG_KEY = "atlas.operator.voiceDebug.v1";
const BARS = [14, 26, 42, 30, 52, 36, 22, 46, 58, 34, 24, 44, 28, 16];

export default function VoiceCall({
  voice,
  busy,
  activity,
  userCaption,
  assistantCaption,
  taskChip,
  pin,
  onPinChange,
  onInterrupt,
  onClose,
}: {
  voice: OperatorVoice;
  busy: boolean;
  activity: string;
  userCaption: string;
  assistantCaption: string;
  taskChip: string;
  pin: string;
  onPinChange: (pin: string) => void;
  onInterrupt: () => void;
  onClose: () => void;
}) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const [debugOn, setDebugOn] = useState(() => {
    try { return localStorage.getItem(DEBUG_KEY) === "1"; }
    catch { return false; }
  });
  const toggleDebug = () => {
    setDebugOn((on) => {
      try { localStorage.setItem(DEBUG_KEY, on ? "0" : "1"); }
      catch { /* best-effort */ }
      return !on;
    });
  };
  const dbg = voice.debug;
  const voiceRef = useRef(voice);
  voiceRef.current = voice;

  useEffect(() => {
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    // Opening the call screen is the permission tap.
    void voiceRef.current.startCall();
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKey);
      voiceRef.current.endCall();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const handsFree = voice.mode === "handsfree";
  const state = !voice.callActive
    ? voice.micState === "denied"
      ? "Microphone blocked"
      : "Tap Start call"
    : voice.muted
      ? "Muted"
      : voice.phase === "recording" || voice.phase === "dictating"
        ? "Listening — just talk"
        : voice.phase === "transcribing"
          ? "Transcribing…"
          : voice.phase === "speaking"
            ? "Speaking — talk to interrupt"
            : busy
              ? activity || "Thinking — talk to redirect"
              : handsFree
                ? "Listening — just talk"
                : "Hold to talk";

  const end = () => {
    voice.endCall();
    onClose();
  };

  return createPortal(
    <div className="atlas-call" role="dialog" aria-modal="true" aria-label="Atlas voice call">
      <div className="atlas-call-top">
        <BrainPill lane="voice" pin={pin} onPinChange={onPinChange} />
        <button
          type="button"
          className={`atlas-call-debug-toggle ${debugOn ? "on" : ""}`}
          aria-label="Toggle voice debug overlay"
          aria-pressed={debugOn}
          title="Voice debug"
          onClick={toggleDebug}
        >
          <Bug size={16} strokeWidth={1.75} aria-hidden="true" />
        </button>
      </div>
      {debugOn && (
        <div className="atlas-call-debug" aria-label="Voice debug">
          <div>phase {dbg.phase} · atlas {dbg.atlasState}{busy ? " · busy" : ""}</div>
          <div>
            level {dbg.level.toFixed(3)} · floor {dbg.floor.toFixed(3)} ·
            threshold {dbg.threshold.toFixed(3)}
          </div>
          <div>last VAD {dbg.lastEvent} · capture {dbg.capture}</div>
          <div>mic {dbg.micSettings || "?"} · {dbg.sampleRate || "?"}Hz</div>
          <div>interim “{dbg.interim || voice.interim || "—"}”</div>
          <div>final “{dbg.finalTranscript || "—"}”</div>
        </div>
      )}
      <div className="atlas-call-state" role="status" aria-live="polite">
        {state}
        {(voice.phase === "recording" || voice.phase === "dictating") &&
          voice.seconds > 0 &&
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
          unlockSpeech();
          unlockAudio();
          if (voice.phase === "speaking" || busy) onInterrupt();
          else if (!voice.callActive) void voice.startCall();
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
                voice.phase === "recording" || voice.phase === "listening"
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
            {handsFree
              ? "Just talk — ask what your agents are doing, or tell Atlas what to delegate. Pause and Atlas answers."
              : "Hold the mic, speak, let go. Ask what your agents are doing, or tell Atlas what to delegate."}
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

      <div
        className="atlas-call-mode"
        role="group"
        aria-label="Voice mode"
      >
        <button
          type="button"
          aria-pressed={handsFree}
          className={handsFree ? "on" : ""}
          onClick={() => voice.setMode("handsfree")}
        >
          Hands-free
        </button>
        <button
          type="button"
          aria-pressed={!handsFree}
          className={!handsFree ? "on" : ""}
          onClick={() => voice.setMode("ptt")}
        >
          Hold to talk
        </button>
      </div>

      <div className="atlas-call-btns">
        <div className="atlas-call-btn-wrap">
          <button
            type="button"
            className={`atlas-call-btn ${voice.muted ? "muted" : ""}`}
            aria-label={voice.muted ? "Unmute microphone" : "Mute microphone"}
            aria-pressed={voice.muted}
            disabled={!voice.callActive}
            onClick={() => voice.setMuted(!voice.muted)}
          >
            {voice.muted
              ? <MicOff size={20} strokeWidth={1.75} aria-hidden="true" />
              : <Mic size={20} strokeWidth={1.75} aria-hidden="true" />}
          </button>
          <span>{voice.muted ? "Unmute" : "Mute"}</span>
        </div>
        {!voice.callActive ? (
          <div className="atlas-call-btn-wrap">
            <button
              type="button"
              className="atlas-call-btn start"
              aria-label="Start call"
              onClick={() => void voice.startCall()}
            >
              <Phone size={22} strokeWidth={1.75} aria-hidden="true" />
            </button>
            <span>Start call</span>
          </div>
        ) : !handsFree ? (
          <div className="atlas-call-btn-wrap">
            <PushToTalk
              voice={voice}
              disabled={voice.muted}
              size={24}
              className="atlas-call-ptt"
              label="Hold to talk"
            />
            <span>Hold to talk</span>
          </div>
        ) : null}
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
