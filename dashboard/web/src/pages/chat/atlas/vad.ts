// Hands-free call voice-activity detection — pure state machine, no
// DOM, so it unit-tests in node (tests/atlas-operator.test.mjs).
//
// The hook feeds it one RMS level (0..1) per animation frame plus a
// timestamp and what Atlas is doing; it answers with events:
//   speech-start  user started talking (begin/keep utterance)
//   speech-end    user stopped (silence held long enough — send it)
//   barge-in      user talked over Atlas (stop TTS, start listening)
//
// Design choices for a phone-call feel on real devices:
// * Adaptive noise floor: threshold tracks the room, so a quiet
//   room is sensitive and a noisy one does not false-trigger.
// * Onset needs ~120ms above threshold (a cough/click is not a turn).
// * End needs 450ms of silence (550ms after long utterances) after at least 350ms of speech —
//   natural pauses mid-sentence do not chop the turn, short
//   commands ("stop", "yes") still count.
// * While Atlas speaks, the bar is higher and sustained (~300ms):
//   echoCancellation should remove Atlas's own voice, but speaker
//   bleed on cheap hardware must not interrupt every reply. The
//   first 350ms of TTS is ignored entirely (echo tail / onset pop).
// * A 30s utterance cap force-ends the turn so a stuck-open mic in
//   a noisy room cannot record forever.

export type VadMode = "handsfree" | "ptt";
export type VadAtlasState = "listening" | "thinking" | "speaking" | "muted";
export type VadEvent = "speech-start" | "speech-end" | "barge-in" | null;

export type VadConfig = {
  onsetMs: number;
  silenceMs: number;
  minSpeechMs: number;
  maxUtteranceMs: number;
  bargeInMs: number;
  ttsGuardMs: number;
  /** Level must exceed noiseFloor * ratio + floorPad to count. */
  ratio: number;
  floorPad: number;
  bargeRatio: number;
  bargePad: number;
};

export const DEFAULT_VAD: VadConfig = {
  onsetMs: 120,
  silenceMs: 450,
  minSpeechMs: 350,
  maxUtteranceMs: 30_000,
  bargeInMs: 300,
  ttsGuardMs: 350,
  ratio: 3.2,
  floorPad: 0.012,
  bargeRatio: 5.5,
  bargePad: 0.05,
};

export class Vad {
  private cfg: VadConfig;
  private floor = 0.004;
  private speaking = false; // user speech in progress
  private aboveSince = 0;
  private belowSince = 0;
  private speechStartedAt = 0;
  private atlasSpeakingSince = 0;
  private wasSpeaking = false;

  constructor(cfg: Partial<VadConfig> = {}) {
    this.cfg = { ...DEFAULT_VAD, ...cfg };
  }

  reset(): void {
    this.speaking = false;
    this.aboveSince = 0;
    this.belowSince = 0;
    this.speechStartedAt = 0;
    this.atlasSpeakingSince = 0;
    this.wasSpeaking = false;
  }

  get userSpeaking(): boolean {
    return this.speaking;
  }

  get noiseFloor(): number {
    return this.floor;
  }

  /** Feed one frame. ``level`` is RMS 0..1, ``now`` is ms. */
  feed(level: number, now: number, atlas: VadAtlasState): VadEvent {
    const lvl = Math.max(0, Math.min(1, level || 0));
    if (atlas === "muted") {
      this.reset();
      return null;
    }
    if (atlas === "speaking" && !this.wasSpeaking)
      this.atlasSpeakingSince = now;
    this.wasSpeaking = atlas === "speaking";

    // Adapt the noise floor only from frames that are not user
    // speech, slowly upward and faster downward.
    if (!this.speaking) {
      const rate = lvl > this.floor ? 0.004 : 0.05;
      this.floor += (lvl - this.floor) * rate;
      this.floor = Math.max(0.0015, Math.min(0.08, this.floor));
    }

    if (atlas === "speaking") {
      // Barge-in: louder + sustained, never in the TTS guard window,
      // and Atlas's own echo must not count as the user.
      if (now - this.atlasSpeakingSince < this.cfg.ttsGuardMs) {
        this.aboveSince = 0;
        return null;
      }
      const threshold = this.floor * this.cfg.bargeRatio + this.cfg.bargePad;
      if (lvl > threshold) {
        if (!this.aboveSince) this.aboveSince = now;
        if (now - this.aboveSince >= this.cfg.bargeInMs) {
          this.aboveSince = 0;
          this.speaking = true;
          this.speechStartedAt = now;
          this.belowSince = 0;
          return "barge-in";
        }
      } else {
        this.aboveSince = 0;
      }
      return null;
    }

    if (atlas === "thinking") {
      // Atlas is working on the last turn; do not start a new
      // utterance over it (the hook offers tap-to-interrupt).
      this.aboveSince = 0;
      return null;
    }

    // Listening.
    const threshold = this.floor * this.cfg.ratio + this.cfg.floorPad;
    if (!this.speaking) {
      if (lvl > threshold) {
        if (!this.aboveSince) this.aboveSince = now;
        if (now - this.aboveSince >= this.cfg.onsetMs) {
          this.speaking = true;
          this.speechStartedAt = this.aboveSince;
          this.aboveSince = 0;
          this.belowSince = 0;
          return "speech-start";
        }
      } else {
        this.aboveSince = 0;
      }
      return null;
    }

    // User speech in progress: end on held silence or the cap.
    if (now - this.speechStartedAt >= this.cfg.maxUtteranceMs) {
      this.speaking = false;
      this.belowSince = 0;
      return "speech-end";
    }
    if (lvl > threshold * 0.7) {
      this.belowSince = 0;
      return null;
    }
    if (!this.belowSince) this.belowSince = now;
    const speechMs = this.belowSince - this.speechStartedAt;
    if (
      now - this.belowSince >= this.cfg.silenceMs + (speechMs > 4000 ? 150 : 0) &&
      speechMs >= this.cfg.minSpeechMs
    ) {
      this.speaking = false;
      this.belowSince = 0;
      return "speech-end";
    }
    return null;
  }
}

/** RMS of a time-domain byte frame (AnalyserNode getByteTimeDomainData). */
export function rmsLevel(data: Uint8Array): number {
  if (!data.length) return 0;
  let sum = 0;
  for (const v of data) {
    const x = (v - 128) / 128;
    sum += x * x;
  }
  return Math.sqrt(sum / data.length);
}

/**
 * Complete sentences in a streaming reply that have not been spoken
 * yet. Returns the sentences and the new spoken-up-to offset. The
 * trailing partial sentence stays unspoken until it completes (or
 * the turn ends and the caller flushes the remainder).
 */
export function unspokenSentences(
  text: string,
  spokenUpTo: number,
): { sentences: string[]; spokenUpTo: number } {
  const rest = text.slice(Math.max(0, spokenUpTo));
  const sentences: string[] = [];
  let consumed = 0;
  const re = /[^.!?]+[.!?]+["')\]]*(?:\s+|$)/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(rest)) !== null) {
    // A match that runs to the very end with no trailing space may
    // still grow ("...done." -> "...done. Next") — it is complete
    // as a sentence either way, so speak it.
    sentences.push(m[0].trim());
    consumed = m.index + m[0].length;
    if (m.index + m[0].length >= rest.length) break;
  }
  return {
    sentences: sentences.filter(Boolean),
    spokenUpTo: Math.max(0, spokenUpTo) + consumed,
  };
}
