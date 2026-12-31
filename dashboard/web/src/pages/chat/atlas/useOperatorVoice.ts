import { useCallback, useEffect, useRef, useState } from "react";
import {
  api, asApiError, blobToBase64, errorMessage, isUnavailable,
} from "../../../lib/api";
import {
  speechCtor,
  type SpeechRecognitionLike,
} from "../attachments";
import {
  FILLER_DELAY_MS,
  correctAgentNames,
  isTrivialUtterance,
  extensionForMime,
  isIOSLike,
  pickMimeType,
  sentenceChunks,
  transcriptOf,
} from "./operator";
import {
  PCM_RATE, PreRollBuffer, Vad, downsampleTo16k, pcm16Bytes, rmsLevel,
  type VadAtlasState, type VadMode,
} from "./vad";
import {
  ProviderLocks, SpeechQueue, isCsrfError, shouldFallback,
  type PlaybackOutcome, type SpeechItem, type SpeechKind,
} from "./speech";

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
 * Echo: getUserMedia asks for echoCancellation but NOT
 * noiseSuppression/autoGainControl (both mangle quiet iPad speech
 * before STT sees it), the VAD ignores the TTS guard window and
 * demands sustained speech above an echo-level bar for barge-in,
 * and the noise floor never adapts on Atlas's own voice.
 *
 * Capture: raw PCM runs continuously into a ~600ms pre-roll ring
 * (ScriptProcessor; MediaRecorder is the fallback where PCM capture
 * is unavailable), so utterances keep their first word. While the
 * user talks, cumulative PCM16 goes to the partial endpoint every
 * ~500ms for a live interim caption + semantic endpointing;
 * speech-end sends the final.
 * Barge-in (speaking or thinking) stops TTS and fires onBargeIn so
 * the caller cancels the busy turn — the new utterance is a
 * redirect, and the old reply never speaks.
 *
 * Fallbacks, in order, never a dead end: server STT/TTS -> browser
 * dictation/speechSynthesis (labelled honestly) -> text.
 *
 * iOS: mic permission lasts one PWA launch (WebKit 327237), so the
 * stream is kept for the launch while Atlas is on screen, and
 * speechSynthesis is unlocked synchronously inside the tap handler.
 * Leaving the app (visibility hidden/pagehide/freeze) stops every
 * mic track and recognizer; returning never reopens it silently —
 * the next call/dictation tap reacquires it.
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
/* AEC on (barge-in depends on it); NS/AGC off — they pump and
 * clip quiet speech on iPad and STT does better on the raw signal.
 * ideal:false so a browser that cannot disable them still opens. */
const MIC_CONSTRAINTS = {
  echoCancellation: true,
  noiseSuppression: { ideal: false },
  autoGainControl: { ideal: false },
  channelCount: { ideal: 1 },
};

let sharedStream: MediaStream | null = null;
/** Fully release the shared mic (not merely disable tracks), so
 *  the OS microphone indicator goes out when Atlas leaves screen. */
function stopSharedMic(): void {
  const stream = sharedStream;
  sharedStream = null;
  stream?.getTracks().forEach((t) => {
    t.onmute = null;
    t.onended = null;
    try { t.stop(); } catch { /* noop */ }
  });
}
/* Panes share the stream: one pane ending its call must not
   disable tracks under another pane's live call (that handed
   the survivor exact-zero PCM). */
let activeCalls = 0;

/* Wake/call mic handoff, synchronous events (wake.ts listens):
   stop wake SR BEFORE getUserMedia/dictation opens capture —
   Safari hands a silent stream/context to whoever asks second —
   and resume it the moment the call ends, inside the End tap so
   the restart carries user activation. force=true (endCall)
   clears stale phase holds; a plain resume still respects a
   speaking/recording phase from another pane. */
export function stopWakeForCall(): Promise<void> {
  /* Resolves when wake SR has actually released the mic (ack from
     wake.ts after abort), bounded so a wedged recognizer cannot
     block the call. Fire-and-forget was the race: getUserMedia
     opened while Safari still held the mic for wake SR and the
     call captured digital zero. */
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      window.removeEventListener("atlas:wake-stopped", finish);
      resolve();
    };
    try {
      window.addEventListener("atlas:wake-stopped", finish);
      window.dispatchEvent(new window.CustomEvent("atlas:wake-stop"));
    } catch { finish(); return; }
    window.setTimeout(finish, 1500);
  });
}
export function resumeWake(force = false): void {
  try {
    window.dispatchEvent(new window.CustomEvent("atlas:wake-resume", {
      detail: { force },
    }));
  } catch { /* wake is best-effort */ }
}

async function micStream(forceNew = false): Promise<MediaStream> {
  if (document.hidden) throw new DOMException("Atlas is off screen", "AbortError");
  if (forceNew) stopSharedMic();
  if (sharedStream && sharedStream.getAudioTracks().some(
        (t) => t.readyState === "live" && t.enabled && !t.muted)) {
    // A stream opened by an older build/launch may still carry
    // NS/AGC; re-apply the current constraints best-effort.
    await Promise.all(sharedStream.getAudioTracks().map((t) =>
      t.applyConstraints(MIC_CONSTRAINTS).catch(() => {})));
    return sharedStream;
  }
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: MIC_CONSTRAINTS,
  });
  if (document.hidden) {
    stream.getTracks().forEach((t) => { try { t.stop(); } catch { /* noop */ } });
    throw new DOMException("Atlas is off screen", "AbortError");
  }
  sharedStream = stream;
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
/* Output level for the call logo: the shared element is routed
 * through an analyser once, inside the unlock gesture. If the
 * context cannot start, playback stays direct and outputLevel()
 * falls back to a speaking envelope (synth has no analyser). */
let outputCtx: AudioContext | null = null;
let outputAnalyser: AnalyserNode | null = null;
let synthSpeakingSince = 0;

