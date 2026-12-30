import { useCallback, useEffect, useRef, useState } from "react";
import { api, blobToBase64, errorMessage, isUnavailable } from "../../../lib/api";
import {
  speechCtor,
  type SpeechRecognitionLike,
} from "../attachments";
import {
  extensionForMime,
  isIOSLike,
  pickMimeType,
  sentenceChunks,
  transcriptOf,
} from "./operator";
import { Vad, rmsLevel, type VadAtlasState, type VadMode } from "./vad";

/* Hands-free voice call + push-to-talk for Atlas Operator.
 *
 * Default is a phone call: one tap grants the mic, then the mic
 * stays open — VAD (vad.ts) detects speech, silence ends the turn,
 * the utterance is transcribed server-side (local faster-whisper,
 * so every device/browser works the same), Atlas replies, and the
 * reply is spoken sentence-by-sentence (server Edge/Piper TTS with
 * next-sentence prefetch). Talking over Atlas barges in: TTS stops
 * and the mic is already listening. Hold-to-talk remains as an
 * optional mode (composer button + call-screen toggle).
 *
 * Echo: getUserMedia asks for echoCancellation/noiseSuppression/
 * autoGainControl, the VAD ignores the TTS guard window and demands
 * louder sustained speech for barge-in, and nothing is recorded
 * while Atlas speaks unless barge-in fires — Atlas never transcribes
 * itself.
 *
 * Fallbacks, in order, never a dead end: server STT/TTS -> browser
 * dictation/speechSynthesis (labelled honestly) -> text.
 *
 * iOS: mic permission lasts one PWA launch (WebKit 327237), so the
 * stream is kept open for the whole launch once granted, and
 * speechSynthesis is unlocked synchronously inside the tap handler.
 */

export type VoicePhase =
  | "idle"
  | "listening"
  | "recording"
  | "dictating"
  | "transcribing"
  | "speaking";

export type MicState = "unknown" | "granted" | "denied" | "unavailable";

// v2: the v1 flag was set when no server STT existed at all; with
// local faster-whisper landed it must not force dictation forever.
const STT_UNAVAILABLE_KEY = "atlas.operator.serverSttUnavailable.v2";
const STT_UNAVAILABLE_KEY_V1 = "atlas.operator.serverSttUnavailable.v1";
const MIC_NOTE_SEEN_KEY = "atlas.operator.micNoteSeen.v1";
const MODE_KEY = "atlas.operator.voiceMode.v1";

/* One mic stream per launch, shared by every Atlas pane/call screen. */
let sharedStream: MediaStream | null = null;
async function micStream(): Promise<MediaStream> {
  if (sharedStream && sharedStream.getAudioTracks().some((t) => t.readyState === "live"))
    return sharedStream;
  sharedStream = await navigator.mediaDevices.getUserMedia({
    audio: {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
    },
  });
  return sharedStream;
}

export function serverSttKnownUnavailable(): boolean {
  try {
    localStorage.removeItem(STT_UNAVAILABLE_KEY_V1);
    return localStorage.getItem(STT_UNAVAILABLE_KEY) === "1";
  } catch {
    return false;
  }
}

function rememberSttUnavailable(): void {
  try {
    localStorage.setItem(STT_UNAVAILABLE_KEY, "1");
  } catch { /* best-effort */ }
}

export function micNoteSeen(): boolean {
  try {
    return localStorage.getItem(MIC_NOTE_SEEN_KEY) === "1";
  } catch {
    return true;
  }
}

export function markMicNoteSeen(): void {
  try {
    localStorage.setItem(MIC_NOTE_SEEN_KEY, "1");
  } catch { /* best-effort */ }
}

export const isIOS = (): boolean =>
  typeof navigator !== "undefined" &&
  isIOSLike(navigator.userAgent || "", navigator.maxTouchPoints || 0);

/* Unlock speechSynthesis inside the user gesture (iOS requires the
   first speak() to come from a tap). A silent space is enough. */
