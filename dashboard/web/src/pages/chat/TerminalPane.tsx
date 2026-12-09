import { useEffect, useRef } from "react";
import { Terminal as XTerm } from "xterm";
import { FitAddon } from "xterm-addon-fit";
import "xterm/css/xterm.css";
import { Frame } from "./useChatSocket";

// Real terminal pane — renders bytes from a server-side PTY via xterm.js.
// Input + resize are sent back over the chat WebSocket.
export default function TerminalPane({
  tid,
  send,
  subscribe,
  unsubscribe,
  registerOutput,
}: {
  tid: string;
  send: (f: Frame) => void;
  subscribe: (sid: string) => void;
  unsubscribe: (sid: string) => void;
  registerOutput: (tid: string, fn: (data: string) => void) => () => void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const termRef = useRef<XTerm | null>(null);

  useEffect(() => {
    if (!hostRef.current) return;
    // xterm needs literal colors: read the design tokens at mount so the
    // terminal tracks the warm-graphite system instead of a frozen copy.
    const cssVar = (name: string, fallback: string) =>
      getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
    const term = new XTerm({
      cursorBlink: true,
      cursorStyle: "bar",
      scrollback: 5000,
      fontFamily: cssVar("--font-mono", "ui-monospace, monospace"),
      fontSize: 13,
      theme: {
        background: cssVar("--bg", "#1b1916"),
        foreground: cssVar("--text", "#ede8df"),
        cursor: cssVar("--accent", "#d99a3d"),
        selectionBackground: "rgba(217,154,61,0.3)",
      },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);

    // xterm throws "Cannot read properties of undefined (reading 'dimensions')"
    // from its viewport when it is opened into a host with no layout, or written
    // to before its first render. A pane inside a hidden tab (display:none) is
    // exactly that. So: nothing touches the terminal until the host is visible,
    // and bytes that arrive early are buffered here and flushed on open.
    let opened = false;
    let off: (() => void) | null = null;
    const pending: string[] = [];

    const write = (data: string) => {
      if (!opened) {
        pending.push(data);
        return;
      }
      try {
        term.write(data);
      } catch {
        // Renderer not initialized yet ("reading 'dimensions'"): re-buffer
        // instead of dropping bytes — flushed after fit/open settles.
        pending.push(data);
        scheduleFlush();
      }
    };

    let flushRaf = 0;
    const scheduleFlush = () => {
      if (flushRaf || !opened) return;
      flushRaf = requestAnimationFrame(() => {
        flushRaf = 0;
        if (!pending.length) return;
        const queued = pending.splice(0).join("");
        try {
          term.write(queued);
        } catch {
          pending.unshift(queued);
          scheduleFlush();
        }
      });
    };

    // Attach the sink immediately and buffer until open(): frames that
    // arrive before first layout must not be dropped (the server ring is
    // capped, so early bytes may never replay). write() itself stays safe —
    // it buffers while closed and only touches xterm after open().
    off = registerOutput(tid, write);

    const open = () => {
      const el = hostRef.current;
      if (!el || !el.clientWidth || !el.clientHeight) return false;
      try {
        term.open(el);
        opened = true;
      } catch {
        return false; // still no layout; the observer will call us again
      }
      subscribe(tid);
      scheduleFlush();
      // Focus so the user can type immediately (the #1 terminal papercut:
      // an opened pane that ignores keystrokes until clicked).
      try {
        term.focus();
      } catch {
        /* focus is best-effort */
      }
      return true;
    };

    let lastFitW = 0;
    let lastFitH = 0;
    const fitNow = () => {
      const el = hostRef.current;
      if (!el) return;
      // Guard the resize feedback loop: fit() changes the terminal size,
      // the server echoes a SIGWINCH redraw, ResizeObserver fires again.
      // Only refit when the host box actually changed size.
      if (el.clientWidth === lastFitW && el.clientHeight === lastFitH && opened) {
        scheduleFlush();
        return;
      }
      lastFitW = el.clientWidth;
      lastFitH = el.clientHeight;
      if (!opened && !open()) return;
      try {
        fit.fit();
      } catch {
        /* container not sized yet */
      }
      scheduleFlush();
    };
    fitNow();
    termRef.current = term;

    // Terminal input → server.
    const onData = term.onData((d) =>
      send({ t: "terminal_input", tid, data: d }),
    );
    let lastCols = 0;
    let lastRows = 0;
    let resizeTimer: ReturnType<typeof setTimeout> | undefined;
    const onResize = term.onResize(({ cols, rows }) => {
      if (cols === lastCols && rows === lastRows) return;
      lastCols = cols;
      lastRows = rows;
      if (resizeTimer) clearTimeout(resizeTimer);
      resizeTimer = setTimeout(
        () => send({ t: "terminal_resize", tid, cols, rows }),
        60,
      );
    });

    const ro = new ResizeObserver(() => {
      fitNow();
    });
    ro.observe(hostRef.current);

    return () => {
      if (resizeTimer) clearTimeout(resizeTimer);
      if (flushRaf) cancelAnimationFrame(flushRaf);
      ro.disconnect();
      onData.dispose();
      onResize.dispose();
      if (off) off();
      unsubscribe(tid);
      term.dispose();
    };
  }, [tid, send, subscribe, unsubscribe, registerOutput]);

  return <div className="chat-term-host" ref={hostRef} />;
}