export function outputLevel(): number {
  if (outputAnalyser && outputCtx?.state === "running") {
    const data = new Uint8Array(outputAnalyser.fftSize);
    outputAnalyser.getByteTimeDomainData(data);
    return Math.min(1, rmsLevel(data) * 3.2);
  }
  if (synthSpeakingSince) {
    const t = (Date.now() - synthSpeakingSince) / 1000;
    return 0.35 + 0.3 * Math.abs(Math.sin(t * 7.3)) *
      (0.6 + 0.4 * Math.sin(t * 2.1));
  }
  return 0;
}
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
    if (!outputCtx) {
      try {
        const Ctx = window.AudioContext ||
          (window as unknown as { webkitAudioContext?: typeof AudioContext })
            .webkitAudioContext;
        if (Ctx) {
          const ctx = new Ctx();
          void ctx.resume();
          const source = ctx.createMediaElementSource(sharedAudio);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 512;
          source.connect(analyser);
          analyser.connect(ctx.destination);
          outputCtx = ctx;
          outputAnalyser = analyser;
        }
      } catch { outputCtx = null; outputAnalyser = null; }
    } else if (outputCtx.state === "suspended") {
      void outputCtx.resume().catch(() => {});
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

/** Stop spoken output and suspend its context on app exit. The
 *  element/context are reused after the next user tap unlocks them. */
function suspendOutputAudio(): void {
  stopAllSpeech();
  if (outputCtx && outputCtx.state === "running")
    void outputCtx.suspend().catch(() => {});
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

/** Live voice diagnostics for the call-screen debug overlay. */
export type VoiceDebug = {
  phase: VoicePhase;
  atlasState: VadAtlasState;
  level: number; // raw RMS 0..1
  floor: number;
  threshold: number;
  lastEvent: string;
  interim: string;
  finalTranscript: string;
  micSettings: string;
  sampleRate: number;
  capture: string; // "pcm16+preroll" | "mediarecorder" | "dictation"
  endpointReason: string;
  endpointRequiredMs: number;
  endpointSilenceMs: number;
  endpointSpeechMs: number;
  partialAgeMs: number;
  partialStableMs: number;
  pauses: number;
};

export type EnqueueSpeechOpts = {
  /** Stable per-turn key; sentence ids derive from it so the same
   *  reply arriving via another pane/path is deduped, not replayed. */
  dedupeKey?: string;
  kind?: SpeechKind;
  /** Reply group for the one-provider-per-reply lock. */
  group?: string;
};

export type OperatorVoice = {
  debug: VoiceDebug;
  phase: VoicePhase;
  interim: string;
  error: string;
  note: string;
  level: number; // 0..1 mic level while listening/recording
  seconds: number;
  mode: VadMode;
  setMode: (mode: VadMode) => void;
  callActive: boolean;
  /** Capture is digital-zero (mic open, no signal) — UI must not
   *  claim "Listening" while this is true. */
  captureSilent: boolean;
  /** A capture recovery attempt/retry is actually in flight or
   *  scheduled. False + captureSilent = recovery gave up; the UI
   *  must say so instead of "reconnecting…" forever. */
  captureRecovering: boolean;
  muted: boolean;
  micState: MicState;
  startCall: () => Promise<void>;
  endCall: () => void;
  setMuted: (muted: boolean) => void;
  start: () => Promise<void>;
  stopAndSend: () => Promise<void>;
  cancelCapture: () => void;
  speak: (text: string, opts?: EnqueueSpeechOpts) => Promise<void>;
  enqueueSpeech: (text: string, opts?: EnqueueSpeechOpts) => void;
  /** 0..1 level of Atlas's voice right now (call-logo pulse). */
  outputLevel: () => number;
  stopSpeaking: () => void;
  clearError: () => void;
};

/* ---- spoken replies: ONE queue for the whole app ----
 *
 * Every mounted Conversation pane (split view) runs its own
 * useOperatorVoice and streaming effect, so a per-instance queue
 * meant two queues fighting over the shared <audio> element: one
 * pane's play() rejected with AbortError when the other swapped
 * src, and that pane "fell back" to speechSynthesis — the reply
 * in the normal voice, then again in the robot voice. Now the
 * queue, runner and generation are module-level, sentences carry
 * stable ids (turn + offset, see speech.ts), duplicates from any
 * pane/path are dropped, and the synth fallback fires only when
 * server playback never actually started. */
const speechQueue = new SpeechQueue();
let speechRunning = false;
let ttsUnavailable = false;
let anonSpeechSeq = 0;
let fillerSeq = 0;
let voiceSourceSeq = 0;
let pendingPlayback: ((o: PlaybackOutcome) => void) | null = null;

type SpeechEvent =
  | { type: "speaking" }
  | { type: "idle" }
  | { type: "error"; message: string }
  | { type: "note"; message: string };
const speechListeners = new Set<(e: SpeechEvent) => void>();
function notifySpeech(e: SpeechEvent): void {
  for (const fn of speechListeners) fn(e);
}

function speechBusy(): boolean {
  return speechRunning || speechQueue.length > 0;
}

function stopAllSpeech(): void {
  speechQueue.clear(); // bumps generation: in-flight is stale
  synthSpeakingSince = 0;
  try { window.speechSynthesis?.cancel(); } catch { /* noop */ }
  if (sharedAudio) {
    sharedAudio.pause();
    sharedAudio.removeAttribute("src");
    sharedAudio.load();
  }
  const pending = pendingPlayback;
  pendingPlayback = null;
  pending?.("interrupted");
  notifySpeech({ type: "idle" });
}

function playBlob(blob: Blob, generation: number): Promise<PlaybackOutcome> {
  return new Promise((resolve) => {
    if (speechQueue.generation !== generation) {
      resolve("interrupted");
      return;
    }
    const url = URL.createObjectURL(blob);
    // Reuse the gesture-unlocked element (see unlockAudio).
    const el = unlockAudio() || new Audio();
    el.src = url;
    let started = false;
    let settled = false;
    const done = (outcome: PlaybackOutcome) => {
      if (settled) return;
      settled = true;
      URL.revokeObjectURL(url);
      if (pendingPlayback === done) pendingPlayback = null;
      resolve(outcome);
    };
    pendingPlayback = done;
    el.onplaying = () => { started = true; };
    el.onended = () => done("played");
    // An error/rejection AFTER playback began (or after audible
    // progress) is not "never spoke": falling back here repeated
    // the sentence in the robot voice. Only a failure before any
    // audio started earns the synth fallback.
    el.onerror = () =>
      done(started || el.currentTime > 0 ? "played" : "never-started");
    void (async () => {
      if (outputCtx?.state === "suspended")
        await outputCtx.resume().catch(() => {});
      if (settled) return;
      notifySpeech({ type: "speaking" });
      el.play().then(
        () => { started = true; },
        () => done(started || el.currentTime > 0
          ? "played" : "never-started"),
      );
    })();
  });
}

function speakSentenceSynth(
  text: string, generation: number,
): Promise<PlaybackOutcome> {
  return new Promise((resolve) => {
    const synth = window.speechSynthesis;
    if (!synth) { resolve("never-started"); return; }
    if (speechQueue.generation !== generation) {
      resolve("interrupted");
      return;
    }
    notifySpeech({ type: "speaking" });
    synth.resume();
    const u = new SpeechSynthesisUtterance(text);
    u.lang = navigator.language || "en-GB";
    u.rate = 1.02;
    let started = false;
    let settled = false;
    const done = (outcome: PlaybackOutcome) => {
      if (settled) return;
      settled = true;
      synthSpeakingSince = 0;
      if (pendingPlayback === done) pendingPlayback = null;
      resolve(outcome);
    };
    pendingPlayback = done;
    u.onstart = () => {
      started = true;
      synthSpeakingSince = Date.now();
    };
    u.onend = () => done("played");
    u.onerror = (e) => done(
      e.error === "canceled" || e.error === "interrupted"
        ? "interrupted"
        : started ? "played" : "never-started");
    synth.speak(u);
    // iOS sometimes accepts speak() and never starts it; don't hang
    // the queue forever — but cancel, or it may start late and talk
    // over the next sentence. If it DID start and onend never
    // comes, treat as played (never repeat) and unstick the queue.
    window.setTimeout(() => {
      if (settled) return;
      if (!started && !synth.speaking) {
        try { synth.cancel(); } catch { /* noop */ }
        done("never-started");
      }
    }, Math.max(4000, text.length * 120));
    window.setTimeout(() => {
      if (settled || !started) return;
      try { synth.cancel(); } catch { /* noop */ }
      done("played");
    }, Math.max(12000, text.length * 220));
  });
}

const providerLocks = new ProviderLocks();
const notedGroups = new Set<string>();

/* Single-flight CSRF refresh: concurrent sentence fetches hitting
 * "Invalid CSRF token" share one /auth/me round-trip (which
 * re-issues the cookie), then each retries its TTS request with
 * the fresh token instead of dropping to the device voice. */
let csrfRefresh: Promise<void> | null = null;
function refreshCsrfToken(): Promise<void> {
  csrfRefresh ??= api.me()
    .then(() => undefined)
    .catch(() => undefined)
    .finally(() => { csrfRefresh = null; });
  return csrfRefresh;
}

type SentenceAudio = { blob: Blob | null; error: string };

async function fetchSentenceAudio(text: string): Promise<SentenceAudio> {
  if (ttsUnavailable) return { blob: null, error: "" };
  let lastError = "";
  // CSRF rejections get refresh+retry (twice); anything else is a
  // real server failure for the provider-lock logic to judge.
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      // Filler phrases are pre-synthesised server-side: instant.
      const { blob, contentType } = text.trim() === "One moment."
        ? await api.atlasFiller(0)
        : await api.atlasTts(text.slice(0, 1000));
      if (contentType.includes("audio/") && blob.size)
        return { blob, error: "" };
      throw new Error("empty TTS response");
    } catch (e) {
      lastError = errorMessage(e);
      if (isUnavailable(e)) {
        ttsUnavailable = true;
        return { blob: null, error: "" };
      }
      if (isCsrfError(asApiError(e).status, lastError) && attempt < 2) {
        await refreshCsrfToken();
        continue;
      }
      return { blob: null, error: lastError };
    }
  }
  return { blob: null, error: lastError };
}

