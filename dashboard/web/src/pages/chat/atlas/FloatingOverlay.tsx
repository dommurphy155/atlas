import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { ArrowUp, Mic, MicOff, Phone, X } from "lucide-react";
import atlasLogo from "../../../assets/atlas-logo.png";
import atlasLogo360 from "../../../assets/atlas-logo-360.png";
import atlasLogo512 from "../../../assets/atlas-logo-512.png";
import atlasLogo720 from "../../../assets/atlas-logo-720.png";
const atlasLogoSrcSet = `${atlasLogo360} 360w, ${atlasLogo512} 512w, ${atlasLogo720} 720w`;
import BrainPill from "./BrainPill";
import {
  FAB_MARGIN,
  FAB_SIZE,
  clampFabPos,
  dockPosition,
  isFabDrag,
  panelPosition,
  parseFabDock,
  snapDock,
  type FabDock,
  type ViewRect,
} from "./operator";
import type { OperatorView } from "./OperatorPanel";
import type { WakeState } from "./wake";

/* Floating operator: summon Atlas from anywhere in the dashboard.
 *
 * The logo button drags anywhere (pointer capture + rAF transform,
 * no layout thrash) and snaps to the nearest left/right edge on
 * release; edge+offset persist. A drag past the threshold never
 * opens the panel. The panel is measured and clamped inside the
 * VISUAL viewport — with the iPad keyboard up iOS pans that rect,
 * and layout-viewport positioning clipped the panel off the left.
 * CSS additionally caps panel size to the visual viewport with
 * internal scroll, so appearance extremes (text scale, density,
 * radius) can never push it off-screen. */

const QUICK = [
  "What's blocked?",
  "What are my agents doing?",
  "Summarise the latest work",
  "Delegate a task: ",
];
const FAB_KEY = "atlas.operator.fab.v1";

function loadDock(): FabDock {
  try {
    const raw = localStorage.getItem(FAB_KEY);
    return parseFabDock(raw ? JSON.parse(raw) : null);
  } catch {
    return parseFabDock(null);
  }
}
function saveDock(dock: FabDock): void {
  try { localStorage.setItem(FAB_KEY, JSON.stringify(dock)); }
  catch { /* best-effort */ }
}

/** Actually-visible rect (keyboard/pinch pan included). */
function viewRect(): ViewRect {
  const vv = window.visualViewport;
  if (vv) return { x: vv.offsetLeft, y: vv.offsetTop, w: vv.width, h: vv.height };
  return { x: 0, y: 0, w: window.innerWidth, h: window.innerHeight };
}

const WAKE_COPY: Record<WakeState, string> = {
  off: "Wake word off — tap the logo any time.",
  armed: "Wake word on, but not listening yet — tap anywhere in the dashboard to start it (browser mic rule; Safari needs a fresh tap after it goes quiet). Then say “Atlas” and your command — the logo pulses while it listens, no menu opens.",
  listening: "Listening silently — say “Atlas” then your command, anywhere in the dashboard. Click the logo for the menu.",
  capturing: "Listening — say your command.",
  speaking: "Atlas is replying.",
  paused: "Wake word on — paused while Atlas talks, a call is open, or the app is hidden. It resumes on its own; a tap restarts it if Safari has gone quiet.",
  blocked: "Mic blocked — Atlas can't hear the wake word. Allow microphone access for this site, then tap anywhere to retry.",
  unsupported: "This browser has no speech recognition, so no wake word here. Tap the logo instead.",
};

