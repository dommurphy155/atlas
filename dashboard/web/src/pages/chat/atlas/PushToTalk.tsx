import { useRef } from "react";
import { Mic, Square } from "lucide-react";
import type { OperatorVoice } from "./useOperatorVoice";

/* Hold-to-talk button: press and hold to record, release to send.
   A quick tap (<350ms) latches recording on until the next tap, so
   it also works as tap-to-talk for anyone who can't hold. Keyboard:
   hold Space/Enter the same way. While Atlas is speaking the button
   becomes tap-to-stop. */
export default function PushToTalk({
  voice,
  disabled,
  size = 16,
  className = "",
  label,
}: {
  voice: OperatorVoice;
  disabled?: boolean;
  size?: number;
  className?: string;
  label?: string;
}) {
  const downAt = useRef(0);
  const latched = useRef(false);
  const capturing = voice.phase === "recording" || voice.phase === "dictating";
  const speaking = voice.phase === "speaking";
  const busy = voice.phase === "transcribing";

  const press = () => {
    if (disabled || busy) return;
    if (speaking) {
      voice.stopSpeaking();
      return;
    }
    if (capturing && latched.current) {
      latched.current = false;
      void voice.stopAndSend();
      return;
    }
    if (capturing) return;
    downAt.current = Date.now();
    latched.current = false;
    void voice.start();
  };

  const release = () => {
    if (!capturing || latched.current) return;
    if (Date.now() - downAt.current < 350) {
      latched.current = true; // tap-to-talk latch
      return;
    }
    void voice.stopAndSend();
  };

  const text = speaking
    ? "Stop Atlas speaking"
    : capturing
      ? "Listening — release to send, tap to stop"
      : busy
        ? "Transcribing…"
        : label || "Hold to talk to Atlas (or tap, speak, tap again)";

  return (
    <button
      type="button"
      className={`atlas-ptt ${capturing ? "live" : ""} ${speaking ? "speaking" : ""} ${className}`}
      disabled={disabled || busy}
      aria-label={text}
      aria-pressed={capturing}
      title={text}
      onPointerDown={(e) => {
        e.preventDefault();
        press();
      }}
      onPointerUp={(e) => {
        e.preventDefault();
        release();
      }}
      onPointerLeave={() => {
        if (capturing && !latched.current && Date.now() - downAt.current >= 350)
          void voice.stopAndSend();
      }}
      onPointerCancel={() => {
        if (capturing && !latched.current) voice.cancelCapture();
      }}
      onKeyDown={(e) => {
        if ((e.key === " " || e.key === "Enter") && !e.repeat) {
          e.preventDefault();
          press();
        }
      }}
      onKeyUp={(e) => {
        if (e.key === " " || e.key === "Enter") {
          e.preventDefault();
          release();
        }
      }}
      onContextMenu={(e) => e.preventDefault()}
    >
      {capturing || speaking ? (
        <Square size={size - 1} strokeWidth={1.75} aria-hidden="true" />
      ) : (
        <Mic size={size} strokeWidth={1.75} aria-hidden="true" />
      )}
      {capturing && (
        <span className="atlas-ptt-level" aria-hidden="true">
          <i style={{ transform: `scaleX(${0.15 + voice.level * 0.85})` }} />
        </span>
      )}
    </button>
  );
}
