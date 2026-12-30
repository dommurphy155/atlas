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

/* Push-to-talk + spoken replies for Atlas Operator.
 *
 * Capture: getUserMedia + MediaRecorder (mime feature-detected:
 * Chrome audio/webm;opus, Safari audio/mp4), utterance POSTed to
 * /api/chat/atlas/voice/transcribe. A 501/404 there means the server
 * STT lane is not landed/configured: fall back to browser
 * webkitSpeechRecognition (remembered, so the next hold goes straight
 * to dictation instead of recording into the void).
 *
 * Reply: POST /api/chat/atlas/voice/tts; 501/404 falls back to
 * speechSynthesis sentence chunks. Tap stop cancels either path.
 *
 * iOS: mic permission lasts one PWA launch (WebKit 327237), so the
 * stream is kept open for the whole launch once granted, and
 * speechSynthesis is unlocked synchronously inside the tap handler.
 */

export type VoicePhase =
  | "idle"
  | "recording"
  | "dictating"
  | "transcribing"
  | "speaking";

const STT_UNAVAILABLE_KEY = "atlas.operator.serverSttUnavailable.v1";
const MIC_NOTE_SEEN_KEY = "atlas.operator.micNoteSeen.v1";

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

export type OperatorVoice = {
  phase: VoicePhase;
  interim: string;
  error: string;
  note: string;
  level: number; // 0..1 mic level while recording
  seconds: number;
  start: () => Promise<void>;
  stopAndSend: () => Promise<void>;
  cancelCapture: () => void;
  speak: (text: string) => Promise<void>;
  stopSpeaking: () => void;
  clearError: () => void;
};