export default function FloatingOverlay({
  open,
  onOpenChange,
  onAsk,
  onTalk,
  onOpenPanel,
  wakeOn,
  wakeState,
  onWakeToggle,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onAsk: (text: string) => void;
  onTalk: () => void;
  onOpenPanel: (view: OperatorView) => void;
  wakeOn: boolean;
  wakeState: WakeState;
  onWakeToggle: (on: boolean) => void;
}) {
  const [draft, setDraft] = useState("");
  const [dock, setDock] = useState<FabDock>(loadDock);
  const [pos, setPos] = useState(() => {
    const v = viewRect();
    return dockPosition(loadDock(), v.w, v.h, FAB_SIZE, FAB_MARGIN, v);
  });
  const [snapping, setSnapping] = useState(false);
  const [panelPos, setPanelPos] = useState<{ x: number; y: number } | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const fabRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLElement>(null);
  const posRef = useRef(pos);
  posRef.current = pos;
  const dockRef = useRef(dock);
  dockRef.current = dock;
  const dragRef = useRef<{
    id: number; startX: number; startY: number;
    fromX: number; fromY: number; moved: boolean;
    x: number; y: number; view: ViewRect;
  } | null>(null);
  const suppressClickUntil = useRef(0);

  const placeFromDock = useCallback((d: FabDock) => {
    const v = viewRect();
    setPos(dockPosition(d, v.w, v.h, FAB_SIZE, FAB_MARGIN, v));
  }, []);

  /* Follow the visual viewport (rotation, keyboard pan, resize):
     re-dock so the button is never stranded off-screen. */
  useEffect(() => {
    let raf = 0;
    const onResize = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(() => {
        if (!dragRef.current) placeFromDock(dockRef.current);
      });
    };
    window.addEventListener("resize", onResize);
    window.addEventListener("orientationchange", onResize);
    const vv = window.visualViewport;
    vv?.addEventListener("resize", onResize);
    vv?.addEventListener("scroll", onResize);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", onResize);
      window.removeEventListener("orientationchange", onResize);
      vv?.removeEventListener("resize", onResize);
      vv?.removeEventListener("scroll", onResize);
    };
  }, [placeFromDock]);

  useEffect(() => {
    if (open) inputRef.current?.focus({ preventScroll: true });
  }, [open ]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onOpenChange(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onOpenChange]);

  /* Measure then clamp the panel inside the visual rect. Runs before
     paint; re-runs on viewport changes while open (keyboard opening
     for the ask box must not clip it). */
  const placePanel = useCallback(() => {
    const el = panelRef.current;
    if (!el) return;
    const v = viewRect();
    setPanelPos(panelPosition(
      posRef.current,
      { w: el.offsetWidth, h: el.offsetHeight },
      v.w, v.h, FAB_SIZE, FAB_MARGIN, v,
    ));
  }, []);
  useLayoutEffect(() => {
    if (!open) { setPanelPos(null); return; }
    placePanel();
    let raf = 0;
    const onResize = () => {
      cancelAnimationFrame(raf);
      raf = requestAnimationFrame(placePanel);
    };
    window.addEventListener("resize", onResize);
    const vv = window.visualViewport;
    vv?.addEventListener("resize", onResize);
    vv?.addEventListener("scroll", onResize);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("resize", onResize);
      vv?.removeEventListener("resize", onResize);
      vv?.removeEventListener("scroll", onResize);
    };
  }, [open, placePanel, pos]);

  const onPointerDown = (e: React.PointerEvent<HTMLButtonElement>) => {
    if (e.button !== 0 && e.pointerType === "mouse") return;
    dragRef.current = {
      id: e.pointerId, startX: e.clientX, startY: e.clientY,
      fromX: posRef.current.x, fromY: posRef.current.y,
      moved: false, x: posRef.current.x, y: posRef.current.y,
      // Cache the visual rect once: reading visualViewport on every
      // pointermove forces style/layout work mid-drag (10fps feel).
      view: viewRect(),
    };
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch { /* noop */ }
  };
  const onPointerMove = (e: React.PointerEvent<HTMLButtonElement>) => {
    const d = dragRef.current;
    if (!d || e.pointerId !== d.id) return;
    /* Latest coalesced point only: high-rate touch/pen delivers
       several moves per frame; processing each one (or waiting a
       rAF) is what made the logo trail the finger at ~10fps. */
    const coalesced = e.nativeEvent.getCoalescedEvents?.();
    const point = coalesced && coalesced.length
      ? coalesced[coalesced.length - 1]
      : e;
    const dx = point.clientX - d.startX;
    const dy = point.clientY - d.startY;
    if (!d.moved && !isFabDrag(dx, dy)) return;
    if (!d.moved) {
      d.moved = true;
      fabRef.current?.classList.remove("snapping");
      fabRef.current?.classList.add("dragging");
    }
    const v = d.view;
    const c = clampFabPos(d.fromX + dx, d.fromY + dy, v.w, v.h, FAB_SIZE, FAB_MARGIN, v);
    d.x = c.x;
    d.y = c.y;
    /* Direct compositor transform write, no React state, no rAF
       hop: the browser paints the latest position next frame.
       .dragging strips shadow/transition/wave paint meanwhile. */
    if (fabRef.current)
      fabRef.current.style.transform = `translate3d(${c.x}px, ${c.y}px, 0)`;
  };
  const endDrag = (e: React.PointerEvent<HTMLButtonElement>) => {
    const d = dragRef.current;
    if (!d || e.pointerId !== d.id) return;
    dragRef.current = null;
    fabRef.current?.classList.remove("dragging");
    if (!d.moved) return; // plain click: onClick toggles
    suppressClickUntil.current = Date.now() + 350;
    const v = viewRect();
    const next = snapDock(d.x, d.y, v.w, v.h, FAB_SIZE, FAB_MARGIN, v);
    setDock(next);
    saveDock(next);
    setSnapping(true);
    placeFromDock(next);
    window.setTimeout(() => setSnapping(false), 320);
  };

  const submit = () => {
    const text = draft.trim();
    if (!text) return;
    setDraft("");
    onOpenChange(false);
    onAsk(text);
  };

  const wakeClass = wakeOn ? ` wake-${wakeState}` : "";

  return (
    <>
      <button
        ref={fabRef}
        type="button"
        className={`atlas-fab${wakeClass}${snapping ? " snapping" : ""}`}
        style={{ transform: `translate3d(${pos.x}px, ${pos.y}px, 0)` }}
        aria-label={
          open
            ? "Close Atlas Operator"
            : `Open Atlas Operator${wakeState === "capturing" ? " — listening for your command" : wakeState === "listening" ? " — wake word on, say Atlas then a command" : ""}. Drag to move.`
        }
        aria-expanded={open}
        title="Atlas Operator — ask, delegate, check what's blocked. Drag to move."
        onPointerDown={onPointerDown}
        onPointerMove={onPointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onClick={() => {
          if (Date.now() < suppressClickUntil.current) return;
          onOpenChange(!open);
        }}
        onKeyDown={(e) => {
          const step = e.shiftKey ? 0.25 : 0.1;
          let next: FabDock | null = null;
          if (e.key === "ArrowLeft") next = { ...dockRef.current, edge: "left" };
          else if (e.key === "ArrowRight") next = { ...dockRef.current, edge: "right" };
          else if (e.key === "ArrowUp")
            next = { ...dockRef.current, offset: Math.max(0, dockRef.current.offset - step) };
          else if (e.key === "ArrowDown")
            next = { ...dockRef.current, offset: Math.min(1, dockRef.current.offset + step) };
          if (next) {
            e.preventDefault();
            setDock(next);
            saveDock(next);
            setSnapping(true);
            placeFromDock(next);
            window.setTimeout(() => setSnapping(false), 320);
          }
        }}
        onContextMenu={(e) => e.preventDefault()}
      >
        {/* Waves only while capturing a wake command or speaking
            the reply. Silent wake listening = plain logo, no
            spinner/ring/dot (Dominic dogfood). */}
        <span className="atlas-fab-wave" aria-hidden="true" />
        <span className="atlas-fab-wave atlas-fab-wave-2" aria-hidden="true" />
        <img src={atlasLogo} srcSet={atlasLogoSrcSet} sizes="96px" alt="" aria-hidden="true" draggable={false} />
      </button>

      {open && (
        <aside
          ref={panelRef}
          className="atlas-overlay"
          aria-label="Atlas Operator overlay"
          style={panelPos
            ? { left: panelPos.x, top: panelPos.y }
            : { left: FAB_MARGIN, top: FAB_MARGIN, visibility: "hidden" }}
        >
          <header className="atlas-overlay-head">
            <img src={atlasLogo} srcSet={atlasLogoSrcSet} sizes="96px" alt="" aria-hidden="true" draggable={false} />
            <div className="atlas-overlay-titles">
              <h3>Atlas Operator</h3>
              <p>Ask, delegate, or check what's blocked</p>
            </div>
            <button
              type="button"
              className="chat-hbtn chat-hbtn-ic atlas-icon-btn"
              aria-label="Close Atlas Operator overlay"
              onClick={() => onOpenChange(false)}
            >
              <X size={16} strokeWidth={1.75} aria-hidden="true" />
            </button>
          </header>
          <BrainPill lane="voice" onClick={() => { onOpenChange(false); onOpenPanel("settings"); }} />
          <div className="atlas-overlay-wake">
            <span className={`atlas-wake-dot${wakeClass}`} aria-hidden="true" />
            <p role="status">{WAKE_COPY[wakeOn ? wakeState : "off"]}</p>
            <button
              type="button"
              className="atlas-wake-toggle"
              aria-pressed={wakeOn}
              aria-label={wakeOn ? "Turn wake word off" : "Turn wake word on"}
              onClick={() => onWakeToggle(!wakeOn)}
            >
              {wakeOn
                ? <Mic size={15} strokeWidth={1.75} aria-hidden="true" />
                : <MicOff size={15} strokeWidth={1.75} aria-hidden="true" />}
              {wakeOn ? "On" : "Off"}
            </button>
          </div>
          <div className="atlas-overlay-quick">
            {QUICK.map((q) => (
              <button
                key={q}
                type="button"
                onClick={() => {
                  if (q.endsWith(": ")) {
                    setDraft(q);
                    inputRef.current?.focus({ preventScroll: true });
                  } else {
                    onOpenChange(false);
                    onAsk(q);
                  }
                }}
              >
                {q.trim()}
              </button>
            ))}
          </div>
          <div className="atlas-overlay-links">
            <button type="button" className="chat-link atlas-talk-link" data-atlas-call onClick={() => { onOpenChange(false); onTalk(); }}>
              <Phone size={14} strokeWidth={1.75} aria-hidden="true" /> Talk to Atlas
            </button>
            <button type="button" className="chat-link" onClick={() => { onOpenChange(false); onOpenPanel("board"); }}>
              Delegation board
            </button>
            <button type="button" className="chat-link" onClick={() => { onOpenChange(false); onOpenPanel("memory"); }}>
              Memory
            </button>
            <button type="button" className="chat-link" onClick={() => { onOpenChange(false); onOpenPanel("settings"); }}>
              Brain &amp; caps
            </button>
          </div>
          <form
            className="atlas-overlay-ask"
            onSubmit={(e) => {
              e.preventDefault();
              submit();
            }}
          >
            <label className="sr-only" htmlFor="atlas-overlay-input">Ask Atlas</label>
            <input
              id="atlas-overlay-input"
              ref={inputRef}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              placeholder="Ask Atlas…"
            />
            <button
              type="submit"
              className="chat-send atlas-icon-btn"
              disabled={!draft.trim()}
              aria-label="Ask Atlas"
            >
              <ArrowUp size={16} strokeWidth={2} aria-hidden="true" />
            </button>
          </form>
        </aside>
      )}
    </>
  );
}
