import { useEffect, useMemo, useRef, useState } from "react";

/* Ambient thinking window: a fixed two-line viewport into the live
   reasoning summary / progress stream every agent already emits.
   Older text fades up and out under a mask while the newest line
   settles in — a live window, not a transcript. Fixed height means
   the conversation never jumps as text streams.

   Display pacing: agents often think faster than a person can read,
   and updating on every token strobes. The DISPLAY is slowed, not
   the agent — shown lines advance at most once per AMBIENT_HOLD_MS,
   intermediate phrases are skipped rather than flashed, only
   meaningful phrases are shown, and collapse waits
   AMBIENT_COLLAPSE_MS after thinking stops so the window never
   blinks in and out between bursts. */

export const AMBIENT_HOLD_MS = 1500;
export const AMBIENT_COLLAPSE_MS = 1800;

export interface AmbientLine {
  key: number;
  text: string;
}

/** Split the stream tail into phrase-sized lines with stable keys
 *  (absolute offsets), keeping only the last few for the window. */
export function ambientLines(text: string, keep = 3): AmbientLine[] {
  const clean = text.replace(/\s+/g, " ").trim();
  if (!clean) return [];
  const lines: AmbientLine[] = [];
  let start = 0;
  for (let i = 0; i < clean.length; i++) {
    const ch = clean[i];
    const boundary =
      (".!?…".includes(ch) && clean[i + 1] === " ") || i - start >= 110;
    if (boundary && i + 1 < clean.length) {
      const cut = ch === " " ? i : i + 1;
      const seg = clean.slice(start, cut).trim();
      if (seg) lines.push({ key: start, text: seg });
      start = cut;
      while (clean[start] === " ") start++;
      i = start - 1;
    }
  }
  const tail = clean.slice(start).trim();
  if (tail) lines.push({ key: start, text: tail });
  /* Buffer lone partial tokens: a new thinking block after tool calls
     streams in word by word, and showing just "The" is noise. Keep
     the previous phrase until the tail is a meaningful fragment. */
  while (lines.length > 1
      && lines[lines.length - 1].text.length < 16
      && !/[.!?…]$/.test(lines[lines.length - 1].text)) {
    lines.pop();
  }
  return lines.slice(-keep);
}

/** Meaningful phrases only: a real fragment of thought, never a
 *  generic status word or a two-word stub flashing past. */
export function meaningfulAmbientLines(text: string): AmbientLine[] {
  /* Exactly two lines for the fixed two-line viewport: a third
     line squeezed the stack and shifted both visible lines on
     every advance, which read as twitching (2026-12-31). */
  return ambientLines(text, 2).filter((line) => {
    const t = line.text.trim();
    if (/^(thinking|working|active|replying|done|ok)…?\.?$/i.test(t)) {
      return false;
    }
    const words = t.split(/\s+/).filter(Boolean).length;
    return words >= 3 && (t.length >= 18 || /[.!?…]$/.test(t));
  });
}

function sameLines(a: AmbientLine[], b: AmbientLine[]): boolean {
  return a.length === b.length
    && a.every((line, i) => line.key === b[i].key && line.text === b[i].text);
}

export default function AmbientThinking({
  text,
  className = "",
  open = true,
}: {
  text: string;
  className?: string;
  open?: boolean;
}) {
  const candidate = useMemo(() => meaningfulAmbientLines(text), [text]);
  const [displayed, setDisplayed] = useState<AmbientLine[]>([]);
  const [gen, setGen] = useState(0);
  const [effectiveOpen, setEffectiveOpen] = useState(false);
  const pendingRef = useRef<AmbientLine[]>([]);
  const displayedRef = useRef<AmbientLine[]>([]);
  const lastAdvanceRef = useRef(0);
  const advanceTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const closeTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  /* Pace the display: first meaningful phrase shows at once, after
     that the shown lines hold for AMBIENT_HOLD_MS minimum. A fast
     stream only ever replaces the pending snapshot, so phrases that
     arrive and are superseded inside one hold are skipped, never
     flashed. */
  useEffect(() => {
    pendingRef.current = candidate;
    if (!candidate.length) return;
    if (sameLines(displayedRef.current, candidate)) return;
    const advance = () => {
      advanceTimer.current = null;
      const next = pendingRef.current;
      if (!next.length || sameLines(displayedRef.current, next)) return;
      displayedRef.current = next;
      lastAdvanceRef.current = Date.now();
      setDisplayed(next);
      setGen((g) => g + 1);
    };
    if (!displayedRef.current.length) {
      advance();
      return;
    }
    if (advanceTimer.current) return;
    const wait = Math.max(
      0, lastAdvanceRef.current + AMBIENT_HOLD_MS - Date.now());
    advanceTimer.current = setTimeout(advance, wait);
  }, [candidate]);

  /* Collapse delay: opening is immediate, closing waits so a brief
     gap between thinking bursts does not blink the window shut and
     open again. New thinking inside the delay cancels the close. */
  useEffect(() => {
    const wantOpen = open && candidate.length > 0;
    if (wantOpen) {
      if (closeTimer.current) clearTimeout(closeTimer.current);
      closeTimer.current = null;
      setEffectiveOpen(true);
      return;
    }
    if (!effectiveOpen || closeTimer.current) return;
    closeTimer.current = setTimeout(() => {
      closeTimer.current = null;
      setEffectiveOpen(false);
      /* Clear after the collapse glide so reopening never flashes
         the previous burst's lines. */
      setTimeout(() => {
        displayedRef.current = [];
        pendingRef.current = [];
        setDisplayed([]);
      }, 700);
    }, AMBIENT_COLLAPSE_MS);
  }, [open, candidate, effectiveOpen]);

  useEffect(() => () => {
    if (advanceTimer.current) clearTimeout(advanceTimer.current);
    if (closeTimer.current) clearTimeout(closeTimer.current);
  }, []);

  const shown = effectiveOpen || displayed.length > 0;
  return (
    <div
      className={`ambient-thinking ${effectiveOpen ? "is-open" : "is-closed"} ${className}`}
      aria-hidden="true"
      data-lines={displayed.length}
      data-open={effectiveOpen ? "true" : "false"}
      data-gen={gen}
    >
      <div className="ambient-thinking-stack">
        {shown && displayed.map((line, i) => {
          const age = displayed.length - 1 - i;
          return (
            <div
              /* Stable key per phrase: a growing tail updates in
                 place. Remounting the newest line per advance
                 replayed the entry animation and twitched. */
              key={line.key}
              className={`ambient-thinking-line age-${age}`}
            >
              {line.text}
            </div>
          );
        })}
      </div>
    </div>
  );
}
