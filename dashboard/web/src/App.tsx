import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api } from "./lib/api";
import { safeLazy } from "./lib/chunkReload";
import atlasLogo from "./assets/atlas-logo.png";
import Sidebar, { sectionForPage } from "./components/Sidebar";
import PhoneNav from "./components/PhoneNav";
import TopBar from "./components/TopBar";
import PaneBoundary from "./components/PaneBoundary";
import Overview from "./pages/Overview";
/* Every non-landing page is its own chunk, loaded on first visit.
   Overview stays eager: it is the landing page. */
const Keypool = safeLazy(() => import("./pages/Keypool"));
const Models = safeLazy(() => import("./pages/Models"));
const Live = safeLazy(() => import("./pages/Live"));
const Analytics = safeLazy(() => import("./pages/Analytics"));
const Config = safeLazy(() => import("./pages/Config"));
const Appearance = safeLazy(() => import("./pages/Appearance"));
const System = safeLazy(() => import("./pages/System"));
const Logs = safeLazy(() => import("./pages/Logs"));
const Security = safeLazy(() => import("./pages/Security"));
const Setup = safeLazy(() => import("./pages/Setup"));
const Login = safeLazy(() => import("./pages/Login"));
const Harnesses = safeLazy(() => import("./pages/Harnesses"));
const Git = safeLazy(() => import("./pages/Git"));
/* Chat (xterm + markdown) is the heavy chunk: load it on first visit. */
const Chat = safeLazy(() => import("./pages/chat/Chat"));
/* Docs is a big static text page: load it on first visit too. */
const DocsPage = safeLazy(() => import("./pages/DocsPage"));
const Palette = safeLazy(() => import("./components/Palette"));

function Lazy({ children }: { children: React.ReactNode }) {
  return (
    <Suspense
      fallback={<div className="skeleton" style={{ height: 420 }} aria-busy="true" />}
    >
      {children}
    </Suspense>
  );
}
import { ToastProvider } from "./components/Toast";
import FloatingOverlay from "./pages/chat/atlas/FloatingOverlay";
import { setWakeEnabled, useWakeWord, wakeEnabled } from "./pages/chat/atlas/wake";
import type { OperatorView } from "./pages/chat/atlas/OperatorPanel";
import type { Session } from "./pages/chat/types";
const OperatorPanel = safeLazy(() => import("./pages/chat/atlas/OperatorPanel"));
import { ActiveCtx, usePageAwake } from "./lib/usePolling";
import { useWorkspace } from "./lib/workspace";

type Phase = "loading" | "setup" | "login" | "app";

function Page({ page, go, user }: { page: string; go: (p: string) => void; user: string }) {
  switch (page) {
    case "overview":
      return <Overview go={go} />;
    case "keypool":
      return <Lazy><Keypool go={go} /></Lazy>;
    case "models":
      return <Lazy><Models /></Lazy>;
    case "harnesses":
      return <Lazy><Harnesses /></Lazy>;
    case "live":
      return <Lazy><Live go={go} /></Lazy>;
    case "analytics":
      return <Lazy><Analytics go={go} /></Lazy>;
    case "config":
      return <Lazy><Config /></Lazy>;
    case "appearance":
      return <Lazy><Appearance /></Lazy>;
    case "system":
      return <Lazy><System /></Lazy>;
    case "logs":
      return <Lazy><Logs go={go} /></Lazy>;
    case "security":
      return <Lazy><Security /></Lazy>;
    case "git":
      return <Lazy><Git /></Lazy>;
    case "docs":
      return (
        <Lazy><DocsPage go={go} /></Lazy>
      );
    case "chat":
      return (
        <Lazy><Chat go={go} user={user} /></Lazy>
      );
    default:
      return null;
  }
}

