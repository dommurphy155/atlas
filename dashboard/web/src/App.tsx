import { lazy, Suspense, useCallback, useEffect, useState } from "react";
import { api } from "./lib/api";
import Sidebar, { NAV } from "./components/Sidebar";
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
/* Chat (xterm + markdown) is the heavy chunk: load it on first visit. */
const Chat = lazy(() => import("./pages/chat/Chat"));
import { ToastProvider } from "./components/Toast";
import { ActiveCtx, usePageAwake } from "./lib/usePolling";
import { useWorkspace } from "./lib/workspace";

type Phase = "loading" | "setup" | "login" | "app";

function Page({ page, go }: { page: string; go: (p: string) => void }) {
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
    case "chat":
      return (
        <Suspense
          fallback={
            <div className="skeleton" style={{ height: 420 }} aria-busy="true" />
          }
        >
          <Chat go={go} />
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
  const ws = useWorkspace();

  usePageAwake();

  async function boot() {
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
  }
  useEffect(() => {
    boot();
  }, []);

  const go = useCallback((p: string) => ws.open(p), [ws.open]);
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
            <Page page={pageId} go={go} />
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
        <div className="main">
          <TopBar
            page={ws.page}
            onMenu={() => setSidebarOpen(true)}
            onPalette={() => setPalette(true)}
          />
          <div className="content">{ws.visited.map(pane)}</div>
        </div>
      </div>
      <Palette open={palette} onClose={() => setPalette(false)} onGo={go} />
    </ToastProvider>
  );
}