export function useOperatorVoice({
  onTranscript,
}: {
  onTranscript: (text: string) => void;
}): OperatorVoice {
  const [phase, setPhase] = useState<VoicePhase>("idle");
  const [interim, setInterim] = useState("");
  const [error, setError] = useState("");
  const [note, setNote] = useState("");
  const [level, setLevel] = useState(0);
  const [seconds, setSeconds] = useState(0);

  const recorder = useRef<MediaRecorder | null>(null);
  const chunks = useRef<Blob[]>([]);
  const recog = useRef<SpeechRecognitionLike | null>(null);
  const dictationFinal = useRef("");
  const audioEl = useRef<HTMLAudioElement | null>(null);
  const speakToken = useRef(0);
  const levelRaf = useRef(0);
  const timer = useRef(0);
  const startedAt = useRef(0);
  const phaseRef = useRef<VoicePhase>("idle");
  phaseRef.current = phase;
  const onTranscriptRef = useRef(onTranscript);
  onTranscriptRef.current = onTranscript;

  const stopLevelMeter = useCallback(() => {
    cancelAnimationFrame(levelRaf.current);
    window.clearInterval(timer.current);
    setLevel(0);
    setSeconds(0);
  }, []);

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
        let peak = 0;
        for (const v of data) peak = Math.max(peak, Math.abs(v - 128) / 128);
        setLevel(Math.min(1, peak * 1.6));
        if (phaseRef.current === "recording")
          levelRaf.current = requestAnimationFrame(tick);
        else void ctx.close().catch(() => {});
      };
      levelRaf.current = requestAnimationFrame(tick);
    } catch { /* meter is decoration; recording continues without it */ }
  }, []);

  const deliver = useCallback((text: string) => {
    const clean = text.trim();
    setInterim("");
    if (!clean) {
      setError("I didn't catch that — hold the mic and try again, or type it.");
      setPhase("idle");
      return;
    }
    setPhase("idle");
    onTranscriptRef.current(clean);
  }, []);

  /* Browser dictation fallback (501 from server STT, or no recorder). */
  const startDictation = useCallback((why: string) => {
    const Ctor = speechCtor();
    if (!Ctor) {
      setError(
        "Voice input is unavailable here: no server transcription and this browser has no speech recognition. Text still works.",
      );
      setPhase("idle");
      return;
    }
    setNote(why);
    setError("");
    dictationFinal.current = "";
    const rec = new Ctor();
    rec.lang = navigator.language || "en-GB";
    rec.interimResults = true;
    rec.continuous = true;
    rec.onresult = (e) => {
      let interimText = "";
      for (let i = e.resultIndex; i < e.results.length; i++) {
        const r = e.results[i];
        if (r.isFinal) dictationFinal.current += `${r[0].transcript.trim()} `;
        else interimText += r[0].transcript;
      }
      setInterim((dictationFinal.current + interimText).trim());
    };
    rec.onerror = (e) => {
      recog.current = null;
      stopLevelMeter();
      if (dictationFinal.current.trim()) {
        deliver(dictationFinal.current);
        return;
      }
      setError(
        e.error === "not-allowed"
          ? "Microphone permission was denied. Allow it in browser settings, or type instead."
          : `Dictation stopped (${e.error}). Type instead, or hold the mic to retry.`,
      );
      setPhase("idle");
    };
    rec.onend = () => {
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

  const start = useCallback(async () => {
    if (phaseRef.current === "recording" || phaseRef.current === "dictating" ||
        phaseRef.current === "transcribing")
      return;
    unlockSpeech();
    setError("");
    setNote("");
    setInterim("");
    if (!window.isSecureContext) {
      setError("Voice needs a secure context (https, Tailscale or localhost). Text still works.");
      return;
    }
    const canRecord =
      typeof navigator.mediaDevices?.getUserMedia === "function" &&
      typeof MediaRecorder !== "undefined";
    if (!canRecord || serverSttKnownUnavailable()) {
      startDictation(
        serverSttKnownUnavailable()
          ? "Server transcription isn't available, so this is browser dictation — your words go to the browser vendor to transcribe."
          : "This browser can't record audio here, so this is browser dictation.",
      );
      return;
    }
    try {
      const stream = await micStream();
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
      setPhase("recording");
      startLevelMeter(stream);
    } catch (e) {
      const name = e instanceof DOMException ? e.name : "";
      if (name === "NotAllowedError" || name === "SecurityError") {
        setError(
          isIOS()
            ? "Microphone permission was denied. On iPad/iPhone Atlas must ask again each launch — allow it next hold, or type instead."
            : "Microphone permission was denied. Allow it in browser settings, or type instead.",
        );
        return;
      }
      // No usable mic/recorder: dictation may still work.
      startDictation("Recording isn't available here, so this is browser dictation.");
    }
  }, [startDictation, startLevelMeter]);

  const stopAndSend = useCallback(async () => {
    if (phaseRef.current === "dictating") {
      const rec = recog.current;
      recog.current = null;
      stopLevelMeter();
      try { rec?.stop(); } catch { /* already stopped */ }
      deliver(dictationFinal.current || interim);
      return;
    }
    const rec = recorder.current;
    if (!rec || phaseRef.current !== "recording") return;
    recorder.current = null;
    stopLevelMeter();
    setPhase("transcribing");
    const mime = rec.mimeType || "audio/webm";
    const blob = await new Promise<Blob>((resolve) => {
      rec.onstop = () =>
        resolve(new Blob(chunks.current, { type: mime }));
      try {
        rec.stop();
      } catch {
        resolve(new Blob(chunks.current, { type: mime }));
      }
    });
    if (!blob.size) {
      setError("That recording was empty — hold the mic a moment longer.");
      setPhase("idle");
      return;
    }
    try {
      const b64 = await blobToBase64(blob);
      const r = await api.atlasTranscribe(
        b64, mime, `utterance.${extensionForMime(mime)}`);
      deliver(transcriptOf(r));
    } catch (e) {
      if (isUnavailable(e)) {
        rememberSttUnavailable();
        // Honest fallback: browser dictation needs the words again.
        startDictation(
          "Server transcription isn't set up yet — listening with browser dictation instead. Say it once more.",
        );
        return;
      }
      setError(`Transcription failed: ${errorMessage(e)} Type it instead, or hold to retry.`);
      setPhase("idle");
    }
  }, [deliver, interim, startDictation, stopLevelMeter]);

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
    if (phaseRef.current !== "speaking") setPhase("idle");
  }, [stopLevelMeter]);

  const stopSpeaking = useCallback(() => {
    speakToken.current += 1;
    try { window.speechSynthesis?.cancel(); } catch { /* noop */ }
    const el = audioEl.current;
    if (el) {
      el.pause();
      el.removeAttribute("src");
      audioEl.current = null;
    }
    if (phaseRef.current === "speaking") setPhase("idle");
  }, []);

  const speakWithSynth = useCallback(async (text: string, token: number) => {
    const synth = window.speechSynthesis;
    if (!synth) throw new Error("speechSynthesis unavailable");
    const chunksToSpeak = sentenceChunks(text);
    if (!chunksToSpeak.length) return;
    setPhase("speaking");
    for (const chunk of chunksToSpeak) {
      if (speakToken.current !== token) return;
      await new Promise<void>((resolve) => {
        const u = new SpeechSynthesisUtterance(chunk);
        u.lang = navigator.language || "en-GB";
        u.rate = 1.02;
        u.onend = () => resolve();
        u.onerror = () => resolve();
        synth.speak(u);
      });
    }
    if (speakToken.current === token) setPhase("idle");
  }, []);

  const speak = useCallback(async (text: string) => {
    const clean = text.trim();
    if (!clean) return;
    stopSpeaking();
    const token = speakToken.current;
    // Server TTS first (better voice when configured); any
    // unavailable/failure path lands on speechSynthesis — voice
    // degrades, never disappears.
    try {
      const { blob, contentType } = await api.atlasTts(clean.slice(0, 4000));
      if (speakToken.current !== token) return;
      let audioBlob: Blob | null = null;
      if (contentType.includes("audio/") && blob.size) {
        audioBlob = blob;
      } else if (contentType.includes("json") && blob.size) {
        const j = JSON.parse(await blob.text()) as Record<string, unknown>;
        const b64 = typeof j.audio_base64 === "string" ? j.audio_base64 : "";
        const url = typeof j.url === "string" ? j.url : "";
        if (b64) {
          const bin = atob(b64);
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          audioBlob = new Blob([bytes], {
            type: typeof j.mime_type === "string" ? j.mime_type : "audio/mpeg",
          });
        } else if (url) {
          audioBlob = null;
          const el = new Audio(url);
          audioEl.current = el;
          setPhase("speaking");
          await el.play();
          await new Promise<void>((resolve) => {
            el.onended = () => resolve();
            el.onerror = () => resolve();
          });
          if (speakToken.current === token) setPhase("idle");
          return;
        }
      }
      if (audioBlob) {
        const url = URL.createObjectURL(audioBlob);
        const el = new Audio(url);
        audioEl.current = el;
        setPhase("speaking");
        try {
          await el.play();
          await new Promise<void>((resolve) => {
            el.onended = () => resolve();
            el.onerror = () => resolve();
          });
        } finally {
          URL.revokeObjectURL(url);
        }
        if (speakToken.current === token) setPhase("idle");
        return;
      }
      throw new Error("empty TTS response");
    } catch {
      if (speakToken.current !== token) return;
      try {
        await speakWithSynth(clean, token);
      } catch {
        setNote("Spoken reply unavailable in this browser — the text reply is above.");
        setPhase("idle");
      }
    }
  }, [speakWithSynth, stopSpeaking]);

  // Never leave capture/speech running past unmount.
  useEffect(() => () => {
    cancelCapture();
    stopSpeaking();
  }, [cancelCapture, stopSpeaking]);

  return {
    phase,
    interim,
    error,
    note,
    level,
    seconds,
    start,
    stopAndSend,
    cancelCapture,
    speak,
    stopSpeaking,
    clearError: () => { setError(""); setNote(""); },
  };
}
