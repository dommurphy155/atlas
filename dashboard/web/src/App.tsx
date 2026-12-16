import { lazy, Suspense, useCallback, useEffect, useState } from "react";
import { api } from "./lib/api";
import Sidebar, { destinationForPage } from "./components/Sidebar";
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
import System from "./pages/System";
import Logs from "./pages/Logs";
import Security from "./pages/Security";
import Setup from "./pages/Setup";
import Login from "./pages/Login";
import Harnesses from "./pages/Harnesses";
import Git from "./pages/Git";
/* Chat (xterm + markdown) is the heavy chunk: load it on first visit. */
const Chat = lazy(() => import("./pages/chat/Chat"));
import { ToastProvider } from "./components/Toast";
import { ActiveCtx, usePageAwake } from "./lib/usePolling";
import { useWorkspace } from "./lib/workspace";

type Phase = "loading" | "setup" | "login" | "app";

function Page({ page, go, user }: { page: string; go: (p: string) => void; user: string }) {
  switch (page) {
    case "overview":
      return <Overview go={go} />;
    case "keypool":
      return <Keypool />;
    case "models":
      return <Models />;
    case "harnesses":
      return <Harnesses />;
    case "live":
      return <Live />;
    case "analytics":
      return <Analytics />;
    case "config":
      return <Config />;
    case "system":
      return <System />;
    case "logs":
      return <Logs />;
    case "security":
      return <Security />;
    case "git":
      return <Git />;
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
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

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
        aria-label={pageId}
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
        <div className={ws.page === "chat" ? "main main-chat" : "main"}>
          <TopBar
            page={ws.page}
            onMenu={() => setSidebarOpen(true)}
            onPalette={() => setPalette(true)}
          />
          <div className={ws.page === "chat" ? "content content-chat" : "content"}>
            {/* Grouped destinations (Providers & Routing, System Settings,
                Monitoring) carry their sections as dropdown undertabs in
                the sidebar; the page area just titles the destination. */}
            {destinationForPage(ws.page).sections.length > 1 && (
              <div className="subnav">
                <div className="subnav-title">
                  {destinationForPage(ws.page).label}
                </div>
              </div>
            )}
            {ws.visited.map(pane)}
          </div>
        </div>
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
    </ToastProvider>
  );
}
