import { useEffect, useRef, useState } from "react";
import { speechCtor, type SpeechRecognitionLike } from "../attachments";
import { wakeShouldFire } from "./operator";

/* Foreground wake word, ON by default, dashboard-wide.
 *
 * Default-on must not break first load: browsers refuse mic access
 * before a user gesture, and iOS grants it per launch only. So the
 * hook ARMS on load and starts recognition only after the first
 * pointer/key gesture — or immediately when mic permission is
 * already granted. It never prompts on load.
 *
 * Self-trigger guard: while Atlas is speaking / recording / in a call
 * (phase events from useOperatorVoice) recognition is stopped, and a
 * guard window after speech ends swallows the echo tail, so Atlas
 * saying "Atlas" cannot wake itself. */

export const WAKE_KEY = "atlas.operator.wake.v1";
const SETTINGS_KEY = "atlas.operator.settings.v1";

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
  | "listening"   // recognizer running
  | "paused"      // call/TTS/hidden — resumes on its own
  | "blocked"     // mic permission denied
  | "unsupported"; // no Web Speech recognition in this browser

const BLOCKED_ERRORS = new Set(["not-allowed", "service-not-allowed", "audio-capture"]);

export function useWakeWord(enabled: boolean, onWake: () => void): WakeState {
  const [state, setState] = useState<WakeState>(enabled ? "armed" : "off");
  const onWakeRef = useRef(onWake);
  onWakeRef.current = onWake;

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
    let guardUntil = 0;    // TTS echo tail + post-wake cooldown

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
      r.onstart = () => { backoff = 1200; setState("listening"); };
      r.onresult = (e) => {
        for (let i = e.resultIndex; i < e.results.length; i++) {
          const tts = (() => {
            try { return !!window.speechSynthesis?.speaking; }
            catch { return false; }
          })();
          if (wakeShouldFire(e.results[i][0].transcript, Date.now(), guardUntil, tts)) {
            // Cooldown so the same utterance cannot re-fire on restart.
            guardUntil = Date.now() + 2500;
            stopRec();
            setState("paused");
            onWakeRef.current();
            schedule(2600);
            return;
          }
        }
      };
      r.onerror = (e) => {
        if (rec === r) rec = null;
        const err = (e as { error?: string })?.error || "";
        if (BLOCKED_ERRORS.has(err)) {
          blocked = true;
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
      if (document.hidden) { stopRec(); if (gestured) setState("paused"); }
      else start();
    };
    document.addEventListener("visibilitychange", onVisibility);

    /* Atlas's own voice: pause through any non-idle voice phase and
       hold the guard past the end of speech for the echo tail. */
    const onPhase = (e: Event) => {
      const phase = (e as Event & { detail?: string }).detail || "idle";
      const busy = phase !== "idle";
      if (phase === "speaking") guardUntil = Date.now() + 1500;
      if (busy === voiceBusy) return;
      voiceBusy = busy;
      if (busy) { stopRec(); if (gestured) setState("paused"); }
      else schedule(Math.max(0, guardUntil - Date.now()) + 50);
    };
    window.addEventListener("atlas:voice-phase", onPhase);

    return () => {
      stopped = true;
      window.clearTimeout(restartTimer);
      window.removeEventListener("pointerdown", onGesture);
      window.removeEventListener("keydown", onGesture);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("atlas:voice-phase", onPhase);
      stopRec();
    };
  }, [enabled]);

  return state;
}