function noteOncePerGroup(group: string, message: string): void {
  if (notedGroups.has(group)) return;
  notedGroups.add(group);
  while (notedGroups.size > 64)
    notedGroups.delete(notedGroups.values().next().value as string);
  notifySpeech({ type: "note", message });
}

async function runSpeechQueue(): Promise<void> {
  if (speechRunning) return;
  speechRunning = true;
  const generation = speechQueue.generation;
  try {
    // Prefetch is keyed by sentence id: queue order can change
    // (announcement jumps ahead, filler dropped), and reusing a
    // fetch by position spoke the wrong sentence's audio.
    const prefetches = new Map<string, Promise<SentenceAudio>>();
    while (speechQueue.length && speechQueue.generation === generation) {
      const item = speechQueue.shift() as SpeechItem;
      const locked = providerLocks.get(item.group);
      let audio: SentenceAudio = { blob: null, error: "" };
      if (locked !== "device") {
        audio = await (prefetches.get(item.id) ??
          fetchSentenceAudio(item.text));
        prefetches.delete(item.id);
        if (speechQueue.generation !== generation) return;
        // Server-locked reply + failed fetch (e.g. CSRF that a
        // refresh did not cure): retry the server once more
        // rather than mixing the robot voice into this reply.
        if (!audio.blob && locked === "server") {
          await refreshCsrfToken();
          audio = await fetchSentenceAudio(item.text);
          if (speechQueue.generation !== generation) return;
        }
      }
      // Keep two chunks warming while this one plays. Piper is
      // serial server-side, so this pipelines synthesis behind
      // playback instead of exposing a gap between sentences.
      for (const upcoming of speechQueue.peekMany(2)) {
        if (providerLocks.get(upcoming.group) !== "device" &&
            !prefetches.has(upcoming.id))
          prefetches.set(upcoming.id, fetchSentenceAudio(upcoming.text));
      }

      let outcome: PlaybackOutcome = "never-started";
      if (audio.blob) {
        outcome = await playBlob(audio.blob, generation);
        if (outcome === "played") providerLocks.lock(item.group, "server");
        else if (shouldFallback(outcome) && locked === "server" &&
                 speechQueue.generation === generation) {
          // Playback never started mid-reply: one more try on the
          // same server audio, never the device voice.
          outcome = await playBlob(audio.blob, generation);
        }
      }
      if (shouldFallback(outcome) &&
          speechQueue.generation === generation) {
        if (locked === "server") {
          // Whole-reply rule: a server reply that dies mid-way
          // goes quiet (text is on screen), it does not change
          // voices halfway through.
          noteOncePerGroup(item.group,
            `Server voice failed mid-reply (${audio.error || "playback failed"}) — not switching voices; the text reply is above.`);
          continue;
        }
        // First sentence: device fallback locks the WHOLE reply.
        providerLocks.lock(item.group, "device");
        if (audio.error)
          noteOncePerGroup(item.group,
            `Server voice failed (${audio.error}) — using this device's voice for this reply.`);
        outcome = await speakSentenceSynth(item.text, generation);
      }
      if (outcome === "never-started" &&
          speechQueue.generation === generation)
        notifySpeech({
          type: "error",
          message: "Atlas couldn't play its voice reply on this device — the text reply is above. Tap the orb, then ask again.",
        });
    }
  } finally {
    speechRunning = false;
    if (speechQueue.generation === generation && !speechQueue.length)
      notifySpeech({ type: "idle" });
    // Sentences enqueued while we were finishing / after a stop.
    if (speechQueue.length) void runSpeechQueue();
  }
}

function enqueueSpeechItems(
  text: string, opts: EnqueueSpeechOpts = {},
): void {
  const kind: SpeechKind = opts.kind ??
    (text.trim() === "One moment." ? "filler" : "reply");
  const base = opts.dedupeKey ??
    (kind === "filler" ? `filler:${++fillerSeq}` : `anon:${++anonSpeechSeq}`);
  const chunksToSpeak = sentenceChunks(text);
  let queued = false;
  // enqueueNext unshifts: walk announce chunks backwards so a
  // multi-sentence announcement keeps its order at the head.
  const order = chunksToSpeak.map((chunk, i) => ({ chunk, i }));
  if (kind === "announce") order.reverse();
  order.forEach(({ chunk, i }) => {
    const item: SpeechItem = {
      id: `${base}#${i}`, text: chunk, kind,
      group: opts.group ?? base,
    };
    queued = (kind === "announce"
      ? speechQueue.enqueueNext(item)
      : speechQueue.enqueue(item)) || queued;
  });
  if (queued) void runSpeechQueue();
}

