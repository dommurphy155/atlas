import { Suspense, lazy, useCallback, useEffect, useRef, useState } from "react";
import { usePolling } from "../lib/usePolling";
import { api, errorMessage, type HarnessesResult } from "../lib/api";
import {
  Card,
  PageHead,
  Badge,
  Empty,
  Modal,
} from "../components/ui";
import { useToast } from "../components/Toast";
import ProxyAction from "../components/ProxyAction";
import AgentIcon from "./chat/AgentIcon";
import { useChatSocket, type Frame } from "./chat/useChatSocket";

// xterm only loads when a login terminal is actually opened.
const TerminalPane = lazy(() => import("./chat/TerminalPane"));

type Routing = {
  points_at_proxy: boolean;
  endpoint: string;
  expected: string;
  warnings: string[];
  exists: boolean;
  path?: string;
  provider?: string;
  auth?: string;
  model?: string;
  error?: string;
};

type H = {
  name: string;
  display: string;
  verify_cmd: string;
  installed: boolean;
  configured: boolean;
  active: boolean;
  detected: string;
  config_path: string;
  detail: string;
  error: string;
  binary: string;
  runnable: boolean;
  routing?: Routing;
  native_login?: {
    agent: string; provider: string; connected: boolean;
    installed: boolean; binary: string;
  };
  verify_hint?: string;
  verify_detail?: string;
};

type Plan = {
  ok: boolean;
  installed: boolean;
  detected: string;
  changes: { path: string; action: string }[];
  summary: string[];
  verify_hint?: string;
  already?: boolean;
  error?: string;
};

export type InstallState = {
  running: boolean;
  harness: string;
  log: string;
  ok: boolean | null;
  started: number;
  finished: number;
};

