import { useEffect, useMemo, useRef, useState } from "react";

/* Ambient thinking window: a fixed two-line viewport into the live
   reasoning summary / progress stream every agent already emits.
   Older text fades up and out under a mask while the newest line
   settles in — a live window, not a transcript. Fixed height means
   the conversation never jumps as text streams. */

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

export default function AmbientThinking({
  text,
  className = "",
  open = true,
}: {
  text: string;
  className?: string;
  open?: boolean;
}) {
  const lines = useMemo(() => ambientLines(text), [text]);
  const [shift, setShift] = useState(0);
  const prevCount = useRef(0);

  /* When a new line arrives, nudge the stack down a few px and let
     CSS ease it back — continuous flow instead of a hard swap. */
  useEffect(() => {
    if (lines.length && lines[lines.length - 1].key !== prevCount.current) {
      prevCount.current = lines[lines.length - 1].key;
      setShift(5);
      const raf = requestAnimationFrame(() =>
        requestAnimationFrame(() => setShift(0)),
      );
      return () => cancelAnimationFrame(raf);
    }
  }, [lines]);

  return (
    <div
      className={`ambient-thinking ${open ? "is-open" : "is-closed"} ${className}`}
      aria-hidden="true"
      data-lines={lines.length}
      data-open={open ? "true" : "false"}
    >
      <div
        className="ambient-thinking-stack"
        style={{ transform: `translateY(${shift}px)` }}
      >
        {lines.map((line, i) => (
          <div
            key={line.key}
            className={`ambient-thinking-line age-${lines.length - 1 - i}`}
          >
            {line.text}
          </div>
        ))}
      </div>
    </div>
  );
}
