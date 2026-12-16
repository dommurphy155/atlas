import { useCallback, useEffect, useRef, useState } from "react";

/* Edge-fade affordance for horizontally scrolling rows (composer
   quick bar, agent pills): fade only the edge(s) that actually have
   more content beyond them, so overflow is visible instead of silent
   and a row that fits is never faded. Pair with .scroll-fade-l/r in
   chat-responsive.css. */
export function useScrollFade<T extends HTMLElement>(deps: unknown[] = []) {
  const ref = useRef<T | null>(null);
  const [fade, setFade] = useState({ l: false, r: false });

  const check = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    const max = el.scrollWidth - el.clientWidth;
    setFade((prev) => {
      const next = {
        l: max > 1 && el.scrollLeft > 1,
        r: max > 1 && el.scrollLeft < max - 1,
      };
      return prev.l === next.l && prev.r === next.r ? prev : next;
    });
  }, []);

  useEffect(() => {
    check();
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(check);
    ro.observe(el);
    for (const child of Array.from(el.children)) ro.observe(child);
    return () => ro.disconnect();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [check, ...deps]);

  return {
    ref,
    onScroll: check,
    fadeClass: `${fade.l ? "scroll-fade-l" : ""} ${fade.r ? "scroll-fade-r" : ""}`.trim(),
  };
}
