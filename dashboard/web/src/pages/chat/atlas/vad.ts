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
// * End needs 400ms of silence (500ms after long utterances) after at least 350ms of speech —
//   natural pauses mid-sentence do not chop the turn, short
//   commands ("stop", "yes") still count.
// * While Atlas speaks OR thinks, sustained speech barges in: the
//   bar is a bit higher than plain listening while speaking
//   (echoCancellation should remove Atlas's own voice, but speaker
//   bleed must not interrupt every reply) and the first 250ms of
//   TTS is ignored entirely (echo tail / onset pop). Thinking has
//   no echo, so it uses the plain listening bar — talking while
//   Atlas works redirects the turn instead of being ignored.
// * The noise floor only adapts while listening. Adapting during
//   TTS let Atlas's own echo raise the floor (and with it the
//   barge threshold) until real speech could no longer clear it.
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
  silenceMs: 400,
  minSpeechMs: 350,
  maxUtteranceMs: 30_000,
  bargeInMs: 180,
  ttsGuardMs: 250,
  ratio: 3.2,
  floorPad: 0.012,
  // Echo bleed after AEC sits ~0.02-0.03 RMS on the iPad; normal
  // speech at arm's length is ~0.06+. floor*2.8+0.025 keeps echo
  // under the bar in a quiet room (~0.031) while speech clears it
  // easily — the old floor*5.5+0.05 (0.06+ even before the floor
  // adapted up on echo) needed shouting.
  bargeRatio: 2.8,
  bargePad: 0.025,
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
  private threshold = 0;
  private event: VadEvent = null;
  private eventAt = 0;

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

  /** Threshold the most recent frame was judged against (debug). */
  get lastThreshold(): number {
    return this.threshold;
  }

  get lastEvent(): VadEvent {
    return this.event;
  }

  get lastEventAt(): number {
    return this.eventAt;
  }

  /** Level a frame must clear in the given Atlas state. Capped so a
   *  noisy room cannot push the bar past normal speech. */
  thresholdFor(atlas: VadAtlasState): number {
    if (atlas === "speaking")
      return Math.min(0.1, this.floor * this.cfg.bargeRatio + this.cfg.bargePad);
    return Math.min(0.08, this.floor * this.cfg.ratio + this.cfg.floorPad);
  }

  private emit(event: VadEvent, now: number): VadEvent {
    if (event) {
      this.event = event;
      this.eventAt = now;
    }
    return event;
  }

  /** Feed one frame. ``level`` is RMS 0..1, ``now`` is ms. */
  feed(level: number, now: number, atlas: VadAtlasState): VadEvent {
    const lvl = Math.max(0, Math.min(1, level || 0));
    if (atlas === "muted") {
      this.reset();
      this.threshold = 0;
      return null;
    }
    if (atlas === "speaking" && !this.wasSpeaking)
      this.atlasSpeakingSince = now;
    this.wasSpeaking = atlas === "speaking";
    this.threshold = this.thresholdFor(atlas);

    // Adapt the noise floor only while plain listening and not in
    // user speech, slowly upward and faster downward. Never while
    // Atlas speaks/thinks: TTS echo (or the user's own barge-in
    // onset) would raise the floor and the bar with it.
    if (atlas === "listening" && !this.speaking) {
      const rate = lvl > this.floor ? 0.004 : 0.05;
      this.floor += (lvl - this.floor) * rate;
      this.floor = Math.max(0.0015, Math.min(0.08, this.floor));
      this.threshold = this.thresholdFor(atlas);
    }

    // User speech already in progress (incl. a barge-in utterance
    // while Atlas is still winding down): end on held silence or
    // the cap, whatever Atlas is doing now.
    if (this.speaking) {
      const endThreshold = this.thresholdFor("listening") * 0.7;
      if (now - this.speechStartedAt >= this.cfg.maxUtteranceMs) {
        this.speaking = false;
        this.belowSince = 0;
        return this.emit("speech-end", now);
      }
      if (lvl > endThreshold) {
        this.belowSince = 0;
        return null;
      }
      if (!this.belowSince) this.belowSince = now;
      const speechMs = this.belowSince - this.speechStartedAt;
      if (
        now - this.belowSince >= this.cfg.silenceMs + (speechMs > 4000 ? 100 : 0) &&
        speechMs >= this.cfg.minSpeechMs
      ) {
        this.speaking = false;
        this.belowSince = 0;
        return this.emit("speech-end", now);
      }
      return null;
    }

    if (atlas === "speaking" || atlas === "thinking") {
      // Barge-in. Speaking: higher bar + TTS guard window so echo
      // cannot interrupt. Thinking: no echo, plain bar, short
      // sustain — talking redirects the running turn.
      if (atlas === "speaking" &&
          now - this.atlasSpeakingSince < this.cfg.ttsGuardMs) {
        this.aboveSince = 0;
        return null;
      }
      const sustain = atlas === "speaking"
        ? this.cfg.bargeInMs : this.cfg.onsetMs;
      if (lvl > this.threshold) {
        if (!this.aboveSince) this.aboveSince = now;
        if (now - this.aboveSince >= sustain) {
          this.speechStartedAt = this.aboveSince;
          this.aboveSince = 0;
          this.speaking = true;
          this.belowSince = 0;
          return this.emit("barge-in", now);
        }
      } else {
        this.aboveSince = 0;
      }
      return null;
    }

    // Listening: speech onset.
    if (lvl > this.threshold) {
      if (!this.aboveSince) this.aboveSince = now;
      if (now - this.aboveSince >= this.cfg.onsetMs) {
        this.speaking = true;
        this.speechStartedAt = this.aboveSince;
        this.aboveSince = 0;
        this.belowSince = 0;
        return this.emit("speech-start", now);
      }
    } else {
      this.aboveSince = 0;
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

/* ---- PCM capture helpers (pure, unit-tested) ----
 * The call captures raw PCM continuously into a pre-roll ring so an
 * utterance includes the ~600ms before VAD onset fired — with
 * MediaRecorder started on onset, the first word was clipped.
 * Audio is downsampled to 16kHz mono and sent as raw PCM16LE
 * (format:"pcm16"), which the server's local STT consumes directly
 * for both partial previews and the final. */

export const PCM_RATE = 16000;
export const PREROLL_MS = 600;

/** Box-average downsample mono float PCM to 16kHz. */
export function downsampleTo16k(
  input: Float32Array, inputRate: number,
): Float32Array {
  if (!input.length || !inputRate || inputRate <= PCM_RATE)
    return Float32Array.from(input);
  const ratio = inputRate / PCM_RATE;
  const outLen = Math.floor(input.length / ratio);
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = start; j < end; j++) sum += input[j];
    out[i] = sum / Math.max(1, end - start);
  }
  return out;
}