export default function App() {
  const [phase, setPhase] = useState<Phase>("loading");
  const [user, setUser] = useState("admin");
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [palette, setPalette] = useState(false);
  /* Phone bottom nav needs to know Chat vs Multi-Chat; Chat owns the
     state and broadcasts changes, PhoneNav requests switches. */
  const [multi, setMulti] = useState(() => {
    try {
      return localStorage.getItem("atlas.chat.multi") === "1";
    } catch {
      return false;
    }
  });
  const ws = useWorkspace();
  /* Atlas Operator chrome is dashboard-wide: floating logo, wake word
     (default on, arms until first gesture) and panel live here, not
     only in Chat. Ask/talk/session-select route into Chat via a
     pending slot + event so they work before Chat has ever mounted. */
  const [overlayOpen, setOverlayOpen] = useState(false);
  const [operatorView, setOperatorView] = useState<OperatorView | null>(null);
  const [wakeOn, setWakeOn] = useState(() => wakeEnabled());
  useEffect(() => {
    const onWake = (e: Event) =>
      setWakeOn(!!(e as Event & { detail?: boolean }).detail);
    const onPanel = (e: Event) => {
      const view = (e as Event & { detail?: OperatorView }).detail;
      if (view) setOperatorView(view);
    };
    window.addEventListener("atlas:wake-changed", onWake);
    window.addEventListener("atlas:operator-open-panel", onPanel);
    return () => {
      window.removeEventListener("atlas:wake-changed", onWake);
      window.removeEventListener("atlas:operator-open-panel", onPanel);
    };
  }, []);
  /* Wake word: saying "Atlas" must NOT open the menu (clicking the
     logo does that) — the logo pulses, the following command is
     captured in place and sent to the Atlas session, reply spoken.
     Chat handles it in its (possibly hidden) pane; only if Chat has
     never mounted do we navigate there so the command can land. */
  const wakeCommand = useCallback((text: string) => {
    try {
      sessionStorage.setItem("atlas.operator.pendingVoiceCommand", text);
    } catch { /* noop */ }
    if (!ws.visited.includes("chat")) ws.open("chat");
    window.dispatchEvent(
      new window.CustomEvent<string>("atlas:operator-voice-command", {
        detail: text,
      }));
  }, [ws]);
  const wakeState = useWakeWord(wakeOn && phase === "app", wakeCommand);

  useEffect(() => {
    const onMulti = (e: Event) =>
      setMulti(!!(e as Event & { detail?: boolean }).detail);
    window.addEventListener("atlas:multi-changed", onMulti);
    return () => window.removeEventListener("atlas:multi-changed", onMulti);
  }, []);

  usePageAwake();

  // Stable identity: Setup/Login poll on [onDone], and a fresh boot
  // closure every App render tore down and recreated Setup's 3s poll
  // interval each time (interval churn / delayed checks).
  const boot = useCallback(async () => {
    try {
      const s = await api.status();
      if (!s.configured) setPhase("setup");
      else if (s.authenticated) {
        setUser((await api.me()).username || "admin");
        setPhase("app");
      } else setPhase("login");
    } catch {
      setPhase("login");
    }
  }, []);
  useEffect(() => {
    void boot();
  }, [boot]);

  const go = useCallback((p: string) => ws.open(p), [ws]);
  const operatorAsk = useCallback((text: string) => {
    try { sessionStorage.setItem("atlas.operator.pendingAsk", text); } catch { /* noop */ }
    go("chat");
    window.dispatchEvent(
      new window.CustomEvent<string>("atlas:operator-ask", { detail: text }));
  }, [go]);
  const operatorTalk = useCallback(() => {
    try { sessionStorage.setItem("atlas.operator.pendingCall", "1"); } catch { /* noop */ }
    go("chat");
    window.dispatchEvent(new Event("atlas:operator-talk"));
  }, [go]);
  const operatorSelect = useCallback((sess: Session) => {
    try {
      sessionStorage.setItem("atlas.operator.pendingSelect", JSON.stringify(sess));
    } catch { /* noop */ }
    go("chat");
    window.dispatchEvent(
      new window.CustomEvent<Session>("atlas:operator-select", { detail: sess }));
  }, [go]);

  /* Hidden panes stay mounted (state survives) but must not be focusable:
     display:none alone still leaves their controls in the tab order in some
     engines and announced under aria-hidden. inert removes them properly. */
  useEffect(() => {
    document
      .querySelectorAll<HTMLElement>(".pane[aria-hidden='true']")
      .forEach((el) => el.setAttribute("inert", ""));
    document
      .querySelectorAll<HTMLElement>(".pane[aria-hidden='false']")
      .forEach((el) => el.removeAttribute("inert"));
  }, [ws.page, ws.visited]);


  /* Keys: Ctrl/Cmd+K toggles the palette - the one global accelerator,
     advertised by the TopBar search trigger. (Workspace tabs and the global
     page-split were removed in the nav consolidation; browser tab cycling
     stays with the browser.) */
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPalette((v) => !v);
      }
    };
    // The terminal swallows Ctrl+K before it reaches window; it
    // re-issues it as this event so the palette is an escape hatch.
    const onOpen = () => setPalette(true);
    window.addEventListener("keydown", onKey);
    window.addEventListener("atlas:open-palette", onOpen);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("atlas:open-palette", onOpen);
    };
  }, []);

  /* Page titles + focus that never drops to <body> on transitions.
     If navigation left focus nowhere (or inside the now-hidden pane),
     land on the main landmark — or the composer in Chat. A click in
     the sidebar keeps its focus; we only rescue lost focus. */
  const firstPage = useRef(true);
  useEffect(() => {
    if (phase !== "app") return;
    const section = sectionForPage(ws.page);
    document.title =
      section.label === "Chat" ? "Chat · Atlas" : `${section.label} · Atlas`;
    if (firstPage.current) {
      firstPage.current = false;
      return;
    }
    const t = setTimeout(() => {
      const ae = document.activeElement as HTMLElement | null;
      const lost =
        !ae || ae === document.body ||
        !!ae.closest(".pane[aria-hidden='true']");
      if (!lost) return;
      if (ws.page === "chat")
        window.dispatchEvent(new Event("atlas:focus-composer"));
      else document.getElementById("main-content")?.focus();
    }, 30);
    return () => clearTimeout(t);
  }, [ws.page, phase]);

  /* Mobile drawer: Escape closes and returns focus to the menu button. */
  useEffect(() => {
    if (!sidebarOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setSidebarOpen(false);
        document.querySelector<HTMLElement>(".mobile-menu")?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [sidebarOpen]);

  if (phase === "loading")
    return (
      <div className="auth-wrap">
        <img className="boot-logo" src={atlasLogo} alt="Atlas" />
      </div>
    );
  if (phase === "setup") return <Lazy><Setup onDone={boot} /></Lazy>;
  if (phase === "login") return <Lazy><Login onDone={boot} /></Lazy>;

  /* Visited pages stay mounted (state survives); only the current page is
     visible/focusable. Hidden panes are inert + aria-hidden. */
  const pane = (pageId: string) => {
    const visible = pageId === ws.page;
    return (
      <section
        className="pane"
        key={pageId}
        id={`pane-${pageId}`}
        aria-label={sectionForPage(pageId).label}
        aria-hidden={!visible}
        style={visible ? undefined : { display: "none" }}
      >
        <PaneBoundary>
          <ActiveCtx.Provider value={visible}>
            <Page page={pageId} go={go} user={user} />
          </ActiveCtx.Provider>
        </PaneBoundary>
      </section>
    );
  };

  return (
    <ToastProvider>
      <a
        className="skip-link"
        href="#main-content"
        onClick={(e) => {
          e.preventDefault();
          if (ws.page === "chat")
            window.dispatchEvent(new Event("atlas:focus-composer"));
          else document.getElementById("main-content")?.focus();
        }}
      >
        Skip to main content
      </a>
      <div className="app-shell">
        {sidebarOpen && (
          <div className="scrim" onClick={() => setSidebarOpen(false)} />
        )}
        <Sidebar
          page={ws.page}
          setPage={(p) => {
            go(p);
            setSidebarOpen(false);
          }}
          user={user}
          open={sidebarOpen}
        />
        <main id="main-content" tabIndex={-1} className={ws.page === "chat" ? "main main-chat" : "main"}>
          <TopBar
            page={ws.page}
            onMenu={() => setSidebarOpen(true)}
            onPalette={() => setPalette(true)}
          />
          <div className={ws.page === "chat" ? "content content-chat" : "content"}>
            {/* Single header system: TopBar breadcrumb + the page's own
                PageHead. The old destination-title band repeated both
                (double headers on every grouped page). */}
            {ws.visited.map(pane)}
          </div>
        </main>
      </div>
      <FloatingOverlay
        open={overlayOpen}
        onOpenChange={setOverlayOpen}
        onAsk={operatorAsk}
        onTalk={operatorTalk}
        onOpenPanel={(view) => setOperatorView(view)}
        wakeOn={wakeOn}
        wakeState={wakeState}
        onWakeToggle={setWakeEnabled}
      />
      {operatorView && (
        <Suspense fallback={null}>
          <OperatorPanel
            view={operatorView}
            onView={setOperatorView}
            onClose={() => setOperatorView(null)}
            onSelectSession={(sess) => {
              setOperatorView(null);
              operatorSelect(sess);
            }}
          />
        </Suspense>
      )}
      <PhoneNav
        page={ws.page}
        multi={multi}
        go={go}
        onPalette={() => setPalette(true)}
        onMulti={(v) => {
          setMulti(v);
          try {
            localStorage.setItem("atlas.chat.multi", v ? "1" : "0");
          } catch {
            /* best-effort */
          }
          window.dispatchEvent(
            new window.CustomEvent<boolean>("atlas:set-multi", { detail: v }),
          );
          go("chat");
        }}
      />
      {palette && (<Lazy><Palette open={palette} onClose={() => setPalette(false)} onGo={go} /></Lazy>)}
    </ToastProvider>
  );
}
