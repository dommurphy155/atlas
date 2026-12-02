import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./lib/api";
import Sidebar, { NAV } from "./components/Sidebar";
import TopBar from "./components/TopBar";
import TabBar from "./components/TabBar";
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
import Chat from "./pages/chat/Chat";
import { ToastProvider } from "./components/Toast";
import { ActiveCtx, usePageAwake } from "./lib/usePolling";
import { Tab, useWorkspace } from "./lib/workspace";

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
      return <Chat go={go} />;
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
  const splitRef = useRef<HTMLDivElement>(null);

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

  /* Keys: Ctrl/Cmd+K the palette, Ctrl+Shift+Enter the split, Ctrl+Tab the
     next tab. Bound once — the workspace setters are stable. */
  const { setSplit, cycle } = ws;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const mod = e.ctrlKey || e.metaKey;
      if (!mod) return;
      if (e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPalette((v) => !v);
      } else if (e.key === "Enter" && e.shiftKey) {
        e.preventDefault();
        setSplit(true);
      } else if (e.key === "Tab") {
        e.preventDefault();
        cycle(e.shiftKey ? -1 : 1);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [setSplit, cycle]);

  /* Drag the divider to give either pane more room. */
  const setRatio = ws.setRatio;
  const splitOn = ws.split.on;
  useEffect(() => {
    const el = splitRef.current;
    if (!el || !splitOn) return;
    let dragging = false;
    const move = (e: MouseEvent) => {
      if (!dragging) return;
      const r = el.getBoundingClientRect();
      setRatio((e.clientX - r.left) / r.width);
    };
    const up = () => {
      dragging = false;
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
    const down = (evt: Event) => {
      const e = evt as MouseEvent;
      dragging = true;
      document.body.style.cursor = "col-resize";
      document.body.style.userSelect = "none";
      e.preventDefault();
    };
    const bar = el.querySelector(".split-bar");
    bar?.addEventListener("mousedown", down);
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
    return () => {
      bar?.removeEventListener("mousedown", down);
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", up);
    };
  }, [splitOn, setRatio]);

  if (phase === "loading")
    return (
      <div className="auth-wrap">
        <div className="skeleton" style={{ width: 360, height: 240 }} />
      </div>
    );
  if (phase === "setup") return <Setup onDone={boot} />;
  if (phase === "login") return <Login onDone={boot} />;

  /* One flat list of panes, always in the same order and keyed by tab id, so a
     tab keeps its state whether it is on screen, in the other pane, or hidden.
     The split is pure CSS: the panes are placed into grid columns, the bar into
     the middle one, and every other tab is display:none but still mounted. */
  const left = ws.tabs.find((t) => t.id === ws.active);
  const right = splitOn ? ws.tabs.find((t) => t.id === ws.split.second) : undefined;

  const pane = (tab: Tab) => {
    const isLeft = tab.id === left?.id;
    const isRight = !!right && tab.id === right.id;
    const visible = isLeft || isRight;
    const style: React.CSSProperties = splitOn
      ? visible
        ? { gridColumn: isLeft ? 1 : 3, gridRow: 1 }
        : { display: "none" }
      : visible
        ? {}
        : { display: "none" };
    return (
      <div className="pane" key={tab.id} style={style} aria-hidden={!visible}>
        <PaneBoundary>
          <ActiveCtx.Provider value={visible}>
            <Page page={tab.page} go={go} />
          </ActiveCtx.Provider>
        </PaneBoundary>
      </div>
    );
  };

  return (
    <ToastProvider>
      <div className="app-shell">
        {sidebarOpen && (
          <div className="scrim" onClick={() => setSidebarOpen(false)} />
        )}
        <Sidebar page={left?.page || ""} setPage={go} user={user} open={sidebarOpen} />
        <div className="main">
          <TopBar page={left?.page || ""} onMenu={() => setSidebarOpen(true)} />
          <TabBar
            tabs={ws.tabs}
            active={ws.active}
            onFocus={ws.focus}
            onClose={ws.close}
            onSplit={() => setSplit(!splitOn)}
            splitOn={splitOn}
            onOpen={() => setPalette(true)}
          />
          <div
            className={splitOn ? "split" : "content"}
            ref={splitRef}
            style={
              splitOn
                ? { gridTemplateColumns: `${ws.split.ratio}fr 4px ${1 - ws.split.ratio}fr` }
                : undefined
            }
          >
            {ws.tabs.map(pane)}
            {splitOn && (
              <div
                className="split-bar"
                role="separator"
                aria-orientation="vertical"
                style={{ gridColumn: 2, gridRow: 1 }}
              />
            )}
          </div>
        </div>
      </div>
      <Palette open={palette} onClose={() => setPalette(false)} onGo={go} />
    </ToastProvider>
  );
}
