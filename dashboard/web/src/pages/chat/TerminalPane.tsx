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
    const term = new XTerm({
      cursorBlink: true,
      cursorStyle: "bar",
      scrollback: 5000,
      fontFamily: "JetBrains Mono, ui-monospace, monospace",
      fontSize: 13,
      theme: {
        background: "#0d0f11",
        foreground: "#e8eaed",
        cursor: "#e8a33d",
        selectionBackground: "rgba(232,163,61,0.3)",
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
        /* renderer not ready; the next chunk will catch up */
      }
    };

    const open = () => {
      const el = hostRef.current;
      if (!el || !el.clientWidth || !el.clientHeight) return false;
      try {
        term.open(el);
        opened = true;
      } catch {
        return false; // still no layout; the observer will call us again
      }
      // Attach the byte pipe only now: a write before open is what kills the
      // viewport, and subscribing replays the server's ring buffer anyway.
      off = registerOutput(tid, write);
      subscribe(tid);
      if (pending.length) {
        const queued = pending.splice(0).join("");
        if (queued) write(queued);
      }
      return true;
    };

    const fitNow = () => {
      if (!opened && !open()) return;
      try {
        fit.fit();
      } catch {
        /* container not sized yet */
      }
    };
    fitNow();
    termRef.current = term;

    // Terminal input → server.
    const onData = term.onData((d) =>
      send({ t: "terminal_input", tid, data: d }),
    );
    const onResize = term.onResize(({ cols, rows }) =>
      send({ t: "terminal_resize", tid, cols, rows }),
    );

    const ro = new ResizeObserver(() => {
      fitNow();
    });
    ro.observe(hostRef.current);

    return () => {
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
