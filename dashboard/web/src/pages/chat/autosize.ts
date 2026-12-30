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
 * only touch the live element's height when it actually changes. */
export function measureTextareaHeight(el: HTMLTextAreaElement): number {
  const cs = getComputedStyle(el);
  const mirror = document.createElement("textarea");
  mirror.value = el.value;
  mirror.rows = 1;
  mirror.setAttribute("aria-hidden", "true");
  mirror.tabIndex = -1;
  mirror.style.cssText = [
    "position:absolute",
    "visibility:hidden",
    "pointer-events:none",
    "left:-9999px",
    "top:0",
    `width:${el.clientWidth}px`,
    "height:auto",
    "min-height:0",
    "max-height:none",
    `padding:${cs.padding}`,
    `border:${cs.border}`,
    `box-sizing:${cs.boxSizing}`,
    `font:${cs.font}`,
    `font-size:${cs.fontSize}`,
    `line-height:${cs.lineHeight}`,
    `letter-spacing:${cs.letterSpacing}`,
    `white-space:${cs.whiteSpace}`,
    `word-break:${cs.wordBreak}`,
    "overflow:hidden",
    "resize:none",
  ].join(";");
  document.body.appendChild(mirror);
  const height = mirror.scrollHeight;
  mirror.remove();
  return height;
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
      const max = parseFloat(getComputedStyle(el).maxHeight) || 168;
      const min = parseFloat(getComputedStyle(el).minHeight) || 0;
      const content = measureTextareaHeight(el);
      const next = Math.max(min, Math.min(content, max));
      if (Math.abs(el.clientHeight - next) > 0.5) {
        el.style.height = `${next}px`;
      }
      el.style.overflowY = content > max ? "auto" : "hidden";
      if (content <= max && el.scrollTop !== 0) el.scrollTop = 0;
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
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", schedule);
      window.visualViewport?.removeEventListener("resize", schedule);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ref, value, ...extraDeps]);
}
