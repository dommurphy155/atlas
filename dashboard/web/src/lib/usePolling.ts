import { createContext, useContext, useEffect, useRef } from "react";

/* Whether the page reading this is the one on screen. A tab that is open but
   hidden (another tab is in front, or the pane is closed) is mounted so its
   state survives, but it must not poll or animate. */
export const ActiveCtx = createContext(true);
export const useActive = () => useContext(ActiveCtx);

/* Poll `fn` every `ms` while this page is the visible one.
   - Waits out a slow call instead of stacking a second one on top of it.
   - Stops dead when the browser tab is backgrounded, and catches up at once
     when it comes back.
   - Never runs at all while the page is hidden in the UI. */
export function usePolling(fn: () => void | Promise<void>, ms: number) {
  const ref = useRef(fn);
  // Effect-time refresh: render stays pure; the interval below reads
  // ref.current after commit, so it always sees the latest callback.
  useEffect(() => { ref.current = fn; }, [fn]);
  const active = useActive();
  // Shared across effect instances: a visibility catch-up or an
  // active/ms change used to start a second tick while the first was
  // still in flight (the sequential timer only prevented self-overlap).
  const inFlight = useRef(false);

  useEffect(() => {
    if (!active || ms <= 0) return;
    let timer: number | undefined;
    let stopped = false;

    // Single-timer schedule: clearing before setting collapses any
    // duplicate chains (visibility catch-up + in-flight retry) into one.
    const schedule = () => {
      if (stopped) return;
      window.clearTimeout(timer);
      timer = window.setTimeout(tick, ms);
    };
    const tick = async () => {
      if (stopped) return;
      if (inFlight.current) {
        // Another effect instance's tick is running; retry next interval
        // instead of overlapping it — or dying silently (the old tick's
        // cleanup means it will not reschedule for us).
        schedule();
        return;
      }
      if (!document.hidden) {
        inFlight.current = true;
        try {
          await ref.current();
        } catch {
          /* a failed poll is shown by the page; the next one is already due */
        } finally {
          inFlight.current = false;
        }
      }
      schedule();
    };

    const onVisible = () => {
      if (inFlight.current) return; // in-flight tick reschedules itself
      window.clearTimeout(timer);
      if (!document.hidden) void tick();
    };

    // First paint must not wait a whole interval: Keypool (6s) and
    // Analytics (15s) sat on a bare skeleton for their first tick.
    void tick();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [ms, active]);
}

/* One switch for every looping animation in the app. While the browser tab is
   in the background the whole document is marked asleep and CSS holds every
   animation on its current frame — nothing repaints for a window nobody is
   looking at. */
export function usePageAwake() {
  useEffect(() => {
    const set = () => {
      document.documentElement.dataset.awake = document.hidden ? "0" : "1";
    };
    set();
    document.addEventListener("visibilitychange", set);
    return () => document.removeEventListener("visibilitychange", set);
  }, []);
}
