import { useEffect, useRef, useState } from "react";
import { speechCtor, type SpeechRecognitionLike } from "../attachments";
import {
  correctAgentNames, mergeWakeCommand, stripWakePrefix,
  wakeCommandFrom, wakeShouldFire,
} from "./operator";

/* Foreground wake word, ON by default, dashboard-wide.
 *
 * Default-on must not break first load: browsers refuse mic access
 * before a user gesture, and iOS grants it per launch only. So the
 * hook ARMS on load and starts recognition only after the first
 * pointer/key gesture — or immediately when mic permission is
 * already granted. It never prompts on load.
 *
 * Behaviour (Dominic dogfood): while merely listening for the wake
 * word the logo stays NORMAL — no spinner, no ring. Saying "Atlas"
 * does NOT open the menu/panel (clicking the logo does that); it
 * switches the logo to pulsing waves + slight enlarge ("capturing")
 * and the following words are taken as the command, in place:
 * "Atlas, check Claude" in one breath, or "Atlas" … "check
 * Claude". The command is handed to onCommand; Atlas's spoken
 * reply pulses the logo too ("speaking").
 *
 * Self-trigger guard: while Atlas is speaking / recording / in a
 * call (phase events from useOperatorVoice) recognition is stopped,
 * and a guard window after speech ends swallows the echo tail, so
 * Atlas saying "Atlas" cannot wake itself. */

export const WAKE_KEY = "atlas.operator.wake.v1";
const SETTINGS_KEY = "atlas.operator.settings.v1";
/** No command within this long after "Atlas" -> back to silent. */
const CAPTURE_TIMEOUT_MS = 10_000;
/** Interim command unchanged this long -> treat as finished. */
const CAPTURE_SETTLE_MS = 1400;
/** A voice-phase source silent this long is stale (unmounted pane
 *  whose idle broadcast never landed) and stops holding wake. Live
 *  sources heartbeat well inside this (useOperatorVoice, 15s). */
const PHASE_STALE_MS = 45_000;

/** Default ON: only an explicit stored "0" turns wake off. */
export function wakeEnabled(): boolean {
  try {
    return localStorage.getItem(WAKE_KEY) !== "0";
  } catch {
    return true;
  }
}

export function setWakeEnabled(on: boolean): void {
  try {
    localStorage.setItem(WAKE_KEY, on ? "1" : "0");
    const raw = localStorage.getItem(SETTINGS_KEY);
    if (raw) {
      const s = JSON.parse(raw) as Record<string, unknown>;
      s.wake_foreground = on;
      localStorage.setItem(SETTINGS_KEY, JSON.stringify(s));
    }
  } catch { /* best-effort */ }
  window.dispatchEvent(
    new window.CustomEvent<boolean>("atlas:wake-changed", { detail: on }),
  );
}

export type WakeState =
  | "off"         // user turned it off
  | "armed"       // on, waiting for first gesture / permission
  | "listening"   // recognizer running, logo normal (silent)
  | "capturing"   // heard "Atlas", taking the command — logo pulses
  | "speaking"    // Atlas replying aloud — logo pulses
  | "paused"      // call/recording/hidden — resumes on its own
  | "blocked"     // mic permission denied
  | "unsupported"; // no Web Speech recognition in this browser

const BLOCKED_ERRORS = new Set(["not-allowed", "service-not-allowed", "audio-capture"]);