export default function Harnesses() {
  const [d, setD] = useState<HarnessesResult | null>(null);
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [detecting, setDetecting] = useState(true);
  const [plan, setPlan] = useState<{ name: string; data: Plan } | null>(null);
  const [apply, setApply] = useState<{ name: string; display: string } | null>(null);
  const [install, setInstall] = useState<InstallState | null>(null);
  // Per-harness Test results from THIS page session. Testing one
  // harness must not badge all three verified (the old flow deep-
  // reloaded every adapter after a single Test — swarm4).
  const [tested, setTested] = useState<Record<string, { ok: boolean; message: string }>>({});
  const [login, setLogin] = useState<{
    agent: string; display: string; provider: string; tid: string;
  } | null>(null);
  const toast = useToast();

  async function load(deep = false) {
    setDetecting(true);
    try {
      const r = await api.harnesses(deep);
      setD(r);
      if (deep) {
        // "Run tests" really did verify every row: record each result.
        const all: Record<string, { ok: boolean; message: string }> = {};
        for (const h of r.harnesses || [])
          all[h.name] = { ok: !!h.active, message: h.active ? "verified" : "not verified — see row detail" };
        setTested(all);
      }
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    } finally {
      setDetecting(false);
    }
  }

  useEffect(() => {
    load();
  }, []);

  // Poll only while an install is in flight — the transcript streams into
  // install_state, so the page shows real progress instead of a spinner.
  // Guarded by pane visibility + document state via usePolling semantics:
  // a hidden pane must not hammer the endpoint or stack overlapping calls.
  const installRunning = !!install?.running;
  const tickRef = useRef<() => Promise<void>>(async () => {});
  tickRef.current = async () => {
    try {
      const s = await api.installState();
      setInstall(s);
      if (!s.running) {
        toast(s.ok ? "Harness configured" : "Install failed — see log", s.ok ? "ok" : "bad");
        void load();
      }
    } catch {
      /* keep polling */
    }
  };
  usePolling(async () => {
    if (installRunning) await tickRef.current();
  }, installRunning ? 1500 : 0);

  async function showPlan(name: string) {
    setBusy(true);
    try {
      const p = await api.harnessPlan(name);
      setPlan({ name, data: p });
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  async function runApply() {
    if (!apply) return;
    setBusy(true);
    try {
      // No password reauth for agent setup/configure — session is enough.
      const r = await api.harnessApply(apply.name, true);
      setApply(null);
      setInstall(r.state || (await api.installState()));
      toast("Started — watch the log below");
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  async function runVerify(name: string) {
    setBusy(true);
    try {
      const r = await api.harnessVerify(name);
      setTested((prev) => ({ ...prev, [name]: { ok: !!r.ok, message: r.message } }));
      toast(r.ok ? `Verified: ${r.message}` : r.message, r.ok ? "ok" : "bad");
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  async function startNativeLogin(h: H) {
    if (!h.native_login) return;
    setBusy(true);
    try {
      const r = await api.nativeLoginStart(h.name);
      try { sessionStorage.setItem("atlas.term-autofocus", r.tid); } catch { /* best-effort */ }
      setLogin({ agent: h.name, display: h.display,
                 provider: r.provider, tid: r.tid });
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && !d)
    return (
      <>
        <PageHead title="Agent setup" sub="detecting your coding agents and whether they route through Atlas" />
        <Card>
          <Empty>Could not detect harnesses: {err}</Empty>
          <div className="row" style={{ marginTop: 12, justifyContent: "center" }}>
            <button className="btn" disabled={detecting} onClick={() => load()}>
              {detecting ? "Detecting…" : "Retry detection"}
            </button>
          </div>
        </Card>
      </>
    );
  // P0-4: never a blank panel. Labelled skeleton with a card per
  // expected harness while detection runs; real rows replace them.
  if (!d)
    return (
      <>
        <PageHead title="Agent setup" sub="detecting harnesses…" />
        <div role="status" aria-label="Detecting harnesses">
          <div className="hint" style={{ marginBottom: 10 }}>
            Detecting harnesses — checking Claude Code, Codex, Hermes, OpenCode and Pi for install, config path and Atlas routing…
          </div>
          <div className="grid grid-2" aria-hidden="true">
            {["Claude Code", "Codex", "Hermes", "OpenCode", "Pi"].map((name) => (
              <Card key={name} title={name} sub="detecting…">
                <div className="skeleton" style={{ height: 54 }} />
                <div className="hint" style={{ marginTop: 8 }}>installed? · config path · wired to Atlas? · model</div>
              </Card>
            ))}
          </div>
        </div>
      </>
    );

  const items: H[] = d.harnesses || [];
  const s = d.summary || {};
  const proxyOk = d.proxy?.reachable;

  // The next action depends on measured state, not on a hardcoded assumption:
  // missing → Install & configure; present but not routing → Configure;
  // routing correctly → Test.
  const nextAction = (h: H) =>
    !h.installed ? "Install & configure" : !h.configured ? "Configure" : "Test";


  // Accent budget: exactly ONE solid-amber action per view (the first
  // harness that still needs configuring); the rest stay quiet outlines.
  const primaryHarness =
    items.find((h) => h.installed && !h.configured)?.name ||
    items.find((h) => !h.installed)?.name ||
    "";

  return (
    <>
      <PageHead
        title="Agent setup"
        sub={`${s.configured ?? 0} of ${s.total ?? 0} integrations configured for Atlas${proxyOk ? "" : " · proxy stopped — no traffic is flowing yet"}`}
        actions={
          <>
            <button className="btn" disabled={busy || detecting} onClick={() => load(true)}>
              {detecting ? "Detecting…" : "Run tests"}
            </button>
            <button className="btn" disabled={busy} onClick={() => showPlan(items[0]?.name)}>
              Inspect first
            </button>
          </>
        }
      />

      <StatusBarLine ok={proxyOk} running={!!d.proxy?.running} onDone={() => void load()} />

      <Card
        title="Your coding agents"
        sub="each row is the real detected state — nothing here is assumed"
        style={{ marginBottom: 12 }}
      >
        {items.length ? (
          <div className="table-wrap">
            <table className="table harness-table">
              <thead>
                <tr>
                  <th>Harness</th>
                  <th>State</th>
                  <th>Detected</th>
                  <th>Configuration</th>
                  <th className="num">Actions</th>
                </tr>
              </thead>
              <tbody>
                {items.map((h) => (
                  <tr key={h.name} className="harness-row">
                    <td>
                      <div style={{ fontWeight: 600, display: "flex", alignItems: "center", gap: 8 }}><AgentIcon agent={h.name} size={18} />{h.display}</div>
                      <div className="mono" style={{ fontSize: 11.5, color: "var(--text-3)" }}>
                        {h.name}
                      </div>
                    </td>
                    <td>
                      <div className="row" style={{ gap: 4 }}>
                        <Badge tone={h.installed ? "ok" : "bad"}>
                          {h.installed ? "installed" : "missing"}
                        </Badge>
                        {h.installed && (
                          <Badge tone={h.configured ? "ok" : "warn"}>
                            {h.configured ? "configured" : "not configured"}
                          </Badge>
                        )}
                        {tested[h.name] && (
                          <Badge tone={tested[h.name].ok ? "ok" : "bad"}>
                            {tested[h.name].ok ? "verified" : "test failed"}
                          </Badge>
                        )}
                        {h.native_login && (
                          <Badge tone={h.native_login.connected ? "ok" : "warn"}>
                            {h.native_login.provider}{" "}
                            {h.native_login.connected ? "connected" : "not connected"}
                          </Badge>
                        )}
                      </div>
                      {tested[h.name] && (
                        <div style={{ fontSize: 11.5, marginTop: 4, color: tested[h.name].ok ? "var(--ok)" : "var(--bad)" }}>
                          Test: {tested[h.name].message}
                        </div>
                      )}
                    </td>
                    <td
                      className="mono"
                      style={{ fontSize: 11, color: "var(--text-2)", maxWidth: 260 }}
                    >
                      {h.detected || "—"}
                      {!h.runnable && h.binary && (
                        <div style={{ color: "var(--warn)", marginTop: 2 }}>
                          binary at {h.binary} (not on PATH)
                        </div>
                      )}
                      {h.error && (
                        <div style={{ color: "var(--bad)", marginTop: 2 }}>{h.error}</div>
                      )}
                    </td>
                    <td
                      className="mono"
                      style={{ fontSize: 11.5, color: "var(--text-3)", maxWidth: 220 }}
                    >
                      {h.config_path || "—"}
                      {h.routing?.endpoint ? (
                        <div
                          style={{
                            marginTop: 2,
                            color: h.routing.points_at_proxy
                              ? "var(--ok)"
                              : "var(--bad)",
                          }}
                        >
                          → {h.routing.endpoint}
                        </div>
                      ) : (
                        <div style={{ marginTop: 2 }}>{h.detail}</div>
                      )}
                      {h.routing && (
                        <div style={{ marginTop: 2, color: h.routing.points_at_proxy ? "var(--ok)" : "var(--warn)" }}>
                          {h.routing.points_at_proxy ? "wired to Atlas" : "not wired to Atlas"}
                          {h.routing.model ? ` · model ${h.routing.model}` : ""}
                        </div>
                      )}
                      {h.routing?.warnings?.length ? (
                        <div style={{ marginTop: 2, color: "var(--warn)" }}>
                          {h.routing.warnings.join(" · ")}
                        </div>
                      ) : null}
                    </td>
                    <td className="num">
                      <div className="row harness-actions" style={{ gap: 6, justifyContent: "flex-end" }}>
                        {h.native_login && (
                          <button
                            className="btn btn-sm"
                            disabled={busy || !h.installed || !!login}
                            title={h.installed
                              ? `Sign in to ${h.native_login.provider} for native free models — opens the login in an Atlas terminal`
                              : `Install ${h.display} first`}
                            onClick={() => startNativeLogin(h)}
                          >
                            {h.native_login.connected
                              ? `Reconnect ${h.native_login.provider}`
                              : `Connect ${h.native_login.provider}`}
                          </button>
                        )}
                        <button
                          className="btn btn-sm"
                          disabled={busy}
                          onClick={() => showPlan(h.name)}
                        >
                          Plan
                        </button>
                        <button
                          className={`btn btn-sm ${h.name === primaryHarness ? "btn-primary" : ""}`}
                          disabled={busy || install?.running}
                          onClick={() => {
                            if (h.configured) runVerify(h.name);
                            else {
                              setApply({ name: h.name, display: h.display });
                            }
                          }}
                        >
                          {nextAction(h)}
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty>No harnesses discovered in the codebase.</Empty>
        )}
      </Card>

      {install && (install.running || install.log) && (
        <Card
          title={install.running ? `Configuring ${install.harness}…` : `Last run — ${install.harness}`}
          sub={
            install.running
              ? "installing and editing config; the proxy is never restarted"
              : install.ok
                ? "completed"
                : "failed"
          }
          style={{ marginBottom: 12 }}
        >
          <pre
            className="logview"
            style={{ maxHeight: 220, overflow: "auto", margin: 0 }}
          >
            {install.log || "starting…"}
          </pre>
        </Card>
      )}

      <Card title="How this works" sub="the same path as atlas setup <harness>">
        <div className="hint">
          Each action runs the CLI's own adapter: it detects the harness, plans the
          minimal edit, backs the file up, writes atomically, and rolls back on
          failure. Only the Atlas endpoint and key are touched — every other
          setting in the file is preserved.
        </div>
      </Card>

      {login && (
        <NativeLoginModal
          agent={login.agent}
          display={login.display}
          provider={login.provider}
          tid={login.tid}
          onClose={() => { setLogin(null); void load(); }}
        />
      )}

      {plan && (
        <Modal
          title={`Plan — ${plan.data.detected || plan.name}`}
          onClose={() => setPlan(null)}
          actions={
            <>
              <button className="btn" onClick={() => setPlan(null)}>
                Close
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !plan.data.ok || plan.data.already}
                onClick={() => {
                  const name = plan.name;
                  const display = items.find((i) => i.name === name)?.display || name;
                  setPlan(null);
                  setApply({ name, display });
                }}
              >
                {plan.data.already ? "Already configured" : "Apply"}
              </button>
            </>
          }
        >
          {!plan.data.ok && (
            <div className="form-error">{plan.data.error || plan.data.detected}</div>
          )}
          {plan.data.changes.length > 0 && (
            <table className="table">
              <thead>
                <tr>
                  <th>Action</th>
                  <th>File</th>
                </tr>
              </thead>
              <tbody>
                {plan.data.changes.map((c) => (
                  <tr key={c.path}>
                    <td>
                      <Badge tone={c.action === "create" ? "info" : "warn"}>{c.action}</Badge>
                    </td>
                    <td className="mono" style={{ fontSize: 11 }}>
                      {c.path}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {plan.data.summary.length > 0 && (
            <pre className="logview" style={{ maxHeight: 160, overflow: "auto", marginTop: 10 }}>
              {plan.data.summary.join("\n")}
            </pre>
          )}
        </Modal>
      )}

      {apply && (
        <Modal
          title={`${nextActionLabel(apply.name, items)} ${apply.display}`}
          onClose={() => setApply(null)}
          actions={
            <>
              <button className="btn" onClick={() => setApply(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy}
                onClick={runApply}
              >
                {busy ? "Working…" : "Confirm"}
              </button>
            </>
          }
        >
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            {applyActionCopy(apply.name, items)}
          </p>
        </Modal>
      )}
    </>
  );
}

function nextActionLabel(name: string, items: H[]): string {
  const h = items.find((i) => i.name === name);
  if (!h) return "Configure";
  return !h.installed ? "Install & configure" : !h.configured ? "Configure" : "Test";
}

function applyActionCopy(name: string, items: H[]): string {
  const h = items.find((i) => i.name === name);
  if (!h) return "";
  if (!h.installed)
    return `Installs ${h.display}, then points it at the Atlas proxy. Existing configuration is backed up first.`;
  return `Edits ${h.config_path || "the config file"} to route through Atlas. A timestamped backup is written and the change is rolled back if verification fails.`;
}

function StatusBarLine({
  ok,
  running,
  onDone,
}: {
  ok: boolean;
  running: boolean;
  onDone: () => void;
}) {
  const color = ok ? "var(--ok)" : "var(--bad)";
  return (
    <div className="statusbar" style={{ marginBottom: 12 }}>
      <span className="dot" style={{ background: color }} />
      <span className="status-name">
        {ok
          ? "Atlas is working — harnesses can route through the proxy"
          : running
            ? "Atlas isn't working — the proxy process is running but not answering. You can configure now; traffic fails until it is back."
            : "Atlas isn't working — the proxy is stopped. You can configure now; traffic fails until it is started."}
      </span>
      {!ok && (
        <>
          <span className="grow" />
          <ProxyAction action={running ? "restart" : "start"} onDone={onDone} />
        </>
      )}
    </div>
  );
}
/* Native free-lane sign-in: the agent's own OAuth flow running in an
   Atlas terminal, right here in Agent setup. The agent prints a link
   and/or code; the user completes it in their browser; Atlas polls
   the sign-in state and never sees the credential. */
function NativeLoginModal({
  agent,
  display,
  provider,
  tid,
  onClose,
}: {
  agent: string;
  display: string;
  provider: string;
  tid: string;
  onClose: () => void;
}) {
  const [connected, setConnected] = useState(false);
  const toast = useToast();
  const sinks = useRef<Map<string, (d: string, meta?: { seq?: number; offset?: number; snapshot?: boolean }) => void>>(new Map());
  const onFrame = useCallback((f: Frame) => {
    if (f.t === "terminal_output" && f.tid) {
      sinks.current.get(f.tid)?.(typeof f.data === "string" ? f.data : "", {
        seq: typeof f.seq === "number" ? f.seq : undefined,
        offset: typeof f.offset === "number" ? f.offset : undefined,
        snapshot: f.snapshot === true,
      });
    }
    if (f.t === "terminal_exit" && f.tid) {
      sinks.current.get(f.tid)?.(`\r\n[process exited: ${String(f.code ?? "")}]\r\n`);
    }
  }, []);
  const { send, subscribe, unsubscribe } = useChatSocket(onFrame);
  const registerOutput = useCallback(
    (id: string, fn: (d: string, meta?: { seq?: number; offset?: number; snapshot?: boolean }) => void) => {
      sinks.current.set(id, fn);
      return () => { sinks.current.delete(id); };
    },
    [],
  );

  // Poll sign-in state while the terminal is open; the credential
  // lands in the agent's own auth file when OAuth completes.
  usePolling(async () => {
    if (connected) return;
    try {
      const st = await api.nativeLoginStatus(agent);
      if (st.connected) {
        setConnected(true);
        toast(`${provider} connected — native free models unlocked in ${display}`, "ok");
      }
    } catch { /* keep polling */ }
  }, connected ? 0 : 2000);

  async function close() {
    try { await api.chatDeleteTerminal(tid, ""); } catch { /* already gone */ }
    onClose();
  }

  return (
    <Modal
      wide
      title={`Connect ${provider} — ${display} native free models`}
      onClose={close}
      actions={
        <button className="btn btn-primary" onClick={close}>
          {connected ? "Done" : "Close terminal"}
        </button>
      }
    >
      <p style={{ fontSize: 12.5, color: "var(--text-2)", marginBottom: 10 }}>
        {connected
          ? `${provider} is connected. Pick a native free model in a ${display} chat — Atlas routing for other chats is unchanged.`
          : `Follow the terminal below: open the link it shows (or enter its code) and sign in to ${provider}. ` +
            (agent === "hermes"
              ? "Your Atlas routing config is restored automatically when setup finishes."
              : "Pi's free Flint trains on your data — that warning stays on the model in the picker.")}
      </p>
      <div
        style={{
          display: "flex", flexDirection: "column",
          height: "min(54vh, 500px)", minHeight: 280,
          border: "1px solid var(--border)", borderRadius: "var(--r-2)",
          overflow: "hidden", background: "var(--bg)",
        }}
      >
        <Suspense fallback={<div className="hint" style={{ padding: 16 }}>Loading terminal…</div>}>
          <TerminalPane
            tid={tid}
            send={send}
            subscribe={subscribe}
            unsubscribe={unsubscribe}
            registerOutput={registerOutput}
          />
        </Suspense>
      </div>
      <div className="hint" style={{ marginTop: 8 }}>
        {connected
          ? "Connected ✓"
          : "Waiting for sign-in… this updates itself when it lands."}
      </div>
    </Modal>
  );
}
