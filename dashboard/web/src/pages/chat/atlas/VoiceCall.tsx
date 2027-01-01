import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  Bug, ChevronDown, Maximize2, Mic, MicOff, Phone, PhoneOff,
  Volume2, VolumeX,
} from "lucide-react";
import atlasLogo from "../../../assets/atlas-logo.png";
import atlasLogo360 from "../../../assets/atlas-logo-360.png";
import atlasLogo512 from "../../../assets/atlas-logo-512.png";
import atlasLogo720 from "../../../assets/atlas-logo-720.png";
const atlasLogoSrcSet = `${atlasLogo360} 360w, ${atlasLogo512} 512w, ${atlasLogo720} 720w`;
import BrainPill from "./BrainPill";
import ApprovalCard, { type Approval } from "../ApprovalCard";
import PushToTalk from "./PushToTalk";
import {
  MIC_IOS_NOTE, isFabDrag, parseFabDock, type FabDock,
} from "./operator";
import { smoothLevel } from "./speech";
import { isIOS, unlockAudio, unlockSpeech, type OperatorVoice } from "./useOperatorVoice";

/* Hands-free call screen: opening it starts the call (one mic
   permission tap), then just talk — silence ends your turn, Atlas
   speaks the reply, talking over Atlas interrupts it. Hold-to-talk
   is a toggle for noisy rooms. Captions are the same transcript as
   the chat, never a separate silo. */
const DEBUG_KEY = "atlas.operator.voiceDebug.v1";
const PIP_KEY = "atlas.operator.callPip.v1";
const PIP_W = 156;
const PIP_H = 232;
const PIP_MARGIN = 12;

function pipView() {
  const vv = window.visualViewport;
  return vv
    ? { x: vv.offsetLeft, y: vv.offsetTop, w: vv.width, h: vv.height }
    : { x: 0, y: 0, w: window.innerWidth, h: window.innerHeight };
}
function pipPosition(dock: FabDock) {
  const v = pipView();
  const travel = Math.max(0, v.h - PIP_H - PIP_MARGIN * 2);
  return {
    x: v.x + (dock.edge === "left"
      ? PIP_MARGIN
      : Math.max(PIP_MARGIN, v.w - PIP_W - PIP_MARGIN)),
    y: v.y + PIP_MARGIN + Math.min(1, Math.max(0, dock.offset)) * travel,
  };
}
function loadPipDock(): FabDock {
  try {
    const raw = localStorage.getItem(PIP_KEY);
    return parseFabDock(raw ? JSON.parse(raw) : { edge: "right", offset: 0.42 });
  } catch {
    return { edge: "right", offset: 0.42 };
  }
}
const BARS = [14, 26, 42, 30, 52, 36, 22, 46, 58, 34, 24, 44, 28, 16];

