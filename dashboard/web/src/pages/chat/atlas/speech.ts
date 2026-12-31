// Atlas Operator — the single spoken-reply queue (pure, unit-tested).
//
// Dogfood bug: a reply played in the normal (server TTS) voice and
// then again in the robot browser voice. Several paths could each
// enqueue/speak the same sentence: every mounted Conversation pane
// runs its own useOperatorVoice + streaming effect, the watcher
// announcement path called speak() (which cleared the queue), the
// filler raced the reply, and a playback that had actually started
// but then errored/rejected was treated as "never spoke" and
// repeated via speechSynthesis. The fix is structural: ONE
// module-level queue shared by every hook instance, every sentence
// carrying a stable id (turn + offset), duplicates dropped by id,
// and fallback only when playback never started (see
// useOperatorVoice playBlob/speakSentenceSynth).
//
// This file is the queue + dedupe + caption/remainder helpers with
// no DOM, so tests/atlas-operator.test.mjs covers them in node.

export type SpeechKind = "reply" | "filler" | "announce";

export type SpeechItem = {
  /** Stable dedupe id: same sentence via any path/pane = same id. */
  id: string;
  text: string;
  kind: SpeechKind;
  /** Reply group (one turn): all its sentences share one provider. */
  group: string;
};

export type SpeechProvider = "server" | "device";

/**
 * One provider per reply, decided by its first sentence. Dogfood:
 * sentence one played via Piper, sentence two hit "Invalid CSRF
 * token" and dropped to the robot device voice mid-reply. Once a
 * group is locked, later sentences never switch — server-locked
 * failures retry the server (after a CSRF refresh) and then skip
 * rather than mix; device fallback is whole-reply only.
 */
export class ProviderLocks {
  private locks = new Map<string, SpeechProvider>();

  get(group: string): SpeechProvider | undefined {
    return this.locks.get(group);
  }

  /** First lock wins; returns the group's provider. */
  lock(group: string, provider: SpeechProvider): SpeechProvider {
    const existing = this.locks.get(group);
    if (existing) return existing;
    this.locks.set(group, provider);
    while (this.locks.size > 64) {
      const oldest = this.locks.keys().next().value as string;
      this.locks.delete(oldest);
    }
    return provider;
  }
}

/** A CSRF rejection worth a token-refresh + retry, not a fallback. */
export function isCsrfError(status: number | undefined, message: string): boolean {
  return status === 403 && /csrf/i.test(message || "");
}

const SEEN_CAP = 512;
/** A second filler this soon after the last is a duplicate race. */
export const FILLER_MIN_GAP_MS = 8000;

export class SpeechQueue {
  private items: SpeechItem[] = [];
  private seen = new Set<string>();
  private seenOrder: string[] = [];
  private lastFillerAt = -Infinity;
  /** Bumped by clear(): in-flight playback from before is stale. */
  generation = 0;

  get length(): number {
    return this.items.length;
  }

  peek(): SpeechItem | undefined {
    return this.items[0];
  }

  peekMany(count: number): SpeechItem[] {
    return this.items.slice(0, Math.max(0, count));
  }

  /** True if this id was ever accepted (queued, playing or played). */
  hasSeen(id: string): boolean {
    return this.seen.has(id);
  }

  private remember(id: string): void {
    this.seen.add(id);
    this.seenOrder.push(id);
    while (this.seenOrder.length > SEEN_CAP) {
      const old = this.seenOrder.shift() as string;
      this.seen.delete(old);
    }
  }

  /**
   * Enqueue unless the id is a duplicate. Real speech (reply /
   * announce) supersedes a still-queued filler — "One moment."
   * must never play after (or instead of) the answer. Filler is
   * dropped if one is already queued or played moments ago (two
   * panes racing the same backchannel). Returns true if queued.
   */
  enqueue(item: SpeechItem, now: number = Date.now()): boolean {
    if (!item.text.trim() || this.seen.has(item.id)) return false;
    if (item.kind === "filler") {
      if (this.items.some((i) => i.kind === "filler")) return false;
      if (now - this.lastFillerAt < FILLER_MIN_GAP_MS) return false;
      this.lastFillerAt = now;
    } else {
      this.items = this.items.filter((i) => i.kind !== "filler");
    }
    this.remember(item.id);
    this.items.push(item);
    return true;
  }