export function useWakeWord(
  enabled: boolean,
  onCommand: (text: string) => void,
): WakeState {
  const [state, setState] = useState<WakeState>(enabled ? "armed" : "off");
  const onCommandRef = useRef(onCommand);
  onCommandRef.current = onCommand;

  useEffect(() => {
    if (!enabled) {
      setState("off");
      return;
    }
    const Ctor = speechCtor();
    if (!Ctor) {
      setState("unsupported");
      return;
    }
    setState("armed");
    let stopped = false;
    let rec: SpeechRecognitionLike | null = null;
    let restartTimer = 0;
    let backoff = 1200;
    let gestured = false;
    let blocked = false;
    /* True once recognition has actually run this launch. Safari
       ends SR on silence and a timer restart outside a gesture
       then errors not-allowed — that is NOT a permission denial
       (it listened a minute ago), so it must re-arm for the next
       tap, never latch "blocked". Only a not-allowed before ever
       listening is an honest denial. */
    let everListened = false;
    let voiceBusy = false; // call / recording / speaking (phase event)
    let wakeHold = false;  // call join took the mic (atlas:wake-stop)
    let pageAway = document.hidden;
    let needsGestureAfterAway = false;
    const phaseBySource = new Map<string, { phase: string; at: number }>();
    let guardUntil = 0;    // TTS echo tail + post-command cooldown
    let capturing = false; // heard "Atlas", awaiting the command
    let pendingCommand = "";
    /* Pre-roll transcript buffer: SR may split the command so the
       wake word lands in an earlier segment than the one that
       finally fires; keep the last few seconds to reconstruct. */
    let recent: { text: string; at: number }[] = [];
    let captureTimer = 0;
    let settleTimer = 0;

    /* Ack waiters for an in-flight abort: startCall and openMic
       both dispatch wake-stop; the second must not ack instantly
       while the first abort is still releasing the mic (QA order
       sr-abort -> getUserMedia -> sr-end). All waiters flush on
       the one real release. */
    let stopWaiters: Array<() => void> = [];
    let stopping = false;
    const stopRec = (abort = false, onStopped?: () => void) => {
      const r = rec;
      rec = null;
      if (!r) {
        if (abort && stopping && onStopped) stopWaiters.push(onStopped);
        else onStopped?.();
        return;
      }
      if (abort) {
        stopping = true;
        if (onStopped) stopWaiters.push(onStopped);
        /* Call handoff: stop() is graceful — Safari keeps the mic
           until onend, which can lag seconds or never arrive, and
           the call that asked second got exact-zero PCM
           (reconnecting screenshot, 2026-12-31). abort() releases
           now; ack on end/error so the call opens capture only
           after wake actually let go. */
        let acked = false;
        const ack = () => {
          if (acked) return;
          acked = true;
          stopping = false;
          const waiters = stopWaiters;
          stopWaiters = [];
          waiters.forEach((w) => w());
        };
        r.onend = ack;
        r.onerror = ack;
        try { (r.abort ?? r.stop).call(r); } catch { ack(); }
        window.setTimeout(ack, 1200); // Safari may never fire either
        return;
      }
      try { r.stop(); } catch { /* noop */ }
      onStopped?.();
    };
    const schedule = (ms: number) => {
      if (stopped || pageAway || document.hidden) return;
      window.clearTimeout(restartTimer);
      restartTimer = window.setTimeout(start, ms);
    };
    const endCapture = () => {
      capturing = false;
      pendingCommand = "";
      window.clearTimeout(captureTimer);
      window.clearTimeout(settleTimer);
    };
    const deliver = (command: string) => {
      const text = correctAgentNames(command.trim());
      recent = [];
      endCapture();
      if (!text) {
        if (rec) setState("listening");
        return;
      }
      // Cooldown so the same utterance cannot re-fire on restart;
      // the reply's speaking phase pauses recognition anyway.
      guardUntil = Date.now() + 2500;
      stopRec();
      setState("paused");
      onCommandRef.current(text);
      schedule(2600);
    };
    const beginCapture = () => {
      capturing = true;
      pendingCommand = "";
      setState("capturing");
      window.clearTimeout(captureTimer);
      captureTimer = window.setTimeout(() => {
        // "Atlas" with nothing after it: quietly stand down.
        endCapture();
        if (rec && !voiceBusy) setState("listening");
      }, CAPTURE_TIMEOUT_MS);
    };
    /* One recognition result while capturing (or the wake result
       itself): final command delivers at once; an interim command
       delivers once it stops changing (Safari finals can lag). */
    const captureResult = (command: string, isFinal: boolean) => {
      if (!command) return;
      /* Merge, never overwrite: a later segment/final may carry
         only the tail ("folder please") of a command whose
         beginning an interim already heard. */
      pendingCommand = mergeWakeCommand(pendingCommand, command);
      if (isFinal) {
        deliver(pendingCommand);
        return;
      }
      window.clearTimeout(settleTimer);
      settleTimer = window.setTimeout(
        () => deliver(pendingCommand), CAPTURE_SETTLE_MS);
    };

    const start = (ignoreGuard = false) => {
      if (stopped || rec || pageAway || document.hidden) return;
      if (blocked) { setState("blocked"); return; }
      if (!gestured) { setState("armed"); return; }
      if (voiceBusy || wakeHold) { setState("paused"); return; }
      const wait = ignoreGuard ? 0 : guardUntil - Date.now();
      if (wait > 0) { schedule(wait + 50); return; }
      const r = new Ctor();
      rec = r;
      r.lang = navigator.language || "en-GB";
      r.interimResults = true;
      r.continuous = true;
      r.onstart = () => {
        everListened = true;
        backoff = 1200;
        if (!capturing) setState("listening");
      };
      r.onresult = (e) => {
        for (let i = e.resultIndex; i < e.results.length; i++) {
          const transcript = e.results[i][0].transcript;
          const isFinal = e.results[i].isFinal;
          if (capturing) {
            const command =
              wakeCommandFrom(transcript) ?? stripWakePrefix(transcript);
            captureResult(command, isFinal);
            if (!capturing) return; // delivered
            continue;
          }
          const tts = (() => {
            try { return !!window.speechSynthesis?.speaking; }
            catch { return false; }
          })();
          const now = Date.now();
          recent = [...recent.filter((r) => now - r.at < 5000),
                    { text: transcript, at: now }].slice(-4);
          if (wakeShouldFire(transcript, now, guardUntil, tts)) {
            beginCapture();
            /* Reconstruct from the pre-roll buffer too: if SR split
               "Atlas go and get Claude…" across segments, the joined
               transcript carries the whole command, not the tail. */
            /* Merge segment commands, never join raw transcripts:
               Safari interims are cumulative revisions, so joining
               "Atlas get Claude" + "Atlas go and get Claude to
               read..." duplicated the fragment (2026-12-31). */
            const joined = recent
              .map((r) => wakeCommandFrom(r.text) || "")
              .filter(Boolean)
              .reduce((acc, seg) => mergeWakeCommand(acc, seg), "");
            captureResult(
              joined || wakeCommandFrom(transcript) || "",
              isFinal);
            if (!capturing) return; // delivered in one breath
          }
        }
      };
      r.onerror = (e) => {
        if (rec === r) rec = null;
        const err = (e as { error?: string })?.error || "";
        if (err === "not-allowed" && everListened) {
          /* Timer/visibility restart outside a gesture (Safari
             silence-end): permission was fine, the restart just
             needs a tap. Re-arm — the next tap retries
             synchronously in its handler. Never latch blocked. */
          endCapture();
          if (!voiceBusy && !wakeHold) setState("armed");
          return;
        }
        if (BLOCKED_ERRORS.has(err)) {
          blocked = true;
          endCapture();
          setState("blocked");
          return;
        }
        /* "aborted" included: Safari does not always follow it
           with onend, so reschedule here rather than wedge with
           no recognizer and no timer. If onend also fires it
           just re-schedules the same restart. */
        if (!voiceBusy && !wakeHold) schedule(backoff);
        backoff = Math.min(backoff * 2, 10000);
      };
      r.onend = () => {
        if (rec === r) rec = null;
        if (!stopped && !blocked && gestured && !voiceBusy && !wakeHold &&
            !document.hidden)
          schedule(400);
      };
      try {
        r.start();
      } catch {
        rec = null;
        schedule(backoff);
        backoff = Math.min(backoff * 2, 10000);
      }
    };

    /* EVERY tap retries, synchronously inside the gesture (Safari
       only honours SR start from a user activation): first tap
       arms, a tap after a silence-end re-arms, a tap after a real
       denial asks again. One-shot gestured was the wedge — once
       spent, nothing could ever restart recognition. */
    const onGesture = (e: Event) => {
      /* The tap that opens a call must not start wake SR first:
         pointerdown fires before the click that joins, and Safari
         then hands the call silent capture. Call-entry controls
         are tagged; wake stays armed for the next ordinary tap. */
      const t = e.target as Element | null;
      if (t?.closest?.("[data-atlas-call]")) { gestured = true; return; }
      gestured = true;
      if (rec || voiceBusy || wakeHold || pageAway || document.hidden) return;
      needsGestureAfterAway = false;
      blocked = false;
      window.clearTimeout(restartTimer);
      start();
    };
    window.addEventListener("pointerdown", onGesture, { passive: true });
    window.addEventListener("keydown", onGesture);

    /* Only "granted" is honoured. Safari reports "denied" before
       any prompt has ever been shown (per-launch permission), so
       trusting denied/prompt latched blocked on a fresh launch
       and wake never even asked. A real denial surfaces as the
       SR not-allowed error on a tap-started attempt instead. */
    try {
      void navigator.permissions
        ?.query({ name: "microphone" } as Parameters<typeof navigator.permissions.query>[0])
        .then((st) => {
          if (stopped) return;
          if (st.state === "granted" && !needsGestureAfterAway) {
            gestured = true; start();
          }
          st.onchange = () => {
            if (st.state === "granted" && !needsGestureAfterAway) {
              blocked = false; gestured = true; start();
            }
          };
        })
        .catch(() => { /* gesture path */ });
    } catch { /* gesture path */ }

    /* Leaving the PWA must release the microphone immediately.
       abort() (not graceful stop()) drops Safari's mic hold now;
       timers/capture state are cleared so nothing can restart in
       the background. Returning only re-arms: iOS needs a fresh
       tap before recognition may open the mic again. */
    const onPageExit = () => {
      pageAway = true;
      needsGestureAfterAway = true;
      gestured = false;
      recent = [];
      endCapture();
      window.clearTimeout(restartTimer);
      stopRec(true);
      setState("paused");
    };
    const onPageReturn = () => {
      if (document.hidden) return;
      pageAway = false;
      if (!voiceBusy && !wakeHold) setState("armed");
    };
    const onVisibility = () => {
      if (document.hidden) onPageExit();
      else onPageReturn();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", onPageExit);
    document.addEventListener("freeze", onPageExit);
    window.addEventListener("pageshow", onPageReturn);
    document.addEventListener("resume", onPageReturn);

    /* Atlas's own voice: pause recognition through any non-idle
       voice phase, hold the guard past the end of speech for the
       echo tail, and surface "speaking" so the logo pulses while
       the reply plays (output waves, Dominic dogfood). */
    const applyPhases = () => {
      const now = Date.now();
      for (const [src, entry] of phaseBySource)
        if (now - entry.at > PHASE_STALE_MS) phaseBySource.delete(src);
      const phases = [...phaseBySource.values()].map((e) => e.phase);
      const speaking = phases.includes("speaking");
      const busy = phases.some((p) => p !== "idle");
      if (speaking) guardUntil = now + 1500;
      if (busy) {
        endCapture();
        stopRec();
        if (gestured) setState(speaking ? "speaking" : "paused");
      }
      if (busy === voiceBusy) return;
      voiceBusy = busy;
      if (!busy && !wakeHold)
        schedule(Math.max(0, guardUntil - Date.now()) + 50);
    };
    const onPhase = (e: Event) => {
      const detail = (e as Event & {
        detail?: string | { phase?: string; source?: number | string };
      }).detail;
      const phase = (typeof detail === "string" ? detail : detail?.phase) || "idle";
      const source = String(
        typeof detail === "object" && detail?.source ? detail.source : "legacy");
      if (phase === "idle") phaseBySource.delete(source);
      else phaseBySource.set(source, { phase, at: Date.now() });
      applyPhases();
    };
    window.addEventListener("atlas:voice-phase", onPhase);
    /* Watchdog: a pane that unmounted mid-speaking (or a preview
       that errored) used to hold phaseBySource non-idle forever.
       Live sources heartbeat; anything silent past the stale
       window is pruned and wake resumes on its own. */
    const watchdog = window.setInterval(applyPhases, 5_000);

    /* Call join: the call takes the mic synchronously BEFORE
       getUserMedia, so wake SR is not still holding it while the
       capture context opens (silent-call race). Wake stays held
       until endCall's synchronous atlas:wake-resume. */
    const onWakeStop = () => {
      wakeHold = true;
      endCapture();
      window.clearTimeout(restartTimer);
      if (gestured) setState("paused");
      stopRec(true, () => {
        try {
          window.dispatchEvent(new window.CustomEvent("atlas:wake-stopped"));
        } catch { /* noop */ }
      });
    };
    const onWakeResume = (e: Event) => {
      wakeHold = false;
      const force = Boolean(
        (e as Event & { detail?: { force?: boolean } }).detail?.force);
      if (force) {
        // endCall: the idle phase effect has not landed yet, so
        // clear holds here or the synchronous start is refused.
        phaseBySource.clear();
        voiceBusy = false;
      } else if (voiceBusy) {
        return; // another pane still speaking/recording: phase
                // going idle resumes wake via applyPhases
      }
      if (stopped || pageAway || document.hidden) return;
      if (!gestured) { setState("armed"); return; }
      blocked = false;
      window.clearTimeout(restartTimer);
      /* Synchronous: endCall runs in the End tap, so this start
         carries the user activation Safari wants. A short guard
         keeps the call's last spoken words from self-waking. */
      guardUntil = Math.max(guardUntil, Date.now() + 600);
      start(true); // guard still blocks firing; start carries the tap
    };
    window.addEventListener("atlas:wake-stop", onWakeStop);
    window.addEventListener("atlas:wake-resume", onWakeResume);

    return () => {
      stopped = true;
      window.clearTimeout(restartTimer);
      window.clearInterval(watchdog);
      endCapture();
      window.removeEventListener("pointerdown", onGesture);
      window.removeEventListener("keydown", onGesture);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", onPageExit);
      document.removeEventListener("freeze", onPageExit);
      window.removeEventListener("pageshow", onPageReturn);
      document.removeEventListener("resume", onPageReturn);
      window.removeEventListener("atlas:voice-phase", onPhase);
      window.removeEventListener("atlas:wake-stop", onWakeStop);
      window.removeEventListener("atlas:wake-resume", onWakeResume);
      stopRec(true);
    };
  }, [enabled]);

  return state;
}
