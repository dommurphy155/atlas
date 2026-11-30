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
  registerOutput,
}: {
  tid: string;
  send: (f: Frame) => void;
  subscribe: (sid: string) => void;
  registerOutput: (tid: string, fn: (data: string) => void) => void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const termRef = useRef<XTerm | null>(null);

  useEffect(() => {
    if (!hostRef.current) return;
    const term = new XTerm({
      cursorBlink: true,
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
    term.open(hostRef.current);
    try {
      fit.fit();
    } catch {
      /* container not sized yet */
    }
    termRef.current = term;

    // Server output → terminal.
    registerOutput(tid, (data) => term.write(data));

    // Subscribing replays the ring-buffer snapshot.
    subscribe(tid);

    // Terminal input → server.
    const onData = term.onData((d) =>
      send({ t: "terminal_input", tid, data: d }),
    );
    const onResize = term.onResize(({ cols, rows }) =>
      send({ t: "terminal_resize", tid, cols, rows }),
    );

    const ro = new ResizeObserver(() => {
      try {
        fit.fit();
      } catch {
        /* ignore */
      }
    });
    ro.observe(hostRef.current);

    return () => {
      ro.disconnect();
      onData.dispose();
      onResize.dispose();
      term.dispose();
    };
  }, [tid, send, subscribe, registerOutput]);

  return <div className="chat-term-host" ref={hostRef} />;
}