export function unlockSpeech(): void {
  try {
    const synth = window.speechSynthesis;
    if (!synth) return;
    synth.resume();
    const u = new SpeechSynthesisUtterance(" ");
    u.volume = 0;
    synth.speak(u);
  } catch { /* unlock is best-effort; speak() still tries later */ }
}

/* One persistent <audio> element for TTS playback, unlocked inside
 * the call-start tap. iOS blocks play() on a fresh element created
 * after an async TTS fetch (the silent-reply dogfood bug: transcript
 * and text worked, audio never played, rejection swallowed). Reusing
 * the gesture-unlocked element makes later play() calls allowed. */
let sharedAudio: HTMLAudioElement | null = null;
const SILENT_WAV =
  "data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0YQAAAAA=";
export function unlockAudio(): HTMLAudioElement | null {
  try {
    if (!sharedAudio) {
      sharedAudio = new Audio();
      sharedAudio.preload = "auto";
      // Inline playback, never fullscreen/native player on iOS.
      sharedAudio.setAttribute("playsinline", "");
    }
    if (sharedAudio.paused && !sharedAudio.src) {
      sharedAudio.src = SILENT_WAV;
      void sharedAudio.play().then(() => {
        sharedAudio?.pause();
        if (sharedAudio) sharedAudio.removeAttribute("src");
      }).catch(() => { /* still locked; playBlob surfaces it */ });
    }
    return sharedAudio;
  } catch {
    return null;
  }
}

/** Human mic-failure message per DOMException / platform state. */
export function micErrorMessage(name: string): string {
  switch (name) {
    case "NotAllowedError":
    case "SecurityError":
      return isIOS()
        ? "Microphone permission was denied. On iPad/iPhone Atlas must ask again each launch — tap Start call and allow it, or type instead."
        : "Microphone permission was denied. Allow the microphone for this site in your browser's address-bar/site settings, then tap Start call again — or type instead.";
    case "NotFoundError":
    case "OverconstrainedError":
      return "No microphone was found on this device. Plug one in or type instead.";
    case "NotReadableError":
    case "AbortError":
      return "The microphone could not be opened — another app may be using it, or this browser blocks it in private/incognito windows. Close the other app or use a normal window, then tap Start call again.";
    default:
      return "The microphone could not be opened here. Text still works.";
  }
}

export type OperatorVoice = {
  phase: VoicePhase;
  interim: string;
  error: string;
  note: string;
  level: number; // 0..1 mic level while listening/recording
  seconds: number;
  mode: VadMode;
  setMode: (mode: VadMode) => void;
  callActive: boolean;
  muted: boolean;
  micState: MicState;
  startCall: () => Promise<void>;
  endCall: () => void;
  setMuted: (muted: boolean) => void;
  start: () => Promise<void>;
  stopAndSend: () => Promise<void>;
  cancelCapture: () => void;
  speak: (text: string) => Promise<void>;
  enqueueSpeech: (text: string) => void;
  stopSpeaking: () => void;
  clearError: () => void;
};