/** Float samples (-1..1) -> PCM16LE bytes, clamped. */
export function pcm16Bytes(samples: Float32Array): Uint8Array {
  const out = new Uint8Array(samples.length * 2);
  const view = new DataView(out.buffer);
  for (let i = 0; i < samples.length; i++) {
    const x = Math.max(-1, Math.min(1, samples[i] || 0));
    view.setInt16(i * 2, Math.round(x * 32767), true);
  }
  return out;
}

/** Fixed-capacity ring of 16kHz samples: the pre-roll. */
export class PreRollBuffer {
  private buf: Float32Array;
  private write = 0;
  private filled = 0;

  constructor(ms: number = PREROLL_MS) {
    this.buf = new Float32Array(Math.round((PCM_RATE * ms) / 1000));
  }

  push(chunk: Float32Array): void {
    for (let i = 0; i < chunk.length; i++) {
      this.buf[this.write] = chunk[i];
      this.write = (this.write + 1) % this.buf.length;
      if (this.filled < this.buf.length) this.filled++;
    }
  }

  /** Oldest-to-newest copy of everything held (<= capacity). */
  snapshot(): Float32Array {
    const out = new Float32Array(this.filled);
    const start = (this.write - this.filled + this.buf.length) % this.buf.length;
    for (let i = 0; i < this.filled; i++)
      out[i] = this.buf[(start + i) % this.buf.length];
    return out;
  }

  clear(): void {
    this.write = 0;
    this.filled = 0;
  }
}