  /**
   * Announcements (watcher outcomes) go next, ahead of queued
   * reply sentences but never interrupting the sentence already
   * playing — the old speak() cleared the whole reply queue, and
   * the streaming flush then re-spoke the tail.
   */
  enqueueNext(item: SpeechItem, now: number = Date.now()): boolean {
    if (!item.text.trim() || this.seen.has(item.id)) return false;
    this.items = this.items.filter((i) => i.kind !== "filler");
    this.remember(item.id);
    void now;
    this.items.unshift(item);
    return true;
  }

  shift(): SpeechItem | undefined {
    return this.items.shift();
  }

  /** Drop everything queued and invalidate in-flight playback. */
  clear(): void {
    this.items = [];
    this.generation += 1;
  }
}

/**
 * Fallback rule: repeat a sentence in the fallback voice ONLY if
 * the primary never actually started. A slow start, a play()
 * rejection after `playing`, or a mid-sentence error all mean the
 * user already heard (part of) it — repeating is the double-voice
 * bug. Interrupted (barge-in/stop) never falls back either.
 */
export type PlaybackOutcome = "played" | "never-started" | "interrupted";

export function shouldFallback(outcome: PlaybackOutcome): boolean {
  return outcome === "never-started";
}

/**
 * Remainder of a finished reply still to speak. spokenUpTo is an
 * offset into the STREAMED text; the final message usually extends
 * it verbatim, but if it diverges (edited/tool text folded in),
 * slicing by offset can re-include sentences already spoken.
 * Then speak only final sentences not already in the spoken part.
 */
export function remainderToSpeak(
  finalText: string,
  streamedText: string,
  spokenUpTo: number,
): string {
  const spoken = streamedText.slice(0, Math.max(0, spokenUpTo));
  if (!spoken) return finalText.trim();
  if (finalText.slice(0, spoken.length) === spoken)
    return finalText.slice(spoken.length).trim();
  const norm = (s: string) => s.replace(/\s+/g, " ").trim().toLowerCase();
  const spokenNorm = norm(spoken);
  const sentences =
    finalText.match(/[^.!?]+[.!?]+["')\]]*\s*|[^.!?]+$/g) || [finalText];
  return sentences
    .map((s) => s.trim())
    .filter((s) => s && !spokenNorm.includes(norm(s)))
    .join(" ");
}

export type CaptionMessage = { id: string; role: string; content: string };

/**
 * Call captions with a clean slate: only messages that arrived
 * after the call opened (floorId = last message id at entry, ""
 * when the session was empty) may caption. Seeding from session
 * history showed the previous typed exchange as if just spoken.
 * Streaming captions only when the stream belongs to this call:
 * either nothing was streaming at entry, or a user message from
 * this call precedes it.
 */
export function callCaptions(
  messages: CaptionMessage[],
  floorId: string | null,
  streaming: string,
  streamingAtEntry: boolean,
): { userCaption: string; assistantCaption: string } {
  if (floorId === null) return { userCaption: "", assistantCaption: "" };
  const floorAt = floorId
    ? messages.findIndex((m) => m.id === floorId)
    : -1;
  // Floor message vanished (session switched): show nothing rather
  // than resurrecting history from another conversation.
  const fresh = floorId && floorAt < 0 ? [] : messages.slice(floorAt + 1);
  const userCaption =
    [...fresh].reverse().find((m) => m.role === "user")?.content || "";
  const freshAssistant =
    [...fresh].reverse().find((m) => m.role !== "user" && m.content.trim())
      ?.content || "";
  const streamIsOurs =
    Boolean(streaming) && (!streamingAtEntry || Boolean(userCaption));
  return {
    userCaption,
    assistantCaption: (streamIsOurs ? streaming : freshAssistant).slice(-700),
  };
}

/** Smooth a level toward its target (frame-rate independent-ish). */
export function smoothLevel(current: number, target: number, dtMs: number): number {
  const clamped = Math.max(0, Math.min(1, target));
  // ~90ms time constant: responsive but no jitter between frames.
  const k = 1 - Math.exp(-Math.max(0, dtMs) / 90);
  return current + (clamped - current) * k;
}

/** Logo scale for a 0..1 level; 1 when reduced motion is on. */
export function logoScale(level: number, reducedMotion: boolean): number {
  if (reducedMotion) return 1;
  return 1 + Math.max(0, Math.min(1, level)) * 0.16;
}
