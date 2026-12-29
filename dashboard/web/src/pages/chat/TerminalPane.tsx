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
  subscribe: (sid: string, after?: number, reset?: boolean) => void;
  unsubscribe: (sid: string, after?: number, reset?: boolean) => void;
  registerOutput: (tid: string, fn: (data: string, meta?: { seq?: number; offset?: number; snapshot?: boolean }) => void) => () => void;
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
        background: cssVar("--bg", "#050303"),
        foreground: cssVar("--text", "#f4ede3"),
        cursor: cssVar("--accent", "#c9712e"),
        selectionBackground: "rgba(224,127,46,0.3)",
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
    // Bounded pending buffer: a hidden pane (display:none, never opened)
    // receiving a busy PTY's output grew this without limit for the life
    // of the page. Cap ~256KB, dropping the OLDEST bytes — the tail is
    // what the user sees on open, and xterm scrollback is finite anyway.
    const PENDING_CAP = 256 * 1024;
    let pendingBytes = 0;
    const trimPending = () => {
      while (pendingBytes > PENDING_CAP && pending.length > 1) {
        pendingBytes -= pending.shift()!.length;
      }
      if (pendingBytes > PENDING_CAP && pending.length === 1) {
        pending[0] = pending[0].slice(-PENDING_CAP);
        pendingBytes = pending[0].length;
      }
    };
    const buffer = (data: string) => {
      pending.push(data);
      pendingBytes += data.length;
      trimPending();
    };

    // Char offset already rendered into THIS xterm. Every reconnect
    // re-subscribes and the hub answers with a snapshot; without
    // trimming the overlap, the whole scrollback echoed again mid-line
    // (Yog: pwd/cd appearing twice). Frames carry (offset, seq=end).
    let receivedEnd = 0;
    const write = (
      data: string,
      meta?: { seq?: number; offset?: number; snapshot?: boolean },
    ) => {
      if (meta && typeof meta.seq === "number") {
        const offset = meta.offset ?? meta.seq - [...data].length;
        if (meta.snapshot && meta.seq < receivedEnd) {
          // New epoch (server restart / ring forgotten): cursor from
          // the old stream would drop every new byte. Reset.
          receivedEnd = 0;
          pending.length = 0;
          pendingBytes = 0;
          if (opened) { try { term.reset(); } catch { /* best-effort */ } }
        }
        if (meta.seq <= receivedEnd) return; // fully already rendered
        if (offset < receivedEnd) {
          // Partial overlap: drop the already-rendered prefix. Slice by
          // code points to match the server's char offsets.
          data = [...data].slice(receivedEnd - offset).join("");
        }
        receivedEnd = meta.seq;
        if (!data) return;
      }
      if (!opened) {
        buffer(data);
        return;
      }
      try {
        term.write(data);
      } catch {
        // Renderer not initialized yet ("reading 'dimensions'"): re-buffer
        // instead of dropping bytes — flushed after fit/open settles.
        buffer(data);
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
        pendingBytes = 0;
        try {
          term.write(queued);
        } catch {
          pending.unshift(queued);
          pendingBytes = queued.length;
          trimPending();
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
      if (opened) return true; // never subscribe twice from one pane
      const el = hostRef.current;
      if (!el || !el.clientWidth || !el.clientHeight) return false;
      try {
        term.open(el);
        opened = true;
      } catch {
        return false; // still no layout; the observer will call us again
      }
      // Fresh pane, nothing rendered: reset the resume cursor so the
      // hub sends the full snapshot. Reconnects resume from cursor.
      subscribe(tid, 0, true);
      scheduleFlush();
      // Focus only a terminal the user just created (flag set by
      // newTerminalTab). Restored/reloaded terminals never steal the
      // keyboard — that was the trap: Tab/Ctrl+K/Ctrl+` never escaped.
      try {
        if (sessionStorage.getItem("atlas.term-autofocus") === tid) {
          sessionStorage.removeItem("atlas.term-autofocus");
          term.focus();
        }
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

    /* Escape hatches out of the PTY (xterm otherwise eats every key):
       Ctrl+] / F6 leave to the chat, Ctrl+K opens the palette,
       Ctrl+` toggles back to chat. Returning false keeps the chord
       out of the shell. Plain Tab stays completion, Esc stays vim's. */
    term.attachCustomKeyEventHandler((e) => {
      if (e.type !== "keydown") return true;
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        // Stop the raw chord reaching window: App's Ctrl+K toggle would
        // immediately close the palette this dispatch just opened.
        e.stopPropagation();
        window.dispatchEvent(new Event("atlas:open-palette"));
        return false;
      }
      if (mod && e.key === "`") {
        e.preventDefault();
        e.stopPropagation(); // else Chat's window handler toggles twice
        window.dispatchEvent(new Event("atlas:toggle-terminal"));
        return false;
      }
      if ((e.ctrlKey && e.key === "]") || e.key === "F6") {
        e.preventDefault();
        e.stopPropagation();
        const target =
          document.querySelector<HTMLElement>(".chat-input") ||
          document.querySelector<HTMLElement>('.chat-tab-main[aria-selected="true"]') ||
          document.getElementById("main-content");
        target?.focus();
        return false;
      }
      return true;
    });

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

    const onFocusReq = (e: Event) => {
      if ((e as CustomEvent<string>).detail === tid) term.focus();
    };
    window.addEventListener("atlas:focus-terminal", onFocusReq);
    const ro = new ResizeObserver(() => {
      fitNow();
    });
    ro.observe(hostRef.current);

    return () => {
      if (resizeTimer) clearTimeout(resizeTimer);
      if (flushRaf) cancelAnimationFrame(flushRaf);
      window.removeEventListener("atlas:focus-terminal", onFocusReq);
      ro.disconnect();
      onData.dispose();
      onResize.dispose();
      if (off) off();
      unsubscribe(tid);
      term.dispose();
    };
  }, [tid, send, subscribe, unsubscribe, registerOutput]);

  /* Mobile key bar: phone/tablet keyboards have no Ctrl, Tab, Esc or
     arrows, so a shell is half-unusable without these. Buttons send
     the raw bytes a laptop keyboard would. pointerdown +
     preventDefault so tapping never steals focus from xterm (which
     would dismiss the on-screen keyboard); arrows repeat on hold. */
  const KEYS: { label: string; data: string; title: string; repeat?: boolean }[] = [
    { label: "^C", data: "\x03", title: "Ctrl+C — interrupt" },
    { label: "^Z", data: "\x1a", title: "Ctrl+Z — suspend" },
    { label: "^D", data: "\x04", title: "Ctrl+D — end of input / exit" },
    { label: "Tab", data: "\t", title: "Tab — complete" },
    { label: "Esc", data: "\x1b", title: "Escape" },
    { label: "↑", data: "\x1b[A", title: "Up — previous command", repeat: true },
    { label: "↓", data: "\x1b[B", title: "Down — next command", repeat: true },
    { label: "←", data: "\x1b[D", title: "Left", repeat: true },
    { label: "→", data: "\x1b[C", title: "Right", repeat: true },
  ];
  const holdRef = useRef<{ delay?: ReturnType<typeof setTimeout>; tick?: ReturnType<typeof setInterval> }>({});
  const stopHold = () => {
    if (holdRef.current.delay) clearTimeout(holdRef.current.delay);
    if (holdRef.current.tick) clearInterval(holdRef.current.tick);
    holdRef.current = {};
  };
  const press = (data: string, repeat?: boolean) => (e: React.PointerEvent) => {
    e.preventDefault();
    send({ t: "terminal_input", tid, data });
    termRef.current?.focus();
    if (repeat) {
      stopHold();
      holdRef.current.delay = setTimeout(() => {
        holdRef.current.tick = setInterval(
          () => send({ t: "terminal_input", tid, data }),
          70,
        );
      }, 400);
    }
  };

  return (
    <>
      <div className="chat-term-host" ref={hostRef} role="application" aria-label="Terminal. Press Control right-bracket to leave the terminal, Control K for the command palette." />
      <div className="chat-term-keys" role="toolbar" aria-label="Terminal keys">
        {KEYS.map((k) => (
          <button
            key={k.label}
            type="button"
            className="chat-term-key"
            title={k.title}
            aria-label={k.title}
            onPointerDown={press(k.data, k.repeat)}
            onPointerUp={stopHold}
            onPointerLeave={stopHold}
            onPointerCancel={stopHold}
            onContextMenu={(e) => e.preventDefault()}
          >
            {k.label}
          </button>
        ))}
      </div>
    </>
  );
}