export default function VoiceCall({
  voice,
  busy,
  activity,
  userCaption,
  assistantCaption,
  taskChip,
  sessionId,
  approvals,
  approvalNote,
  onApprovalResolved,
  onApprovalResolveFailed,
  pin,
  onPinChange,
  speakerOn,
  onSpeakerChange,
  onInterrupt,
  onClose,
}: {
  voice: OperatorVoice;
  busy: boolean;
  activity: string;
  userCaption: string;
  assistantCaption: string;
  taskChip: string;
  sessionId: string;
  approvals: Approval[];
  approvalNote: string;
  onApprovalResolved: (approval: Approval, decision: string) => void;
  onApprovalResolveFailed: (approval: Approval, error: string) => void;
  pin: string;
  onPinChange: (pin: string) => void;
  speakerOn: boolean;
  onSpeakerChange: (on: boolean) => void;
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
  const busyRef = useRef(busy);
  busyRef.current = busy;
  const orbRef = useRef<HTMLButtonElement>(null);
  const pipOrbRef = useRef<HTMLButtonElement>(null);
  const pipRef = useRef<HTMLElement>(null);
  const [outLevel, setOutLevel] = useState(0);
  /* Minimised call (PiP): same component stays mounted, so mic,
     VAD, speech and approvals keep running while Dominic browses
     the dashboard. Only the surface shrinks to an edge-docked
     logo + speaker/mute/end controls. */
  const [minimised, setMinimised] = useState(false);
  const minimisedRef = useRef(false);
  minimisedRef.current = minimised;
  const [pipDock, setPipDock] = useState<FabDock>(loadPipDock);
  const pipDockRef = useRef(pipDock);
  pipDockRef.current = pipDock;
  const [pipPos, setPipPos] = useState(() => pipPosition(loadPipDock()));
  const pipPosRef = useRef(pipPos);
  pipPosRef.current = pipPos;
  const [pipSnapping, setPipSnapping] = useState(false);
  const pipDrag = useRef<{
    id: number; startX: number; startY: number;
    fromX: number; fromY: number; x: number; y: number; moved: boolean;
  } | null>(null);
  const suppressPipClickUntil = useRef(0);

  useEffect(() => {
    if (!minimised) return;
    const place = () => {
      if (!pipDrag.current) setPipPos(pipPosition(pipDockRef.current));
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("orientationchange", place);
    const vv = window.visualViewport;
    vv?.addEventListener("resize", place);
    vv?.addEventListener("scroll", place);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("orientationchange", place);
      vv?.removeEventListener("resize", place);
      vv?.removeEventListener("scroll", place);
    };
  }, [minimised]);

  const pipPointerDown = (e: React.PointerEvent<HTMLElement>) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    if ((e.target as Element).closest("[data-pip-control]")) return;
    pipDrag.current = {
      id: e.pointerId, startX: e.clientX, startY: e.clientY,
      fromX: pipPosRef.current.x, fromY: pipPosRef.current.y,
      x: pipPosRef.current.x, y: pipPosRef.current.y, moved: false,
    };
    /* Capture only once it is really a drag (below): capturing on
       pointerdown retargets the click to the section and the logo
       tap-to-expand never fires. */
  };
  const pipPointerMove = (e: React.PointerEvent<HTMLElement>) => {
    const d = pipDrag.current;
    if (!d || e.pointerId !== d.id) return;
    const coalesced = e.nativeEvent.getCoalescedEvents?.();
    const point = coalesced?.length ? coalesced[coalesced.length - 1] : e;
    const dx = point.clientX - d.startX;
    const dy = point.clientY - d.startY;
    if (!d.moved && !isFabDrag(dx, dy)) return;
    if (!d.moved) {
      d.moved = true;
      try { e.currentTarget.setPointerCapture(e.pointerId); }
      catch { /* noop */ }
      pipRef.current?.classList.remove("snapping");
      pipRef.current?.classList.add("dragging");
    }
    const v = pipView();
    d.x = Math.min(
      v.x + Math.max(PIP_MARGIN, v.w - PIP_W - PIP_MARGIN),
      Math.max(v.x + PIP_MARGIN, d.fromX + dx));
    d.y = Math.min(
      v.y + Math.max(PIP_MARGIN, v.h - PIP_H - PIP_MARGIN),
      Math.max(v.y + PIP_MARGIN, d.fromY + dy));
    /* Direct transform, no React state/rAF hop: 60fps like FAB. */
    if (pipRef.current)
      pipRef.current.style.transform =
        `translate3d(${d.x}px, ${d.y}px, 0)`;
  };
  const pipPointerUp = (e: React.PointerEvent<HTMLElement>) => {
    const d = pipDrag.current;
    if (!d || e.pointerId !== d.id) return;
    pipDrag.current = null;
    pipRef.current?.classList.remove("dragging");
    if (!d.moved) return;
    suppressPipClickUntil.current = Date.now() + 350;
    const v = pipView();
    const travel = Math.max(1, v.h - PIP_H - PIP_MARGIN * 2);
    const dock: FabDock = {
      edge: d.x + PIP_W / 2 < v.x + v.w / 2 ? "left" : "right",
      offset: Math.min(1, Math.max(0, (d.y - v.y - PIP_MARGIN) / travel)),
    };
    setPipDock(dock);
    try { localStorage.setItem(PIP_KEY, JSON.stringify(dock)); }
    catch { /* best-effort */ }
    setPipSnapping(true);
    setPipPos(pipPosition(dock));
    window.setTimeout(() => setPipSnapping(false), 320);
  };

  /* Static logo, reactive halo: the logo never scales or moves.
   * Mic level while Dominic talks / output level while Atlas
   * replies drives a purple-blue pulse ring around it via a CSS
   * variable (rAF + smoothing, no re-render per frame). Reduced
   * motion leaves a faint still ring. */
  useEffect(() => {
    const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
    let raf = 0;
    let level = 0;
    let last = performance.now();
    let lastOut = -1;
    const tick = (now: number) => {
      const v = voiceRef.current;
      const dt = now - last;
      last = now;
      let target = 0;
      if (!mq.matches) {
        if (v.phase === "speaking") target = v.outputLevel();
        else if (v.phase === "recording" || v.phase === "dictating" ||
                 v.phase === "listening")
          target = v.level;
        else if (busyRef.current)
          target = 0.14 + 0.08 * Math.sin(now / 620);
      }
      level = smoothLevel(level, target, dt);
      orbRef.current?.style.setProperty("--pulse", level.toFixed(3));
      pipOrbRef.current?.style.setProperty("--pulse", level.toFixed(3));
      if (v.phase === "speaking" && Math.abs(level - lastOut) > 0.03) {
        lastOut = level;
        setOutLevel(level);
      }
      raf = requestAnimationFrame(tick);
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, []);

  useEffect(() => {
    // Opening the call screen is the permission tap. Minimising
    // never unmounts this component, so the call keeps running.
    void voiceRef.current.startCall();
    return () => voiceRef.current.endCall();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (minimised) return;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    closeRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMinimised(true);
    };
    window.addEventListener("keydown", onKey);
    return () => {
      document.body.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKey);
    };
  }, [minimised]);

  const handsFree = voice.mode === "handsfree";
  const state = !voice.callActive
    ? voice.micState === "denied"
      ? "Microphone blocked"
      : "Tap Start call"
    : approvals.length
      ? "Waiting for approval — tap a choice"
      : voice.captureSilent
      ? voice.captureRecovering
        ? "Mic not picking up — reconnecting…"
        : "Mic not picking up — hold to talk to retry"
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

  if (minimised) {
    return createPortal(
      <section
        ref={pipRef}
        className={`atlas-call-pip${pipSnapping ? " snapping" : ""}`}
        style={{ transform: `translate3d(${pipPos.x}px, ${pipPos.y}px, 0)` }}
        role="dialog"
        aria-label="Atlas voice call, minimised"
        onPointerDown={pipPointerDown}
        onPointerMove={pipPointerMove}
        onPointerUp={pipPointerUp}
        onPointerCancel={pipPointerUp}
      >
        <button
          ref={pipOrbRef}
          type="button"
          className="atlas-call-pip-logo"
          aria-label="Expand Atlas call"
          title="Expand call — drag to move"
          onClick={() => {
            if (Date.now() < suppressPipClickUntil.current) return;
            setMinimised(false);
          }}
        >
          <span className="atlas-call-pip-pulse" aria-hidden="true" />
          <img src={atlasLogo} srcSet={atlasLogoSrcSet} sizes="220px" alt="" aria-hidden="true" draggable={false} />
          {approvals.length > 0 && (
            <span className="atlas-call-pip-badge" aria-label={`${approvals.length} approvals waiting`}>
              {approvals.length}
            </span>
          )}
        </button>
        <div className="atlas-call-pip-state" role="status">
          {approvals.length ? "Approval needed" : state}
        </div>
        <div className="atlas-call-pip-btns">
          <button
            type="button" data-pip-control
            className={`atlas-call-pip-btn${speakerOn ? "" : " off"}`}
            aria-label={speakerOn ? "Turn speaker off" : "Turn speaker on"}
            aria-pressed={speakerOn}
            onClick={() => onSpeakerChange(!speakerOn)}
          >
            {speakerOn
              ? <Volume2 size={19} strokeWidth={1.75} aria-hidden="true" />
              : <VolumeX size={19} strokeWidth={1.75} aria-hidden="true" />}
          </button>
          <button
            type="button" data-pip-control
            className={`atlas-call-pip-btn${voice.muted ? " off" : ""}`}
            aria-label={voice.muted ? "Unmute microphone" : "Mute microphone"}
            aria-pressed={voice.muted}
            disabled={!voice.callActive}
            onClick={() => voice.setMuted(!voice.muted)}
          >
            {voice.muted
              ? <MicOff size={19} strokeWidth={1.75} aria-hidden="true" />
              : <Mic size={19} strokeWidth={1.75} aria-hidden="true" />}
          </button>
          <button
            type="button" data-pip-control
            className="atlas-call-pip-btn end"
            aria-label="End voice call"
            onClick={end}
          >
            <PhoneOff size={19} strokeWidth={1.75} aria-hidden="true" />
          </button>
        </div>
        <button
          type="button" data-pip-control
          className="atlas-call-pip-expand"
          aria-label="Expand Atlas call"
          onClick={() => setMinimised(false)}
        >
          <Maximize2 size={13} strokeWidth={1.75} aria-hidden="true" />
          Expand
        </button>
      </section>,
      document.body,
    );
  }

  return createPortal(
    <div className={`atlas-call ${approvals.length ? "has-approval" : ""}`} role="dialog" aria-modal="true" aria-label="Atlas voice call">
      <div className="atlas-call-top">
        <button
          type="button"
          className="atlas-call-minimise"
          aria-label="Minimise call"
          title="Minimise — call keeps running"
          onClick={() => setMinimised(true)}
        >
          <ChevronDown size={18} strokeWidth={1.75} aria-hidden="true" />
        </button>
        <BrainPill lane="voice" pin={pin} onPinChange={onPinChange} />
        <button
          type="button"
          className={`atlas-call-speaker${speakerOn ? "" : " off"}`}
          aria-label={speakerOn ? "Turn speaker off" : "Turn speaker on"}
          aria-pressed={speakerOn}
          onClick={() => onSpeakerChange(!speakerOn)}
        >
          {speakerOn
            ? <Volume2 size={17} strokeWidth={1.75} aria-hidden="true" />
            : <VolumeX size={17} strokeWidth={1.75} aria-hidden="true" />}
        </button>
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
          <div>
            endpoint {dbg.endpointReason} · silence {dbg.endpointSilenceMs}/
            {dbg.endpointRequiredMs}ms · speech {dbg.endpointSpeechMs}ms ·
            pauses {dbg.pauses}
          </div>
          <div>
            partial age {dbg.partialAgeMs < 0 ? "—" : `${dbg.partialAgeMs}ms`} ·
            stable {dbg.partialStableMs < 0 ? "—" : `${dbg.partialStableMs}ms`}
          </div>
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
        ref={orbRef}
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
        <span className="atlas-orb-glow" aria-hidden="true" />
        <span className="atlas-orb-pulse" aria-hidden="true" />
        <span className="atlas-orb-pulse echo" aria-hidden="true" />
        {/* Circle barrier: logo contained, static size/position.
            Only the pulse rings around the frame react. */}
        <span className="atlas-orb-frame" aria-hidden="true">
          <img
            className="atlas-orb agent-logo"
            src={atlasLogo} srcSet={atlasLogoSrcSet} sizes="220px"
            alt=""
            aria-hidden="true"
            draggable={false}
          />
        </span>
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
                  : voice.phase === "speaking"
                    ? 8 + h * (0.25 + outLevel)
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

      {approvals.length > 0 && (
        <section className="atlas-call-approvals" aria-label="Approval needed">
          <div className="atlas-call-approval-head">
            <span>Approval needed</span>
            {approvals.length > 1 && (
              <span>{approvals.length} waiting — oldest first</span>
            )}
          </div>
          {/* One full card at a time: a decision vanishes it and the
              next queued approval takes its place. The call, mic and
              captions stay live underneath — no leaving the call to
              approve, and a spoken "yes" never decides a card. */}
          <ApprovalCard
            key={approvals[0].id}
            sessionId={sessionId}
            approval={approvals[0]}
            denyLabel="Decline"
            onResolved={onApprovalResolved}
            onResolveFailed={onApprovalResolveFailed}
          />
          <p className="atlas-call-approval-hint">
            Tap to decide — saying “yes” won’t approve this.
            {approvals.length > 1
              ? ` ${approvals.length - 1} more queued after this.`
              : ""}
          </p>
        </section>
      )}
      {approvalNote && (
        <div className="atlas-call-approval-note" role="status">
          {approvalNote}
        </div>
      )}
      {taskChip && approvals.length === 0 && (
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
              aria-label="Start call" data-atlas-call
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
