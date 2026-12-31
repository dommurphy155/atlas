import { useLayoutEffect, type RefObject } from "react";

/* Autosize a composer textarea without ever collapsing the live element.
 *
 * The old approach set the live textarea to height:auto, read
 * scrollHeight, then set the pixel height — on every keystroke. On iOS
 * that collapse/regrow intermittently leaves the caret painted one line
 * below the text (phantom second line, detached caret) and the height
 * stale after keyboard/orientation/font changes, because measurement
 * only ran when the value changed.
 *
 * Instead measure a hidden mirror with the same styles/width/value and
 * only touch the live element's height when it actually changes.
 *
 * 2026-12-31 dogfood ("Hi" with the caret on a phantom line below,
 * iPad PWA, keyboard up): the mirror alone was not enough.
 *  - getComputedStyle().font shorthand is empty/unreliable in
 *    Safari, so the mirror could measure in the wrong face/weight.
 *    Copy every font property individually.
 *  - Mirror width was clientWidth (content+padding, no border /
 *    scrollbar); the live box is border-box, so measure the
 *    border-box width the mirror must wrap inside.
 *  - A hidden/narrow pane (split view, sidebar animating) measured
 *    at ~0 width, wrapped "Hi" onto two lines and pinned that
 *    height. Skip implausibly narrow measurements; the
 *    ResizeObserver re-fits when the pane reaches real width.
 *  - Heights are quantised to whole line boxes: one line of text
 *    is exactly one line tall, never a fractional/phantom second
 *    line for iOS to paint the caret into. While the text stays
 *    on one line the height style is not touched at all. */

export function measureTextareaHeight(el: HTMLTextAreaElement): number {
  const cs = getComputedStyle(el);
  const mirror = document.createElement("textarea");
  mirror.value = el.value;
  mirror.rows = 1;
  mirror.setAttribute("aria-hidden", "true");
  mirror.tabIndex = -1;
  const width = el.getBoundingClientRect().width || el.clientWidth;
  mirror.style.cssText = [
    "position:absolute",
    "visibility:hidden",
    "pointer-events:none",
    "left:-9999px",
    "top:0",
    `width:${width}px`,
    "height:auto",
    "min-height:0",
    "max-height:none",
    `padding:${cs.padding}`,
    `border:${cs.border}`,
    `box-sizing:${cs.boxSizing}`,
    `font-family:${cs.fontFamily}`,
    `font-size:${cs.fontSize}`,
    `font-weight:${cs.fontWeight}`,
    `font-style:${cs.fontStyle}`,
    `font-variant:${cs.fontVariant}`,
    `font-stretch:${cs.fontStretch}`,
    `line-height:${cs.lineHeight}`,
    `letter-spacing:${cs.letterSpacing}`,
    `text-transform:${cs.textTransform}`,
    `text-indent:${cs.textIndent}`,
    `direction:${cs.direction}`,
    `white-space:${cs.whiteSpace}`,
    `word-break:${cs.wordBreak}`,
    `overflow-wrap:${cs.overflowWrap}`,
    `tab-size:${cs.tabSize}`,
    "overflow:hidden",
    "resize:none",
  ].join(";");
  document.body.appendChild(mirror);
  const height = mirror.scrollHeight;
  mirror.remove();
  return height;
}

/** Whole-line height for measured content: lines * lineHeight +
 *  vertical padding, clamped to [min, max]. Pure, unit-pinned. */
export function quantiseComposerHeight(
  content: number,
  lineHeight: number,
  padY: number,
  min: number,
  max: number,
): number {
  if (!(lineHeight > 0)) return Math.max(min, Math.min(content, max));
  /* Ceil, not round: a fractional second line box (iOS font
     metrics) rounded down to one line and the caret flashed
     below the two-line text, clipped by the too-short box. */
  const lines = Math.max(
    1, Math.ceil((content - padY) / lineHeight - 0.01));
  const whole = lines * lineHeight + padY;
  return Math.max(min, Math.min(whole, max));
}

export function useAutosizeTextarea(
  ref: RefObject<HTMLTextAreaElement | null>,
  value: string,
  extraDeps: unknown[] = [],
) {
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    let raf = 0;
    const fit = () => {
      // Hidden / mid-animation pane: a near-zero width wraps even
      // "Hi" onto a phantom second line. Keep the current height;
      // ResizeObserver below re-fits at real width.
      if (el.getBoundingClientRect().width < 40) return;
      const cs = getComputedStyle(el);
      const max = parseFloat(cs.maxHeight) || 168;
      const min = parseFloat(cs.minHeight) || 0;
      const lineHeight = parseFloat(cs.lineHeight) || 0;
      const padY =
        (parseFloat(cs.paddingTop) || 0) +
        (parseFloat(cs.paddingBottom) || 0);
      const content = measureTextareaHeight(el);
      const next = quantiseComposerHeight(
        content, lineHeight, padY, min, max);
      const grew = next > el.clientHeight + 0.5;
      if (Math.abs(el.clientHeight - next) > 0.5) {
        el.style.height = `${next}px`;
      }
      /* Only touch overflow on change: toggling it reflows the
         box (scrollbar width) and the caret paint with it. */
      const overflow = content > max ? "auto" : "hidden";
      if (el.style.overflowY !== overflow) el.style.overflowY = overflow;
      /* One-line content must never sit scrolled: a stale scrollTop
         is the other half of the detached-caret paint on iOS.
         Multi-line must NOT reset: iOS scrolls to the caret on
         line two, and resetting every keystroke made the caret
         flash below the text (2026-12-31 PWA screenshot). */
      const oneLine = next <= Math.max(min, lineHeight + padY) + 0.5;
      if (oneLine && el.scrollTop !== 0) el.scrollTop = 0;
      else if (grew && el.selectionStart === el.value.length)
        el.scrollTop = el.scrollHeight;
    };
    fit();
    // Re-measure when the box width/font can change under us: keyboard
    // open/close (visualViewport), rotation/split-pane resize, webfont
    // swap. Coalesce to one measurement per frame.
    const schedule = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(fit);
    };
    window.addEventListener("resize", schedule);
    window.visualViewport?.addEventListener("resize", schedule);
    document.fonts?.ready.then(schedule).catch(() => {});
    // Split-pane drag / sidebar collapse changes width without a
    // window or visualViewport resize.
    let ro: ResizeObserver | null = null;
    try {
      ro = new ResizeObserver(schedule);
      if (el.parentElement) ro.observe(el.parentElement);
    } catch { /* older browser: resize listeners above still run */ }
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", schedule);
      window.visualViewport?.removeEventListener("resize", schedule);
      ro?.disconnect();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref, value, ...extraDeps]);
}