export function useOperatorVoice({
  onTranscript,
  busy = false,
}: {
  onTranscript: (text: string) => void;
  /** A turn is running: VAD holds off starting a new utterance. */
  busy?: boolean;
}): OperatorVoice {
  const [phase, setPhase] = useState<VoicePhase>("idle");
  const [interim, setInterim] = useState("");
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [level, setLevel] = useState(0);
  const [seconds, setSeconds] = useState(0);
  const [mode, setModeState] = useState<VadMode>(() => {
    try {
      return localStorage.getItem(MODE_KEY) === "ptt" ? "ptt" : "handsfree";
    } catch {
      return "handsfree";
    }
  });
  const [callActive, setCallActive] = useState(false);
  const [muted, setMutedState] = useState(false);
  const [micState, setMicState] = useState<MicState>("unknown");

  const recorder = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const recog = useRef<SpeechRecognitionLike | null>(null);
  const dictationFinal = useRef("");
  const audioEl = useRef<HTMLAudioElement | null>(null);
  const speakToken = useRef(0);
  const speechQueue = useRef<string[]>([]);
  const speechRunning = useRef(false);
  const ttsUnavailable = useRef(false);
  const levelRaf = useRef(0);
  const timer = useRef(0);
  const startedAt = useRef(0);
  const phaseRef = useRef<VoicePhase>("idle");
  phaseRef.current = phase;
  const onTranscriptRef = useRef(onTranscript);
  onTranscriptRef.current = onTranscript;
  const busyRef = useRef(busy);
  busyRef.current = busy;
  const callRef = useRef(false);
  const mutedRef = useRef(false);
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const vad = useRef(new Vad());
  const analyserCtx = useRef<AudioContext | null>(null);
  const utteranceHasSpeech = useRef(false);
  const dictationLoop = useRef(false);
  const fillerTimer = useRef(0);
  const enqueueRef = useRef<(text: string) => void>(() => {});

  const setMode = useCallback((next: VadMode) => {
    setModeState(next);
    try {
      localStorage.setItem(MODE_KEY, next);
    } catch { /* best-effort */ }
  }, []);

  const stopLevelMeter = useCallback(() => {
    cancelAnimationFrame(levelRaf.current);
    window.clearInterval(timer.current);
    setLevel(0);
    setSeconds(0);
  }, []);

  const deliver = useCallback((text: string) => {
    const clean = text.trim();
    setInterim("");
    if (!clean) {
      if (callRef.current && modeRef.current === "handsfree") {
        setPhase("listening");
        return;
      }
      setError("I didn't catch that — try again, or type it.");
      setPhase("idle");
      return;
    }
    setPhase(callRef.current ? "listening" : "idle");
    onTranscriptRef.current(clean);
    // Backchannel: if the brain has not started speaking within
    // ~1.1s, say so — perceived latency drops even though the
    // answer is still cooking. Cancelled the moment real speech
    // is enqueued (see enqueueSpeech).
    if (callRef.current) {
      let fillerOn = true;
      try {
        const raw = localStorage.getItem("atlas.operator.settings.v1");
        if (raw && JSON.parse(raw).voice_filler === false) fillerOn = false;
      } catch { /* default on */ }
      if (fillerOn) {
        window.clearTimeout(fillerTimer.current);
        fillerTimer.current = window.setTimeout(() => {
          if (callRef.current && phaseRef.current !== "speaking")
            enqueueRef.current("One moment.");
        }, 1100);
      }
    }
  }, []);

  /* ---- recording one utterance (PTT or VAD-bounded) ---- */
  const beginRecording = useCallback((stream: MediaStream): boolean => {
    try {
      const mime = pickMimeType((m) => MediaRecorder.isTypeSupported(m));
      const rec = mime
        ? new MediaRecorder(stream, { mimeType: mime })
        : new MediaRecorder(stream);
      chunks.current = [];
      rec.ondataavailable = (e) => {
        if (e.data.size) chunks.current.push(e.data);
      };
      recorder.current = rec;
      rec.start(250);
      return true;
    } catch {
      return false;
    }
  }, []);

  const finishRecording = useCallback(async (): Promise<Blob | null> => {
    const rec = recorder.current;
    if (!rec) return null;
    recorder.current = null;
    const mime = rec.mimeType || "audio/webm";
    const blob = await new Promise<Blob>((resolve) => {
      rec.onstop = () => resolve(new Blob(chunks.current, { type: mime }));
      try {
        rec.stop();
      } catch {
        resolve(new Blob(chunks.current, { type: mime }));
      }
    });
    return blob.size ? blob : null;
  }, []);

  const transcribeBlob = useCallback(async (blob: Blob) => {
    setPhase("transcribing");
    const mime = blob.type || "audio/webm";
    try {
      const b64 = await blobToBase64(blob);
      const r = await api.atlasTranscribe(
        b64, mime, `utterance.${extensionForMime(mime)}`);
      deliver(transcriptOf(r));
    } catch (e) {
      if (isUnavailable(e)) {
        rememberSttUnavailable();
        setNote(
          "Server transcription isn't set up, so this is browser dictation — your words go to the browser vendor to transcribe. Just keep talking.");
        if (callRef.current) {
          // Hands-free dictation loop takes over the call.
          dictationLoop.current = true;
          startDictationRef.current(true);
          return;
        }
        startDictationRef.current(false);
        return;
      }
      setError(`Transcription failed: ${errorMessage(e)} Type it instead, or keep talking to retry.`);
      setPhase(callRef.current ? "listening" : "idle");
    }
  }, [deliver]);

  /* ---- browser dictation fallback ---- */
  const startDictation = useCallback((handsFree: boolean) => {
    const Ctor = speechCtor();
    if (!Ctor) {
      setError(
        "Voice input is unavailable here: no server transcription and this browser has no speech recognition. Text still works.",
      );
      setPhase("idle");
      callRef.current = false;
      setCallActive(false);
      return;
    }
    setError("");
    dictationFinal.current = "";
    const rec = new Ctor();
    rec.lang = navigator.language || "en-GB";
    rec.interimResults = true;
    rec.continuous = true;
    let silenceTimer = 0;
    const armSilence = () => {
      if (!handsFree) return;
      window.clearTimeout(silenceTimer);
      silenceTimer = window.setTimeout(() => {
        if (recog.current === rec && dictationFinal.current.trim()) {
          recog.current = null;
          try { rec.stop(); } catch { /* noop */ }
          deliver(dictationFinal.current);
          // Restart is deferred until Atlas finishes thinking/
          // speaking (effect below) — otherwise dictation hears
          // Atlas's own reply and transcribes it as the user.
        }
      }, 1400);
    };
    rec.onresult = (e) => {
      let interimText = "";
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) dictationFinal.current += `${r[0].transcript.trim()} `;
        else interimText += r[0].transcript;
      }
      setInterim((dictationFinal.current + interimText).trim());
      armSilence();
    };
    rec.onerror = (e) => {
      window.clearTimeout(silenceTimer);
      if (recog.current === rec) recog.current = null;
      stopLevelMeter();
      if (dictationFinal.current.trim()) {
        deliver(dictationFinal.current);
        return;
      }
      if (handsFree && callRef.current && e.error === "no-speech") {
        if (!busyRef.current && phaseRef.current !== "speaking")
          startDictationRef.current(true);
        return;
      }
      setError(
        e.error === "not-allowed"
          ? micErrorMessage("NotAllowedError")
          : `Dictation stopped (${e.error}). Type instead, or start the call again.`,
      );
      setPhase("idle");
      callRef.current = false;
      setCallActive(false);
    };
    rec.onend = () => {
      window.clearTimeout(silenceTimer);
      if (recog.current !== rec) return;
      recog.current = null;
      stopLevelMeter();
      if (phaseRef.current === "dictating") deliver(dictationFinal.current);
    };
    recog.current = rec;
    try {
      rec.start();
      setPhase("dictating");
      startedAt.current = Date.now();
      window.clearInterval(timer.current);
      timer.current = window.setInterval(
        () => setSeconds(Math.floor((Date.now() - startedAt.current) / 1000)),
        250,
      );
    } catch {
      recog.current = null;
      setError("Dictation could not start. Type instead.");
      setPhase("idle");
    }
  }, [deliver, stopLevelMeter]);
  const startDictationRef = useRef(startDictation);
  startDictationRef.current = startDictation;

  /* ---- hands-free VAD loop ---- */
  const stopVadLoop = useCallback(() => {
    cancelAnimationFrame(levelRaf.current);
    if (analyserCtx.current) {
      void analyserCtx.current.close().catch(() => {});
      analyserCtx.current = null;
    }
    setLevel(0);
  }, []);

  const startVadLoop = useCallback((stream: MediaStream) => {
    stopVadLoop();
    vad.current.reset();
    try {
      const Ctx = window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      analyserCtx.current = ctx;
      void ctx.resume();
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      ctx.createMediaStreamSource(stream).connect(analyser);
      const data = new Uint8Array(analyser.fftSize);
      const tick = () => {
        if (!callRef.current || modeRef.current !== "handsfree") return;
        analyser.getByteTimeDomainData(data);
        const lvl = rmsLevel(data);
        setLevel(Math.min(1, lvl * 4));
        const atlas: VadAtlasState = mutedRef.current
          ? "muted"
          : phaseRef.current === "speaking"
            ? "speaking"
            : busyRef.current || phaseRef.current === "transcribing"
              ? "thinking"
              : "listening";
        const event = vad.current.feed(lvl, window.performance.now(), atlas);
        if (event === "speech-start") {
          utteranceHasSpeech.current = true;
          setPhase("recording");
          startedAt.current = Date.now();
          if (!recorder.current) beginRecording(stream);
        } else if (event === "barge-in") {
          stopSpeakingRef.current();
          utteranceHasSpeech.current = true;
          setPhase("recording");
          startedAt.current = Date.now();
          if (!recorder.current) beginRecording(stream);
        } else if (event === "speech-end") {
          setSeconds(0);
          void (async () => {
            const blob = await finishRecording();
            if (blob && utteranceHasSpeech.current) {
              utteranceHasSpeech.current = false;
              await transcribeBlob(blob);
            } else if (callRef.current) {
              setPhase("listening");
            }
          })();
        }
        if (phaseRef.current === "recording")
          setSeconds(Math.floor((Date.now() - startedAt.current) / 1000));
        levelRaf.current = requestAnimationFrame(tick);
      };
      levelRaf.current = requestAnimationFrame(tick);
    } catch { /* VAD loop is the call; failure surfaces as no listening */ }
  }, [beginRecording, finishRecording, stopVadLoop, transcribeBlob]);

  const canRecord = () =>
    typeof navigator.mediaDevices?.getUserMedia === "function" &&
    typeof MediaRecorder !== "undefined";

  const openMic = useCallback(async (): Promise<MediaStream | null> => {
    unlockSpeech();
    unlockAudio();
    setError("");
    if (!window.isSecureContext) {
      setMicState("unavailable");
      setError("Voice needs a secure context (https, Tailscale or localhost). Text still works.");
      return null;
    }
    if (!canRecord()) {
      setMicState("unavailable");
      return null;
    }
    try {
      const stream = await micStream();
      stream.getAudioTracks().forEach((t) => { t.enabled = !mutedRef.current; });
      setMicState("granted");
      return stream;
    } catch (e) {
      const name = e instanceof DOMException ? e.name : "";
      setMicState(name === "NotAllowedError" || name === "SecurityError"
        ? "denied" : "unavailable");
      setError(micErrorMessage(name));
      return null;
    }
  }, []);

  const startCall = useCallback(async () => {
    // Synchronous in the tap handler: unlock TTS audio + synth
    // before any await, or iOS refuses the first spoken reply.
    unlockSpeech();
    unlockAudio();
    if (callRef.current) return;
    setNote("");
    setInterim("");
    if (serverSttKnownUnavailable() || !canRecord()) {
      dictationLoop.current = true;
      callRef.current = true;
      setCallActive(true);
      setNote(canRecord()
        ? "Server transcription isn't set up, so this call uses browser dictation — your words go to the browser vendor to transcribe."
        : "This browser can't record audio here, so this call uses browser dictation.");
      unlockSpeech();
      startDictation(true);
      return;
    }
    const stream = await openMic();
    if (!stream) return;
    callRef.current = true;
    setCallActive(true);
    // Warm local STT + filler cache while Dominic starts talking.
    void api.atlasVoiceWarm().catch(() => {});
    setPhase("listening");
    if (modeRef.current === "handsfree") startVadLoop(stream);
  }, [openMic, startDictation, startVadLoop]);

  const endCall = useCallback(() => {
    dictationLoop.current = false;
    callRef.current = false;
    setCallActive(false);
    stopVadLoop();
    const rec = recorder.current;
    recorder.current = null;
    if (rec && rec.state !== "inactive") {
      rec.onstop = null;
      try { rec.stop(); } catch { /* noop */ }
    }
    const sr = recog.current;
    recog.current = null;
    try { sr?.stop(); } catch { /* noop */ }
    stopSpeakingRef.current();
    stopLevelMeter();
    setInterim("");
    setPhase("idle");
    // Keep the stream itself for the launch (iOS permission), but
    // silence the tracks so the OS mic indicator goes out.
    sharedStream?.getAudioTracks().forEach((t) => { t.enabled = false; });
  }, [stopLevelMeter, stopVadLoop]);

  const setMuted = useCallback((next: boolean) => {
    mutedRef.current = next;
    setMutedState(next);
    sharedStream?.getAudioTracks().forEach((t) => { t.enabled = !next; });
    if (next) {
      vad.current.reset();
      const rec = recorder.current;
      recorder.current = null;
      if (rec && rec.state !== "inactive") {
        rec.onstop = null;
        try { rec.stop(); } catch { /* noop */ }
      }
      utteranceHasSpeech.current = false;
      if (phaseRef.current === "recording") setPhase("listening");
    }
  }, []);

  /* ---- push-to-talk (composer button / optional call mode) ---- */
  const startLevelMeter = useCallback((stream: MediaStream) => {
    startedAt.current = Date.now();
    setSeconds(0);
    window.clearInterval(timer.current);
    timer.current = window.setInterval(
      () => setSeconds(Math.floor((Date.now() - startedAt.current) / 1000)),
      250,
    );
    try {
      const Ctx = window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
      if (!Ctx) return;
      const ctx = new Ctx();
      void ctx.resume();
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 256;
      ctx.createMediaStreamSource(stream).connect(analyser);
      const data = new Uint8Array(analyser.frequencyBinCount);
      const tick = () => {
        analyser.getByteTimeDomainData(data);
        setLevel(Math.min(1, rmsLevel(data) * 4));
        if (phaseRef.current === "recording")
          levelRaf.current = requestAnimationFrame(tick);
        else void ctx.close().catch(() => {});
      };
      levelRaf.current = requestAnimationFrame(tick);
    } catch { /* meter is decoration; recording continues without it */ }
  }, []);

  const start = useCallback(async () => {
    if (phaseRef.current === "recording" || phaseRef.current === "dictating" ||
        phaseRef.current === "transcribing")
      return;
    setNote("");
    setInterim("");
    if (!canRecord() || serverSttKnownUnavailable()) {
      unlockSpeech();
      setNote(serverSttKnownUnavailable()
        ? "Server transcription isn't available, so this is browser dictation — your words go to the browser vendor to transcribe."
        : "This browser can't record audio here, so this is browser dictation.");
      startDictation(false);
      return;
    }
    const stream = await openMic();
    if (!stream) return;
    if (beginRecording(stream)) {
      setPhase("recording");
      startLevelMeter(stream);
    } else {
      startDictation(false);
    }
  }, [beginRecording, openMic, startDictation, startLevelMeter]);

  const stopAndSend = useCallback(async () => {
    if (phaseRef.current === "dictating") {
      const rec = recog.current;
      recog.current = null;
      stopLevelMeter();
      try { rec?.stop(); } catch { /* already stopped */ }
      deliver(dictationFinal.current || interim);
      return;
    }
    if (!recorder.current || phaseRef.current !== "recording") return;
    stopLevelMeter();
    const blob = await finishRecording();
    if (!blob) {
      setError("That recording was empty — hold the mic a moment longer.");
      setPhase(callRef.current ? "listening" : "idle");
      return;
    }
    await transcribeBlob(blob);
  }, [deliver, finishRecording, interim, stopLevelMeter, transcribeBlob]);

  const cancelCapture = useCallback(() => {
    const rec = recorder.current;
    recorder.current = null;
    if (rec && rec.state !== "inactive") {
      rec.onstop = null;
      try { rec.stop(); } catch { /* noop */ }
    }
    const sr = recog.current;
    recog.current = null;
    try { sr?.stop(); } catch { /* noop */ }
    stopLevelMeter();
    setInterim("");
    if (phaseRef.current !== "speaking")
      setPhase(callRef.current ? "listening" : "idle");
  }, [stopLevelMeter]);

  /* ---- spoken replies: sentence pipeline with prefetch ---- */
  const stopSpeaking = useCallback(() => {
    speakToken.current += 1;
    speechQueue.current = [];
    try { window.speechSynthesis?.cancel(); } catch { /* noop */ }
    const el = audioEl.current;
    if (el) {
      el.pause();
      el.removeAttribute("src");
      el.load();
      audioEl.current = null;
    }
    if (phaseRef.current === "speaking")
      setPhase(callRef.current ? "listening" : "idle");
  }, []);
  const stopSpeakingRef = useRef(stopSpeaking);
  stopSpeakingRef.current = stopSpeaking;

  const playBlob = useCallback((blob: Blob, token: number) =>
    new Promise<boolean>((resolve) => {
      if (speakToken.current !== token) { resolve(true); return; }
      const url = URL.createObjectURL(blob);
      // Reuse the gesture-unlocked element (see unlockAudio).
      const el = unlockAudio() || new Audio();
      audioEl.current = el;
      el.src = url;
      setPhase("speaking");
      let settled = false;
      const done = (ok: boolean) => {
        if (settled) return;
        settled = true;
        URL.revokeObjectURL(url);
        if (audioEl.current === el) audioEl.current = null;
        resolve(ok);
      };
      el.onended = () => done(true);
      el.onerror = () => done(false);
      el.play().catch(() => done(false));
    }), []);

  const speakSentenceSynth = useCallback((text: string, token: number) =>
    new Promise<boolean>((resolve) => {
      const synth = window.speechSynthesis;
      if (!synth) { resolve(false); return; }
      if (speakToken.current !== token) { resolve(true); return; }
      setPhase("speaking");
      synth.resume();
      const u = new SpeechSynthesisUtterance(text);
      u.lang = navigator.language || "en-GB";
      u.rate = 1.02;
      let settled = false;
      const done = (ok: boolean) => {
        if (!settled) { settled = true; resolve(ok); }
      };
      u.onend = () => done(true);
      u.onerror = (e) => done(e.error === "canceled" || e.error === "interrupted");
      synth.speak(u);
      // iOS sometimes accepts speak() and never starts it; don't
      // hang the queue (or the call) forever on a dead utterance.
      window.setTimeout(() => { if (!synth.speaking) done(false); },
        Math.max(4000, text.length * 120));
    }), []);

  const fetchSentenceAudio = useCallback(async (text: string): Promise<Blob | null> => {
    if (ttsUnavailable.current) return null;
    try {
      // Filler phrases are pre-synthesised server-side: instant.
      const { blob, contentType } = text.trim() === "One moment."
        ? await api.atlasFiller(0)
        : await api.atlasTts(text.slice(0, 1000));
      if (contentType.includes("audio/") && blob.size) return blob;
      throw new Error("empty TTS response");
    } catch (e) {
      if (isUnavailable(e)) ttsUnavailable.current = true;
      else setNote(
        `Server voice failed (${errorMessage(e)}) — using this device's voice instead.`);
      return null;
    }
  }, []);

  const runSpeechQueue = useCallback(async () => {
    if (speechRunning.current) return;
    speechRunning.current = true;
    const token = speakToken.current;
    try {
      let nextFetch: Promise<Blob | null> | null = null;
      while (speechQueue.current.length && speakToken.current === token) {
        const sentence = speechQueue.current.shift() as string;
        const fetchPromise = nextFetch ?? fetchSentenceAudio(sentence);
        nextFetch = null;
        const blob = await fetchPromise;
        if (speakToken.current !== token) return;
        // Prefetch the next sentence while this one plays.
        if (speechQueue.current.length)
          nextFetch = fetchSentenceAudio(speechQueue.current[0]);
        let spoke = false;
        if (blob) spoke = await playBlob(blob, token);
        if (!spoke && speakToken.current === token)
          spoke = await speakSentenceSynth(sentence, token);
        if (!spoke && speakToken.current === token)
          setError(
            "Atlas couldn't play its voice reply on this device — the text reply is above. Tap the orb, then ask again.");
      }
    } finally {
      speechRunning.current = false;
      if (speakToken.current === token && phaseRef.current === "speaking")
        setPhase(callRef.current ? "listening" : "idle");
      // Sentences enqueued while we were finishing.
      if (speechQueue.current.length) void runSpeechQueueRef.current();
    }
  }, [fetchSentenceAudio, playBlob, speakSentenceSynth]);
  const runSpeechQueueRef = useRef(runSpeechQueue);
  runSpeechQueueRef.current = runSpeechQueue;

  const enqueueSpeech = useCallback((text: string) => {
    if (text.trim() !== "One moment.")
      window.clearTimeout(fillerTimer.current);
    const chunksToSpeak = sentenceChunks(text);
    if (!chunksToSpeak.length) return;
    speechQueue.current.push(...chunksToSpeak);
    void runSpeechQueue();
  }, [runSpeechQueue]);

  enqueueRef.current = enqueueSpeech;

  const speak = useCallback(async (text: string) => {
    const clean = text.trim();
    if (!clean) return;
    stopSpeaking();
    enqueueSpeech(clean);
  }, [enqueueSpeech, stopSpeaking]);

  // Dictation-fallback call: resume listening only once Atlas has
  // finished thinking and speaking (echo guard, see armSilence).
  useEffect(() => {
    if (!callActive || !dictationLoop.current || busy || muted) return;
    if (phase === "speaking" || phase === "dictating" ||
        phase === "transcribing" || recog.current) return;
    startDictation(true);
  }, [busy, callActive, muted, phase, startDictation]);

  // Mode switch mid-call: hands-free starts the VAD loop, PTT stops it.
  useEffect(() => {
    if (!callRef.current) return;
    if (mode === "handsfree" && sharedStream) {
      setPhase((p) => (p === "idle" ? "listening" : p));
      startVadLoop(sharedStream);
    } else if (mode === "ptt") {
      stopVadLoop();
    }
  }, [mode, startVadLoop, stopVadLoop]);

  // Mic permission state where the browser exposes it (Chrome/Edge;
  // Safari/Firefox simply stay "unknown" until Start call).
  useEffect(() => {
    let cancelled = false;
    try {
      navigator.permissions
        ?.query({ name: "microphone" as never })
        .then((status) => {
          if (cancelled) return;
          const apply = () =>
            setMicState(status.state === "granted" ? "granted"
              : status.state === "denied" ? "denied" : "unknown");
          apply();
          status.onchange = apply;
        })
        .catch(() => {});
    } catch { /* permissions API absent — Start call is the probe */ }
    return () => { cancelled = true; };
  }, []);

  // Never leave capture/speech running past unmount.
  useEffect(() => () => {
    callRef.current = false;
    cancelCapture();
    stopSpeaking();
    stopVadLoop();
  }, [cancelCapture, stopSpeaking, stopVadLoop]);

  return {
    phase,
    interim,
    error,
    note,
    level,
    seconds,
    mode,
    setMode,
    callActive,
    muted,
    micState,
    startCall,
    endCall,
    setMuted,
    start,
    stopAndSend,
    cancelCapture,
    speak,
    enqueueSpeech,
    stopSpeaking,
    clearError: () => { setError(""); setNote(""); },
  };
}
