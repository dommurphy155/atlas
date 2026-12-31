import { useEffect, useRef, useState } from "react";
import { speechCtor, type SpeechRecognitionLike } from "../attachments";
import { stripWakePrefix, wakeCommandFrom, wakeShouldFire } from "./operator";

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
    let voiceBusy = false; // call / recording / speaking (phase event)
    const phaseBySource = new Map<string, string>();
    let guardUntil = 0;    // TTS echo tail + post-command cooldown
    let capturing = false; // heard "Atlas", awaiting the command
    let pendingCommand = "";
    let captureTimer = 0;
    let settleTimer = 0;

    const stopRec = () => {
      const r = rec;
      rec = null;
      try { r?.stop(); } catch { /* noop */ }
    };
    const schedule = (ms: number) => {
      if (stopped) return;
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
      const text = command.trim();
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
      if (isFinal) {
        deliver(command);
        return;
      }
      pendingCommand = command;
      window.clearTimeout(settleTimer);
      settleTimer = window.setTimeout(
        () => deliver(pendingCommand), CAPTURE_SETTLE_MS);
    };

    const start = () => {
      if (stopped || blocked || rec || document.hidden) return;
      if (!gestured) { setState("armed"); return; }
      if (voiceBusy) { setState("paused"); return; }
      const wait = guardUntil - Date.now();
      if (wait > 0) { schedule(wait + 50); return; }
      const r = new Ctor();
      rec = r;
      r.lang = navigator.language || "en-GB";
      r.interimResults = true;
      r.continuous = true;
      r.onstart = () => {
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
          if (wakeShouldFire(transcript, Date.now(), guardUntil, tts)) {
            beginCapture();
            captureResult(wakeCommandFrom(transcript) || "", isFinal);
            if (!capturing) return; // delivered in one breath
          }
        }
      };
      r.onerror = (e) => {
        if (rec === r) rec = null;
        const err = (e as { error?: string })?.error || "";
        if (BLOCKED_ERRORS.has(err)) {
          blocked = true;
          endCapture();
          setState("blocked");
          return;
        }
        if (err === "aborted") return; // our own stop(); onend reschedules
        schedule(backoff);
        backoff = Math.min(backoff * 2, 10000);
      };
      r.onend = () => {
        if (rec === r) rec = null;
        if (!stopped && !blocked && gestured && !voiceBusy && !document.hidden)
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

    const onGesture = () => {
      if (gestured) return;
      gestured = true;
      start();
    };
    window.addEventListener("pointerdown", onGesture, { passive: true });
    window.addEventListener("keydown", onGesture);

    /* Already-granted permission (returning desktop user) may start
       without waiting for a gesture; denied shows blocked honestly.
       iOS Safari may not support the query — gesture path covers it. */
    try {
      void navigator.permissions
        ?.query({ name: "microphone" } as Parameters<typeof navigator.permissions.query>[0])
        .then((st) => {
          if (stopped) return;
          if (st.state === "granted") { gestured = true; start(); }
          else if (st.state === "denied") { blocked = true; setState("blocked"); }
          st.onchange = () => {
            if (st.state === "granted") { blocked = false; gestured = true; start(); }
            else if (st.state === "denied") { blocked = true; stopRec(); setState("blocked"); }
          };
        })
        .catch(() => { /* gesture path */ });
    } catch { /* gesture path */ }

    const onVisibility = () => {
      if (document.hidden) {
        endCapture();
        stopRec();
        if (gestured) setState("paused");
      } else start();
    };
    document.addEventListener("visibilitychange", onVisibility);

    /* Atlas's own voice: pause recognition through any non-idle
       voice phase, hold the guard past the end of speech for the
       echo tail, and surface "speaking" so the logo pulses while
       the reply plays (output waves, Dominic dogfood). */
    const onPhase = (e: Event) => {
      const detail = (e as Event & {
        detail?: string | { phase?: string; source?: number };
      }).detail;
      const phase = (typeof detail === "string" ? detail : detail?.phase) || "idle";
      const source = String(
        typeof detail === "object" && detail?.source ? detail.source : "legacy");
      phaseBySource.set(source, phase);
      const phases = [...phaseBySource.values()];
      const speaking = phases.includes("speaking");
      const busy = phases.some((p) => p !== "idle");
      if (speaking) guardUntil = Date.now() + 1500;
      if (busy) {
        endCapture();
        stopRec();
        if (gestured) setState(speaking ? "speaking" : "paused");
      }
      if (busy === voiceBusy) return;
      voiceBusy = busy;
      if (!busy) schedule(Math.max(0, guardUntil - Date.now()) + 50);
    };
    window.addEventListener("atlas:voice-phase", onPhase);

    return () => {
      stopped = true;
      window.clearTimeout(restartTimer);
      endCapture();
      window.removeEventListener("pointerdown", onGesture);
      window.removeEventListener("keydown", onGesture);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("atlas:voice-phase", onPhase);
      stopRec();
    };
  }, [enabled]);

  return state;
}