export function useOperatorVoice({
  onTranscript,
  onBargeIn,
  busy = false,
}: {
  onTranscript: (text: string) => void;
  /** User talked over Atlas (speaking or thinking): caller cancels
   *  the busy turn and drops its pending spoken reply. */
  onBargeIn?: () => void;
  /** A turn is running: speech now barges in and redirects it. */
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
  const [captureSilent, setCaptureSilent] = useState(false);
  const [captureRecovering, setCaptureRecovering] = useState(false);
  const [debug, setDebug] = useState<VoiceDebug>({
    phase: "idle", atlasState: "listening", level: 0, floor: 0,
    threshold: 0, lastEvent: "—", interim: "", finalTranscript: "",
    micSettings: "", sampleRate: 0, capture: "—",
    endpointReason: "waiting", endpointRequiredMs: 0,
    endpointSilenceMs: 0, endpointSpeechMs: 0,
    partialAgeMs: -1, partialStableMs: -1, pauses: 0,
  });
  const [muted, setMutedState] = useState(false);
  const [micState, setMicState] = useState<MicState>("unknown");

  const recorder = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const recog = useRef<SpeechRecognitionLike | null>(null);
  const dictationFinal = useRef("");
  const levelRaf = useRef(0);
  const timer = useRef(0);
  const startedAt = useRef(0);
  const phaseRef = useRef<VoicePhase>("idle");
  phaseRef.current = phase;
  /* Wake-word guard: broadcast phase so the dashboard-wide wake
     recognizer pauses while Atlas speaks/records (its own TTS saying
     "Atlas" must never wake it) and resumes after. */
  const voiceSource = useRef(0);
  if (!voiceSource.current) voiceSource.current = ++voiceSourceSeq;
  useEffect(() => {
    // Source-tagged: split panes each broadcast, and one pane's
    // idle must not cancel another pane's speaking (wake pulse).
    window.dispatchEvent(
      new window.CustomEvent("atlas:voice-phase", {
        detail: { phase, source: voiceSource.current },
      }),
    );
  }, [phase]);
  /* Heartbeat + unmount idle: wake prunes phase sources silent
     >45s, so a live pane re-broadcasts every 15s and an unmounting
     pane explicitly releases its hold — a stale "speaking" from a
     closed pane must never wedge wake paused forever. */
  useEffect(() => {
    const beat = window.setInterval(() => {
      window.dispatchEvent(
        new window.CustomEvent("atlas:voice-phase", {
          detail: { phase: phaseRef.current, source: voiceSource.current },
        }),
      );
    }, 15_000);
    return () => {
      window.clearInterval(beat);
      window.dispatchEvent(
        new window.CustomEvent("atlas:voice-phase", {
          detail: { phase: "idle", source: voiceSource.current },
        }),
      );
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const onTranscriptRef = useRef(onTranscript);
  onTranscriptRef.current = onTranscript;
  const busyRef = useRef(busy);
  busyRef.current = busy;
  const callRef = useRef(false);
  const pageAwayRef = useRef(document.hidden);
  const mutedRef = useRef(false);
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const vad = useRef(new Vad());
  const analyserCtx = useRef<AudioContext | null>(null);
  const analyserNode = useRef<AnalyserNode | null>(null);
  const utteranceHasSpeech = useRef(false);
  const dictationLoop = useRef(false);
  const fillerTimer = useRef(0);
  const enqueueRef = useRef<(text: string) => void>(() => {});
  const onBargeInRef = useRef(onBargeIn);
  onBargeInRef.current = onBargeIn;
  const interimRef = useRef("");
  interimRef.current = interim;
  // PCM capture: pre-roll ring + current utterance chunks (16kHz).
  const preRoll = useRef(new PreRollBuffer());
  const utteranceChunks = useRef<Float32Array[]>([]);
  const utteranceActive = useRef(false);
  const utteranceId = useRef(0);
  const partialTimer = useRef(0);
  const partialInFlight = useRef(false);
  const pcmAvailable = useRef(false);
  const captureRate = useRef(0);
  const micSettingsRef = useRef("");
  const micRateRef = useRef(0);
  const atlasStateRef = useRef<VadAtlasState>("listening");
  const rawLevelRef = useRef(0);
  const finalTranscriptRef = useRef("");
  const lastDebugAt = useRef(0);
  /* Digital-zero capture watchdog (2026-12-31: server STT logged
     rms=0.0 peak=0.0 for every 02:55/02:58 utterance while the UI
     said LISTENING / "didn't catch that"). A real mic dithers;
     exact-zero PCM means wake SR still holds the mic, the track
     was disabled/muted under us, or the context was interrupted.
     Track it, recover automatically, never send zeros to STT. */
  const captureZeroSince = useRef(0);
  const captureSilentRef = useRef(false);
  const recovering = useRef(false);
  const lastRecoveryAt = useRef(0);
  const recoveryRound = useRef(0);
  const recoveryTimer = useRef(0);
  const captureNodes = useRef<{
    source: MediaStreamAudioSourceNode;
    proc: ScriptProcessorNode | null;
    sink: GainNode | null;
  } | null>(null);
  const countedCall = useRef(false);
  const recoverRef = useRef<() => Promise<boolean>>(
    async () => false);
  const markCaptureSilent = useCallback((silent: boolean) => {
    captureSilentRef.current = silent;
    setCaptureSilent(silent);
  }, []);

  const updateDebug = useCallback((over: Partial<VoiceDebug> = {}) => {
    lastDebugAt.current = Date.now();
    setDebug({
      phase: phaseRef.current,
      atlasState: atlasStateRef.current,
      level: rawLevelRef.current,
      floor: vad.current.noiseFloor,
      threshold: vad.current.lastThreshold,
      lastEvent: vad.current.lastEvent || "—",
      interim: interimRef.current,
      finalTranscript: finalTranscriptRef.current,
      micSettings: micSettingsRef.current,
      sampleRate: captureRate.current || micRateRef.current,
      capture: dictationLoop.current ? "dictation"
        : pcmAvailable.current ? "pcm16+preroll" : "mediarecorder",
      endpointReason: vad.current.endpointDebug.reason,
      endpointRequiredMs: vad.current.endpointDebug.requiredSilenceMs,
      endpointSilenceMs: vad.current.endpointDebug.silenceMs,
      endpointSpeechMs: vad.current.endpointDebug.speechMs,
      partialAgeMs: vad.current.endpointDebug.partialAgeMs,
      partialStableMs: vad.current.endpointDebug.partialStableMs,
      pauses: vad.current.endpointDebug.pauses,
      ...over,
    });
  }, []);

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

  const deliver = useCallback((
    text: string, opts?: { heardSpeech?: boolean },
  ) => {
    // Browser-dictation transcripts bypass the server STT name
    // correction; apply the same fix here so "Jonas Clor" reaches
    // the brain as "ask Claude" whichever lane transcribed it.
    const clean = correctAgentNames(text.trim());
    if (clean) finalTranscriptRef.current = clean;
    setInterim("");
    updateDebug({ interim: "", finalTranscript: finalTranscriptRef.current });
    if (!clean) {
      if (callRef.current && modeRef.current === "handsfree") {
        setPhase("listening");
        return;
      }
      /* "Didn't catch" is only for genuine silence. Sound reached
         us but STT returned nothing: say that, not silence. */
      setError(opts?.heardSpeech
        ? "I heard sound but couldn't make out the words — try again a bit closer, or type it."
        : "I didn't catch that — try again, or type it.");
      setPhase("idle");
      return;
    }
    setPhase(callRef.current ? "listening" : "idle");
    onTranscriptRef.current(clean);
    // Backchannel for a SLOW turn only: if no spoken reply has
    // started within FILLER_DELAY_MS (1.4s), say "One moment." —
    // perceived latency drops while the answer cooks. Never for
    // trivial utterances ("hello" -> filler -> "hello" is Atlas
    // stalling, Dominic dogfood); cancelled the moment real
    // speech is enqueued (see enqueueSpeech) and re-checked
    // against the shared speech queue at fire time.
    if (callRef.current && !isTrivialUtterance(clean)) {
      let fillerOn = true;
      try {
        const raw = localStorage.getItem("atlas.operator.settings.v1");
        if (raw && JSON.parse(raw).voice_filler === false) fillerOn = false;
      } catch { /* default on */ }
      if (fillerOn) {
        window.clearTimeout(fillerTimer.current);
        fillerTimer.current = window.setTimeout(() => {
          if (callRef.current && phaseRef.current !== "speaking" &&
              phaseRef.current !== "recording" &&
              phaseRef.current !== "dictating" &&
              !speechBusy())
            enqueueRef.current("One moment.");
        }, FILLER_DELAY_MS);
      }
    }
  }, [updateDebug]);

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

  const transcribeBlob = useCallback(async (
    blob: Blob, filename?: string, format?: string,
    opts?: { heardSpeech?: boolean },
  ) => {
    setPhase("transcribing");
    updateDebug({ phase: "transcribing" });
    const mime = blob.type || "audio/webm";
    try {
      const b64 = await blobToBase64(blob);
      const r = await api.atlasTranscribe(
        b64, mime, filename || `utterance.${extensionForMime(mime)}`,
        format ? { format } : undefined);
      deliver(transcriptOf(r), opts);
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
  }, [deliver, updateDebug]);

  /* ---- PCM utterance: pre-roll in, partials live, final on end ---- */
  const utteranceSamples = useCallback((): Float32Array => {
    const total = utteranceChunks.current.reduce((n, c) => n + c.length, 0);
    const out = new Float32Array(total);
    let at = 0;
    for (const c of utteranceChunks.current) { out.set(c, at); at += c.length; }
    return out;
  }, []);

  const sendPartial = useCallback(async (id: number) => {
    if (!utteranceActive.current || utteranceId.current !== id ||
        partialInFlight.current)
      return;
    const samples = utteranceSamples();
    // Under ~0.6s there is nothing worth previewing yet (pre-roll
    // alone is 600ms of mostly room tone).
    if (samples.length < PCM_RATE * 0.9) return;
    partialInFlight.current = true;
    try {
      const bytes = pcm16Bytes(samples);
      const b64 = await blobToBase64(
        new Blob([bytes.buffer as ArrayBuffer]));
      if (!utteranceActive.current || utteranceId.current !== id) return;
      const r = await api.atlasTranscribe(
        b64, "audio/L16;rate=16000", "utterance.pcm",
        { partial: true, format: "pcm16" });
      if (!utteranceActive.current || utteranceId.current !== id) return;
      if (r.busy === true) return; // skipped tick: keep preview
      const text = transcriptOf(r);
      if (text) {
        // Semantic endpointing: VAD silence requirement adapts to
        // whether this partial looks finished or mid-thought.
        vad.current.setPartialTranscript(text, window.performance.now());
        setInterim(text);
        updateDebug({ interim: text });
      }
    } catch (e) {
      // Preview is best-effort; the final surfaces real errors. A
      // 501 (no local STT for partials) stops the ticking instead
      // of spamming — the final may still succeed via another lane.
      if (isUnavailable(e)) window.clearInterval(partialTimer.current);
    } finally {
      partialInFlight.current = false;
    }
  }, [updateDebug, utteranceSamples]);

  const beginUtterance = useCallback(() => {
    utteranceId.current += 1;
    const id = utteranceId.current;
    // Pre-roll first: the words that tripped the VAD are in here.
    utteranceChunks.current = [preRoll.current.snapshot()];
    utteranceActive.current = true;
    setInterim("");
    window.clearInterval(partialTimer.current);
    // 500ms partials: endpointing needs a fresh stability signal,
    // not a 900ms-old guess at whether Dominic finished.
    partialTimer.current = window.setInterval(
      () => void sendPartial(id), 500);
  }, [sendPartial]);

  const discardUtterance = useCallback(() => {
    utteranceId.current += 1;
    utteranceActive.current = false;
    utteranceChunks.current = [];
    window.clearInterval(partialTimer.current);
  }, []);

  const finishUtterance = useCallback(async () => {
    const samples = utteranceSamples();
    discardUtterance();
    if (samples.length < PCM_RATE * 0.25) {
      if (callRef.current) setPhase("listening");
      return;
    }
    let peak = 0;
    let sumSq = 0;
    for (let i = 0; i < samples.length; i++) {
      const v = Math.abs(samples[i]);
      if (v > peak) peak = v;
      sumSq += samples[i] * samples[i];
    }
    const rms = Math.sqrt(sumSq / samples.length);
    if (peak === 0) {
      /* Exact-zero PCM is a broken capture, not silence and not
         speech: do not waste an STT call or say "didn't catch".
         Surface the mic problem and recover the capture. */
      markCaptureSilent(true);
      setError(
        "The mic opened but isn't picking up sound, so Atlas can't " +
        "hear you. Reconnecting the mic — try again in a moment, " +
        "or type instead.");
      updateDebug({ lastEvent: "capture-silent" });
      if (callRef.current) setPhase("listening");
      void recoverRef.current();
      return;
    }
    if (rms < 0.0015 && peak < 0.01) {
      // Genuine near-silence: the only honest "didn't catch".
      deliver("");
      return;
    }
    const bytes = pcm16Bytes(samples);
    await transcribeBlob(
      new Blob([bytes.buffer as ArrayBuffer],
        { type: "audio/L16;rate=16000" }),
      "utterance.pcm", "pcm16", { heardSpeech: rms >= 0.004 });
  }, [deliver, discardUtterance, markCaptureSilent, transcribeBlob,
      updateDebug, utteranceSamples]);

  /* ---- browser dictation fallback ---- */
  const startDictation = useCallback((handsFree: boolean) => {
    if (document.hidden || pageAwayRef.current) return;
    void stopWakeForCall(); // one SR at a time: wake aborts + acks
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
        if (!busyRef.current && phaseRef.current !== "speaking" &&
            !document.hidden && !pageAwayRef.current)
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

  /* ---- hands-free VAD loop + continuous PCM capture ---- */
  const stopVadLoop = useCallback((keepRunningCtx = false) => {
    cancelAnimationFrame(levelRaf.current);
    pcmAvailable.current = false;
    preRoll.current.clear();
    analyserNode.current = null;
    if (captureNodes.current) {
      const { source, proc, sink } = captureNodes.current;
      captureNodes.current = null;
      try { source.disconnect(); } catch { /* noop */ }
      if (proc) {
        proc.onaudioprocess = null;
        try { proc.disconnect(); } catch { /* noop */ }
      }
      if (sink) { try { sink.disconnect(); } catch { /* noop */ } }
    }
    if (analyserCtx.current &&
        !(keepRunningCtx && analyserCtx.current.state === "running")) {
      void analyserCtx.current.close().catch(() => {});
      analyserCtx.current = null;
    }
    setLevel(0);
  }, []);

  const startVadLoop = useCallback(async (
    stream: MediaStream, prebuiltCtx?: AudioContext | null,
  ): Promise<boolean> => {
    stopVadLoop(true);
    vad.current.reset();
    try {
      const Ctx = window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
      if (!Ctx && !prebuiltCtx) return false;
      /* Prefer the context created synchronously in the Start tap:
         one created after getUserMedia/ack awaits is outside the
         user activation and iOS leaves it suspended/interrupted,
         reading flat silence under a live track. */
      const ctx = prebuiltCtx && prebuiltCtx.state !== "closed"
        ? prebuiltCtx
        : analyserCtx.current && analyserCtx.current.state === "running"
          ? analyserCtx.current
          : new Ctx!();
      analyserCtx.current = ctx;
      captureRate.current = ctx.sampleRate;
      /* Await the resume: a context created while wake SR still
         held the mic (or before the gesture settled) sits
         "suspended" and the analyser reads flat silence while
         the call claims to listen. Bounded — a hung resume is
         a failed capture, retried by the caller. */
      await Promise.race([
        ctx.resume().catch(() => {}),
        new Promise((r) => window.setTimeout(r, 900)),
      ]);
      if (ctx.state !== "running") return false;
      const source = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      analyserNode.current = analyser;
      source.connect(analyser);
      captureNodes.current = { source, proc: null, sink: null };
      // Continuous PCM into the pre-roll ring (and the live
      // utterance). ScriptProcessor is deprecated but is the one
      // capture path that works everywhere incl. iPad Safari
      // without a worklet module fetch; if it is missing/throws,
      // pcmAvailable stays false and utterances fall back to
      // MediaRecorder (no pre-roll/partials, still functional).
      try {
        if (typeof ctx.createScriptProcessor !== "function")
          throw new Error("no ScriptProcessor");
        const proc = ctx.createScriptProcessor(4096, 1, 1);
        const sink = ctx.createGain();
        sink.gain.value = 0;
        proc.onaudioprocess = (e) => {
          if (!callRef.current || mutedRef.current) return;
          const raw = e.inputBuffer.getChannelData(0);
          let peak = 0;
          for (let i = 0; i < raw.length; i++) {
            const v = Math.abs(raw[i]);
            if (v > peak) peak = v;
          }
          if (peak > 0) {
            captureZeroSince.current = 0;
            if (captureSilentRef.current) {
              markCaptureSilent(false);
              setError("");
            }
          } else if (!captureZeroSince.current) {
            captureZeroSince.current = Date.now();
          }
          const chunk = downsampleTo16k(raw, ctx.sampleRate);
          preRoll.current.push(chunk);
          if (utteranceActive.current)
            utteranceChunks.current.push(chunk);
        };
        source.connect(proc);
        proc.connect(sink);
        sink.connect(ctx.destination);
        captureNodes.current = { source, proc, sink };
        pcmAvailable.current = true;
      } catch {
        pcmAvailable.current = false;
      }
      const track = stream.getAudioTracks()[0];
      if (track) {
        track.onmute = () => { void recoverRef.current(); };
        track.onended = () => { void recoverRef.current(); };
      }
      ctx.onstatechange = () => {
        if (analyserCtx.current !== ctx || !callRef.current) return;
        if (ctx.state === "interrupted" || ctx.state === "suspended")
          void ctx.resume().catch(() => {}).then(() => {
            if (analyserCtx.current === ctx &&
                ctx.state !== "running" && callRef.current)
              void recoverRef.current();
          });
      };
      updateDebug();
      const data = new Uint8Array(analyser.fftSize);
      const tick = () => {
        if (!callRef.current) return;
        analyser.getByteTimeDomainData(data);
        const lvl = rmsLevel(data);
        rawLevelRef.current = lvl;
        setLevel(Math.min(1, lvl * 4));
        const atlas: VadAtlasState = mutedRef.current
          ? "muted"
          : phaseRef.current === "speaking"
            ? "speaking"
            : busyRef.current || phaseRef.current === "transcribing"
              ? "thinking"
              : "listening";
        atlasStateRef.current = atlas;
        // Hold-to-talk: capture/level/debug keep running (PTT uses
        // the same PCM utterance), VAD just does not auto-start.
        const event = modeRef.current === "handsfree"
          ? vad.current.feed(lvl, window.performance.now(), atlas)
          : null;
        if (event === "speech-start" || event === "barge-in") {
          if (event === "barge-in") {
            // Stop the voice, cancel the busy turn (caller), and
            // record the redirect — pre-roll already holds its
            // first words.
            window.clearTimeout(fillerTimer.current);
            stopSpeakingRef.current();
            onBargeInRef.current?.();
          }
          utteranceHasSpeech.current = true;
          setPhase("recording");
          startedAt.current = Date.now();
          if (pcmAvailable.current) beginUtterance();
          else if (!recorder.current) beginRecording(stream);
          updateDebug({ phase: "recording" });
        } else if (event === "speech-end") {
          setSeconds(0);
          updateDebug();
          if (utteranceActive.current) {
            utteranceHasSpeech.current = false;
            void finishUtterance();
          } else {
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
        } else if (Date.now() - lastDebugAt.current > 200) {
          updateDebug();
        }
        if (phaseRef.current === "recording")
          setSeconds(Math.floor((Date.now() - startedAt.current) / 1000));
        /* Zero-PCM watchdog: capture died under a live call
           (wake race, track disabled by another pane, iOS
           interruption). Recover instead of claiming to listen
           to digital silence forever. */
        if (!mutedRef.current && pcmAvailable.current &&
            captureZeroSince.current &&
            Date.now() - captureZeroSince.current > 2500 &&
            (phaseRef.current === "listening" ||
             phaseRef.current === "recording"))
          void recoverRef.current();
        levelRaf.current = requestAnimationFrame(tick);
      };
      levelRaf.current = requestAnimationFrame(tick);
      return true;
    } catch {
      return false; // caller retries with a fresh stream/context
    }
  }, [beginRecording, beginUtterance, finishRecording, finishUtterance,
      markCaptureSilent, stopVadLoop, transcribeBlob, updateDebug]);

  /* Is capture actually hearing? Track live+enabled+unmuted,
     context running, and the analyser not bit-flat (every byte
     exactly 128 = the silent-context signature; a real mic in a
     quiet room still dithers). ~0.8s of samples while the VAD
     loop already runs, so no speech is lost to the check. */
  const verifyCapture = useCallback(async (stream: MediaStream): Promise<boolean> => {
    if (mutedRef.current) return true; // user muted: silence is honest
    const track = stream.getAudioTracks()[0];
    if (!track || track.readyState !== "live" || !track.enabled || track.muted)
      return false;
    const analyser = analyserNode.current;
    if (!analyser || analyserCtx.current?.state !== "running") return false;
    const data = new Uint8Array(analyser.fftSize);
    for (let i = 0; i < 8; i++) {
      if (!callRef.current) return true; // ended mid-check
      analyser.getByteTimeDomainData(data);
      let dev = 0;
      for (let j = 0; j < data.length; j++)
        dev = Math.max(dev, Math.abs(data[j] - 128));
      if (dev > 0) return true;
      await new Promise((r) => window.setTimeout(r, 100));
    }
    return false;
  }, []);

  const canRecord = () =>
    typeof navigator.mediaDevices?.getUserMedia === "function" &&
    typeof MediaRecorder !== "undefined";

  const openMic = useCallback(async (
    forceNew = false,
  ): Promise<MediaStream | null> => {
    /* Wake SR must RELEASE the mic before getUserMedia, or Safari
       hands this call a silent capture. Await the abort ack
       (bounded); unlocks stay synchronous in the tap. */
    if (document.hidden || pageAwayRef.current) return null;
    unlockSpeech();
    unlockAudio();
    await stopWakeForCall();
    if (document.hidden || pageAwayRef.current) return null;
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
      const stream = await micStream(forceNew);
      stream.getAudioTracks().forEach((t) => { t.enabled = !mutedRef.current; });
      const settings = stream.getAudioTracks()[0]?.getSettings?.() || {};
      micRateRef.current = settings.sampleRate || 0;
      micSettingsRef.current =
        `ec=${settings.echoCancellation ?? "?"} ` +
        `ns=${settings.noiseSuppression ?? "?"} ` +
        `agc=${settings.autoGainControl ?? "?"} ` +
        `ch=${settings.channelCount ?? "?"}`;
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

  /* Recreate capture until it actually hears, with backoff that
     gives wake SR time to release the mic on iOS (the immediate
     single recreate raced that release and latched silent).
     Cooldown after exhausting attempts stops a recreate loop in
     a genuinely dead-mic state; the next PTT press retries. */
  const recoverCapture = useCallback(async (
    gestureCtx?: AudioContext | null,
  ): Promise<boolean> => {
    if (recovering.current || !callRef.current || mutedRef.current ||
        document.hidden || pageAwayRef.current)
      return false;
    window.clearTimeout(recoveryTimer.current);
    recoveryTimer.current = 0;
    recovering.current = true;
    setCaptureRecovering(true);
    try {
      discardUtterance();
      for (const wait of [0, 1200, 3000]) {
        if (!callRef.current || document.hidden || pageAwayRef.current)
          return false;
        if (wait) await new Promise((r) => window.setTimeout(r, wait));
        if (!callRef.current || document.hidden || pageAwayRef.current)
          return false;
        const fresh = await openMic(true);
        if (!fresh || !callRef.current) continue;
        captureZeroSince.current = 0;
        /* Gesture-born context first (PTT press / call tap), then
           the reused running context: a context created here,
           after awaits, is outside user activation and iOS keeps
           it suspended, so recovery could never succeed. */
        const hearing = await startVadLoop(fresh, gestureCtx) &&
          await verifyCapture(fresh);
        gestureCtx = null;
        if (hearing) {
          markCaptureSilent(false);
          setError("");
          lastRecoveryAt.current = 0;
          recoveryRound.current = 0;
          if (phaseRef.current === "recording")
            setPhase("listening");
          updateDebug({ lastEvent: "capture-recovered" });
          return true;
        }
      }
      lastRecoveryAt.current = Date.now();
      markCaptureSilent(true);
      recoveryRound.current += 1;
      if (recoveryRound.current < 3 && callRef.current) {
        /* Bounded retry: wake release / iOS interruption can take
           longer than one round. "Reconnecting" stays honest only
           because this timer is actually scheduled. */
        setError(
          "The mic opened but isn't picking up sound yet — " +
          "reconnecting it. If this stays, check nothing else is " +
          "using the mic, or type instead.");
        updateDebug({ lastEvent: "capture-silent-retry" });
        recoveryTimer.current = window.setTimeout(() => {
          recoveryTimer.current = 0;
          if (callRef.current && !mutedRef.current &&
              !document.hidden && !pageAwayRef.current)
            void recoverRef.current();
          else setCaptureRecovering(false);
        }, 8000);
      } else {
        setCaptureRecovering(false);
        setError(
          "The mic opened but isn't picking up sound, so Atlas can't " +
          "hear you. Check nothing else is using the mic, then hold " +
          "to talk to retry — or type instead.");
        updateDebug({ lastEvent: "capture-silent" });
      }
      return false;
    } finally {
      recovering.current = false;
      /* Stay "recovering" only while a retry timer is pending. */
      if (!recoveryTimer.current) setCaptureRecovering(false);
    }
  }, [discardUtterance, markCaptureSilent, openMic, startVadLoop,
      updateDebug, verifyCapture]);
  recoverRef.current = recoverCapture;

  const startCall = useCallback(async () => {
    if (document.hidden || pageAwayRef.current) return;
    // Synchronous in the tap handler: wake releases the mic and
    // TTS audio + synth unlock before any await, or iOS refuses
    // the first spoken reply / hands over silent capture.
    void stopWakeForCall();
    unlockSpeech();
    unlockAudio();
    /* Capture context created+resumed synchronously in the tap,
       before any await (wake ack, getUserMedia): iOS only runs
       contexts born inside user activation. */
    let tapCtx: AudioContext | null = null;
    try {
      const Ctx = window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
      if (Ctx) { tapCtx = new Ctx(); void tapCtx.resume().catch(() => {}); }
    } catch { tapCtx = null; }
    if (callRef.current) { void tapCtx?.close().catch(() => {}); return; }
    recoveryRound.current = 0;
    window.clearTimeout(recoveryTimer.current);
    recoveryTimer.current = 0;
    setNote("");
    setInterim("");
    // Clean slate each entry: no caption/transcript from before
    // this call (Conversation floors message captions the same way).
    finalTranscriptRef.current = "";
    updateDebug({ interim: "", finalTranscript: "" });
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
    let stream = await openMic();
    if (!stream) { if (!document.hidden) resumeWake(); return; }
    if (document.hidden || pageAwayRef.current) {
      stopSharedMic();
      return;
    }
    callRef.current = true;
    if (!countedCall.current) {
      countedCall.current = true;
      activeCalls += 1;
    }
    setCallActive(true);
    // Warm local STT + filler cache while Dominic starts talking.
    void api.atlasVoiceWarm().catch(() => {});
    setPhase("listening");
    // Capture loop runs in both modes: PTT utterances get the same
    // pre-roll + partial captions as hands-free ones.
    let hearing = await startVadLoop(stream, tapCtx) &&
      await verifyCapture(stream);
    if (document.hidden || pageAwayRef.current) {
      callRef.current = false;
      if (countedCall.current) {
        countedCall.current = false;
        activeCalls = Math.max(0, activeCalls - 1);
      }
      setCallActive(false);
      setPhase("idle");
      stopVadLoop();
      stopSharedMic();
      return;
    }
    if (!hearing && callRef.current) {
      /* Silent join (wake race / suspended context / dead track):
         one full recreate — fresh stream, fresh context — before
         telling the user anything is wrong. */
      const fresh = await openMic(true);
      if (fresh && callRef.current) {
        stream = fresh;
        hearing = await startVadLoop(stream, tapCtx) &&
          await verifyCapture(stream);
      }
    }
    if (!hearing && callRef.current) {
      /* Not a dead end and not "listening": flag silent, tell the
         truth, and keep recreating with backoff until the mic
         actually hears (wake release on iOS is asynchronous). */
      markCaptureSilent(true);
      setError(
        "The mic opened but isn't picking up sound yet — " +
        "reconnecting it. If this stays, check nothing else is " +
        "using the mic, or type instead.");
      updateDebug({ lastEvent: "capture-silent" });
      void recoverCapture(tapCtx);
    } else if (hearing) {
      markCaptureSilent(false);
    }
  }, [markCaptureSilent, openMic, recoverCapture, startDictation,
      startVadLoop, updateDebug, verifyCapture]);

  const endCall = useCallback(() => {
    dictationLoop.current = false;
    callRef.current = false;
    window.clearTimeout(recoveryTimer.current);
    recoveryTimer.current = 0;
    recoveryRound.current = 0;
    setCaptureRecovering(false);
    if (countedCall.current) {
      countedCall.current = false;
      activeCalls = Math.max(0, activeCalls - 1);
    }
    markCaptureSilent(false);
    captureZeroSince.current = 0;
    setCallActive(false);
    discardUtterance();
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
    finalTranscriptRef.current = "";
    setPhase("idle");
    // Keep the stream itself for the launch (iOS permission), but
    // silence the tracks so the OS mic indicator goes out — only
    // when no other pane's call is still using them.
    if (activeCalls === 0)
      sharedStream?.getAudioTracks().forEach((t) => {
        t.enabled = false;
      });
    /* Synchronous in the End tap: wake restarts inside the user
       activation instead of whenever the idle phase effect lands. */
    resumeWake(true);
  }, [discardUtterance, markCaptureSilent, stopLevelMeter,
      stopVadLoop]);

  const setMuted = useCallback((next: boolean) => {
    mutedRef.current = next;
    setMutedState(next);
    sharedStream?.getAudioTracks().forEach((t) => { t.enabled = !next; });
    if (next) {
      vad.current.reset();
      discardUtterance();
      setInterim("");
      const rec = recorder.current;
      recorder.current = null;
      if (rec && rec.state !== "inactive") {
        rec.onstop = null;
        try { rec.stop(); } catch { /* noop */ }
      }
      utteranceHasSpeech.current = false;
      if (phaseRef.current === "recording") setPhase("listening");
    } else if (callRef.current && captureSilentRef.current) {
      recoveryRound.current = 0;
      void recoverRef.current();
    }
  }, [discardUtterance]);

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
    /* Synchronous in the hold-to-talk press: a capture context
       born inside user activation. Recovery after awaits cannot
       create a running context on iOS, which is why reconnecting
       never reconnected. */
    let pressCtx: AudioContext | null = null;
    try {
      const Ctx = window.AudioContext ||
        (window as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
      if (Ctx) { pressCtx = new Ctx(); void pressCtx.resume().catch(() => {}); }
    } catch { pressCtx = null; }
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
    if (!stream) {
      if (!callRef.current && !document.hidden) resumeWake();
      return;
    }
    if (document.hidden || pageAwayRef.current) {
      stopSharedMic();
      return;
    }
    if (callRef.current &&
        (captureSilentRef.current ||
         (captureZeroSince.current &&
          Date.now() - captureZeroSince.current > 1200))) {
      /* PTT press is the retry gesture: reconnect capture first,
         never record/send digital silence as an utterance. */
      lastRecoveryAt.current = 0;
      recoveryRound.current = 0;
      const hearing = await recoverCapture(pressCtx);
      if (!hearing) {
        setPhase("listening");
        return;
      }
    }
    if (pressCtx && analyserCtx.current !== pressCtx)
      void pressCtx.close().catch(() => {});
    if (callRef.current && pcmAvailable.current) {
      beginUtterance();
      setPhase("recording");
      startedAt.current = Date.now();
      setSeconds(0);
      window.clearInterval(timer.current);
      timer.current = window.setInterval(
        () => setSeconds(Math.floor((Date.now() - startedAt.current) / 1000)),
        250,
      );
    } else if (beginRecording(stream)) {
      setPhase("recording");
      startLevelMeter(stream);
    } else {
      startDictation(false);
    }
  }, [beginRecording, beginUtterance, openMic, recoverCapture,
      startDictation, startLevelMeter]);

  const stopAndSend = useCallback(async () => {
    if (phaseRef.current === "dictating") {
      const rec = recog.current;
      recog.current = null;
      stopLevelMeter();
      try { rec?.stop(); } catch { /* already stopped */ }
      if (!callRef.current) resumeWake();
      deliver(dictationFinal.current || interim);
      return;
    }
    if (utteranceActive.current && phaseRef.current === "recording") {
      window.clearInterval(timer.current);
      setSeconds(0);
      await finishUtterance();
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
  }, [deliver, finishRecording, finishUtterance, interim, stopLevelMeter, transcribeBlob]);

  const cancelCapture = useCallback(() => {
    discardUtterance();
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
    if (!callRef.current) resumeWake();
    if (phaseRef.current !== "speaking")
      setPhase(callRef.current ? "listening" : "idle");
  }, [discardUtterance, stopLevelMeter]);

  /* ---- spoken replies: wrappers over the one shared queue ---- */
  const stopSpeaking = useCallback(() => {
    window.clearTimeout(fillerTimer.current);
    stopAllSpeech();
    if (phaseRef.current === "speaking")
      setPhase(callRef.current ? "listening" : "idle");
  }, []);
  const stopSpeakingRef = useRef(stopSpeaking);
  stopSpeakingRef.current = stopSpeaking;

  const enqueueSpeech = useCallback((
    text: string, opts: EnqueueSpeechOpts = {},
  ) => {
    if (document.hidden) return;
    if (text.trim() !== "One moment.")
      window.clearTimeout(fillerTimer.current);
    enqueueSpeechItems(text, opts);
  }, []);

  enqueueRef.current = enqueueSpeech;

  /* Announcements (watcher outcomes) join the same queue next in
   * line — they no longer clear/interrupt the reply, whose tail
   * then got re-spoken by the streaming flush. */
  const speak = useCallback(async (
    text: string, opts: EnqueueSpeechOpts = {},
  ) => {
    if (!text.trim() || document.hidden) return;
    window.clearTimeout(fillerTimer.current);
    enqueueSpeechItems(text, { kind: "announce", ...opts });
  }, []);

  // Reflect the shared queue in this pane: whichever pane enqueued,
  // Atlas speaking is Atlas speaking.
  useEffect(() => {
    const onSpeech = (e: SpeechEvent) => {
      if (e.type === "speaking") {
        if (phaseRef.current !== "recording" &&
            phaseRef.current !== "dictating" &&
            phaseRef.current !== "transcribing")
          setPhase("speaking");
      } else if (e.type === "idle") {
        if (phaseRef.current === "speaking")
          setPhase(callRef.current ? "listening" : "idle");
      } else if (e.type === "error") {
        setError(e.message);
      } else {
        setNote(e.message);
      }
    };
    speechListeners.add(onSpeech);
    return () => { speechListeners.delete(onSpeech); };
  }, []);

  // Dictation-fallback call: resume listening only once Atlas has
  // finished thinking and speaking (echo guard, see armSilence).
  useEffect(() => {
    if (!callActive || !dictationLoop.current || busy || muted ||
        document.hidden || pageAwayRef.current) return;
    if (phase === "speaking" || phase === "dictating" ||
        phase === "transcribing" || recog.current) return;
    startDictation(true);
  }, [busy, callActive, muted, phase, startDictation]);

  // Mode switch mid-call: the capture loop keeps running either
  // way (tick() gates VAD events on hands-free); only ensure it is
  // up when switching back to hands-free.
  useEffect(() => {
    if (!callRef.current) return;
    if (mode === "handsfree" && sharedStream && !analyserCtx.current &&
        !document.hidden && !pageAwayRef.current) {
      setPhase((p) => (p === "idle" ? "listening" : p));
      void startVadLoop(sharedStream);
    }
    if (mode === "ptt") vad.current.reset();
  }, [mode, startVadLoop]);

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

  /* App-exit privacy: hidden/pagehide/freeze ends capture in
     every pane, stops shared tracks (not just disables them),
     aborts dictation, closes capture context and suspends output.
     Return deliberately does not reopen the mic: wake re-arms for
     a tap and a call/PTT tap reacquires capture, which is also
     what iOS user-activation rules require. */
  useEffect(() => {
    const suspendForPageExit = () => {
      const wasActive = callRef.current || recorder.current ||
        recog.current || phaseRef.current === "recording" ||
        phaseRef.current === "dictating" ||
        phaseRef.current === "listening";
      pageAwayRef.current = true;
      dictationLoop.current = false;
      callRef.current = false;
      window.clearTimeout(recoveryTimer.current);
      recoveryTimer.current = 0;
      window.clearTimeout(fillerTimer.current);
      recoveryRound.current = 0;
      setCaptureRecovering(false);
      markCaptureSilent(false);
      captureZeroSince.current = 0;
      if (countedCall.current) {
        countedCall.current = false;
        activeCalls = Math.max(0, activeCalls - 1);
      }
      discardUtterance();
      stopVadLoop();
      const rec = recorder.current;
      recorder.current = null;
      if (rec && rec.state !== "inactive") {
        rec.onstop = null;
        rec.ondataavailable = null;
        try { rec.stop(); } catch { /* noop */ }
      }
      const sr = recog.current;
      recog.current = null;
      try { (sr?.abort ?? sr?.stop)?.call(sr); } catch { /* noop */ }
      stopSpeakingRef.current();
      suspendOutputAudio();
      stopLevelMeter();
      setInterim("");
      setCallActive(false);
      setPhase("idle");
      stopSharedMic();
      if (wasActive)
        setNote(
          "Microphone stopped because Atlas left the screen. " +
          "Tap Start call when you are back to reconnect it.");
    };
    const onVisibility = () => {
      if (document.hidden) suspendForPageExit();
      else pageAwayRef.current = false;
    };
    const onReturn = () => {
      if (!document.hidden) pageAwayRef.current = false;
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pagehide", suspendForPageExit);
    document.addEventListener("freeze", suspendForPageExit);
    window.addEventListener("pageshow", onReturn);
    document.addEventListener("resume", onReturn);
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pagehide", suspendForPageExit);
      document.removeEventListener("freeze", suspendForPageExit);
      window.removeEventListener("pageshow", onReturn);
      document.removeEventListener("resume", onReturn);
    };
  }, [discardUtterance, markCaptureSilent, stopLevelMeter, stopVadLoop]);

  // Never leave capture/speech running past unmount.
  useEffect(() => () => {
    callRef.current = false;
    window.clearTimeout(recoveryTimer.current);
    if (countedCall.current) {
      countedCall.current = false;
      activeCalls = Math.max(0, activeCalls - 1);
    }
    cancelCapture();
    stopSpeaking();
    stopVadLoop();
    if (activeCalls === 0) stopSharedMic();
    if (!document.hidden) resumeWake();
  }, [cancelCapture, stopSpeaking, stopVadLoop]);

  return {
    debug,
    phase,
    interim,
    error,
    note,
    level,
    seconds,
    mode,
    setMode,
    callActive,
    captureSilent,
    captureRecovering,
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
    outputLevel,
    stopSpeaking,
    clearError: () => { setError(""); setNote(""); },
  };
}
