import { lazy, Suspense, useCallback, useEffect, useRef, useState } from "react";
import { api } from "./lib/api";
import Sidebar, { sectionForPage } from "./components/Sidebar";
import PhoneNav from "./components/PhoneNav";
import TopBar from "./components/TopBar";
import Palette from "./components/Palette";
import PaneBoundary from "./components/PaneBoundary";
import Overview from "./pages/Overview";
import Keypool from "./pages/Keypool";
import Models from "./pages/Models";
import Live from "./pages/Live";
import Analytics from "./pages/Analytics";
import Config from "./pages/Config";
import Appearance from "./pages/Appearance";
import System from "./pages/System";
import Logs from "./pages/Logs";
import Security from "./pages/Security";
import Setup from "./pages/Setup";
import Login from "./pages/Login";
import Harnesses from "./pages/Harnesses";
import Git from "./pages/Git";
/* Chat (xterm + markdown) is the heavy chunk: load it on first visit. */
const Chat = lazy(() => import("./pages/chat/Chat"));
/* Onboarding (logos + its own stylesheet) loads only when it shows:
   first launch, or a re-run from Proxy settings. */
const Onboarding = lazy(() => import("./onboarding/Onboarding"));
/* Docs is a big static text page: load it on first visit too. */
const DocsPage = lazy(() => import("./pages/DocsPage"));
import {
  fetchOnboarding,
  localCompleted,
  localSelections,
  markLocalComplete,
  postComplete,
  type OnboardingSelections,
} from "./onboarding/api";
import { ToastProvider } from "./components/Toast";
import { ActiveCtx, usePageAwake } from "./lib/usePolling";
import { useWorkspace } from "./lib/workspace";

type Phase = "loading" | "setup" | "login" | "app";

function Page({ page, go, user }: { page: string; go: (p: string) => void; user: string }) {
  switch (page) {
    case "overview":
      return <Overview go={go} />;
    case "keypool":
      return <Keypool go={go} />;
    case "models":
      return <Models />;
    case "harnesses":
      return <Harnesses />;
    case "live":
      return <Live go={go} />;
    case "analytics":
      return <Analytics go={go} />;
    case "config":
      return <Config />;
    case "appearance":
      return <Appearance />;
    case "system":
      return <System />;
    case "logs":
      return <Logs go={go} />;
    case "security":
      return <Security />;
    case "git":
      return <Git />;
    case "docs":
      return (
        <Suspense
          fallback={
            <div className="skeleton" style={{ height: 420 }} aria-busy="true" />
          }
        >
          <DocsPage go={go} />
        </Suspense>
      );
    case "chat":
      return (
        <Suspense
          fallback={
            <div className="skeleton" style={{ height: 420 }} aria-busy="true" />
          }
        >
          <Chat go={go} user={user} />
        </Suspense>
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
  /* First-launch onboarding gate. Decided during boot (below) before the
     app phase renders, so the dashboard never flashes underneath it. */
  const [onboarding, setOnboarding] = useState(false);
  const [onboardingInitial, setOnboardingInitial] =
    useState<OnboardingSelections | null>(null);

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
        /* Onboarding gate: backend state wins when the endpoint exists;
           otherwise (404/timeout) localStorage decides. A local
           completion the backend doesn't know about is synced up
           silently instead of re-showing the flow. */
        const remote = await fetchOnboarding();
        const local = localSelections();
        const initial: OnboardingSelections = {
          agents: remote.agents.length ? remote.agents : local.agents,
          providers: remote.providers.length
            ? remote.providers
            : local.providers,
        };
        setOnboardingInitial(initial);
        if (remote.completed === true) {
          markLocalComplete(initial);
          setOnboarding(false);
        } else if (localCompleted()) {
          if (remote.completed === false) postComplete(initial, false);
          setOnboarding(false);
        } else setOnboarding(true);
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

  /* Settings re-run: Proxy settings dispatches this; the overlay covers
     the app and Launch/Skip return to Overview like first launch. */
  useEffect(() => {
    const onRerun = () => setOnboarding(true);
    window.addEventListener("atlas:rerun-onboarding", onRerun);
    return () => window.removeEventListener("atlas:rerun-onboarding", onRerun);
  }, []);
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
        <div className="skeleton" style={{ width: 360, height: 240 }} />
      </div>
    );
  if (phase === "setup") return <Setup onDone={boot} />;
  if (phase === "login") return <Login onDone={boot} />;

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
      <Palette open={palette} onClose={() => setPalette(false)} onGo={go} />
      {onboarding && (
        <Suspense
          fallback={
            <div className="auth-wrap" aria-busy="true">
              <div className="skeleton" style={{ width: 360, height: 240 }} />
            </div>
          }
        >
          <Onboarding
            initial={onboardingInitial}
            onDone={(page) => {
              setOnboarding(false);
              go(page);
            }}
          />
        </Suspense>
      )}
    </ToastProvider>
  );
}
