import { useEffect, useRef, useState } from "react";
import { api, errorMessage, type BackupItem, type SystemStatus, type Diagnostics, type UpdateInfoResult, type DoctorResult } from "../lib/api";
import { useActive, usePolling } from "../lib/usePolling";
import {
  Card,
  PageHead,
  Badge,
  Empty,
  KV,
  Modal,
  PasswordField,
  LoadError,
  StaleBanner,
  ago,
} from "../components/ui";
import { useToast } from "../components/Toast";

export default function System() {
  const [d, setD] = useState<SystemStatus | null>(null);
  const [diag, setDiag] = useState<Diagnostics | null>(null);
  const [ups, setUps] = useState<UpdateInfoResult | null>(null);
  const [backups, setBackups] = useState<BackupItem[]>([]);
  const [doc, setDoc] = useState<DoctorResult | null>(null);
  const [upd, setUpd] = useState<UpdateInfoResult | null>(null);
  const [err, setErr] = useState("");
  const [diagFailed, setDiagFailed] = useState(false);
  const [modal, setModal] =
    useState<null | { unit: string; action: string } | "backup" | "update" | "port">(null);
  const [pw, setPw] = useState("");
  const [port, setPort] = useState("");
  const [busy, setBusy] = useState(false);
  const toast = useToast();

  async function load() {
    try {
      setD(await api.systemStatus());
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }
  async function loadMore() {
    // CLI-derived surface, independently non-fatal — started in parallel
    // but AWAITED so poll ticks cannot overlap it.
    const updP = api.updateInfo().then(setUpd).catch(() => setUpd(null));
    // Settle independently: Promise.all discarded a good diagnostics
    // result (incl. disk_free_gb) whenever updates/backups failed,
    // leaving "Disk free —" forever next to a healthy proxy.
    const [dg, u, b] = await Promise.allSettled([
      api.diagnostics(),
      api.updates(),
      api.backups(),
    ]);
    if (dg.status === "fulfilled") { setDiag(dg.value); setDiagFailed(false); }
    else setDiagFailed(true);
    if (u.status === "fulfilled") setUps(u.value);
    if (b.status === "fulfilled") setBackups(b.value.backups || []);
    await updP;
  }

  async function runDoctor() {
    setBusy(true);
    try {
      const r = await api.doctor();
      setDoc(r);
      toast(r.ok ? "doctor: all checks passed" : "doctor: issues found", r.ok ? "ok" : "bad");
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }
  // Palette "System — run doctor": Palette stashes the action in
  // sessionStorage and navigates here. Consume it on mount AND on
  // re-activation (visited pages stay mounted while hidden, so mount
  // alone missed every later invocation), plus a live event for the
  // already-on-System case. The flag is cleared before running so it
  // can never fire twice.
  const active = useActive();
  const doctorRef = useRef(runDoctor);
  useEffect(() => { doctorRef.current = runDoctor; });
  useEffect(() => {
    const consume = () => {
      try {
        if (sessionStorage.getItem("atlas.palette-action") !== "doctor") return;
        sessionStorage.removeItem("atlas.palette-action");
      } catch {
        return; /* storage blocked: nothing stashed to consume */
      }
      void doctorRef.current();
    };
    if (active) consume();
    window.addEventListener("atlas-palette-action", consume);
    return () => window.removeEventListener("atlas-palette-action", consume);
  }, [active]);

  usePolling(load, 5000);
  // Diagnostics/updates/backups were loaded once and went stale forever
  // while only /system/status polled. Routed through usePolling so a hidden
  // pane (or backgrounded browser tab) stops the 30s git-fetch cadence.
  // Returns the promise so usePolling's in-flight guard actually waits.
  // (Its immediate first tick also covers mount — no separate effect.)
  usePolling(loadMore, 30000);

  async function run() {
    if (!modal) return;
    setBusy(true);
    try {
      if (modal === "backup") {
        await api.backup(pw);
        toast("Backup written");
      } else if (modal === "update") {
        const r = await api.applyUpdate(pw);
        setDoc({ output: r.output, ok: r.ok, code: r.code });
        toast("Update finished — restart to apply");
      } else if (modal === "port") {
        const r = await api.changePort(Number(port), pw);
        toast(`Port set to ${r.port} — restart the dashboard to apply`);
      } else {
        await api.unitAction(modal.unit, modal.action, pw);
        toast(`${modal.unit} ${modal.action} issued`);
      }
      setModal(null);
      setPw("");
      await load();
      await loadMore();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d)
    return (
      <div role="status" aria-label="Loading services">
        <div className="hint" style={{ marginBottom: 10 }}>Loading services — probing the proxy and its supervisor…</div>
        <div className="skeleton" style={{ height: 420 }} aria-hidden="true" />
      </div>
    );

  const unit = d.proxy_unit || {};
  const dash = d.dashboard_unit || {};
  const proc = d.process || {};
  // Supervisor-aware truth (P0-2): the proxy may run under tmux/direct
  // with the systemd unit inactive — that is not "down". Backend
  // proxy_unit_status() only reports supervisor=systemd when that unit
  // is active, so a non-systemd supervisor means the unit is inactive
  // AND irrelevant. Reachability (health probe) decides health, never
  // the unit state alone.
  const supervisor = unit.supervisor || d.runtime?.mode || "systemd";
  const reachable =
    d.health?.checks?.find((c) => c.name === "proxy reachable")?.ok === true ||
    (!!d.proxy?.status && d.proxy.status !== "unreachable");
  const runtimeRunning = !!d.runtime?.running || unit.active === "active";
  const proxyRunning = reachable || runtimeRunning;
  const proxyValue = reachable
    ? "running"
    : runtimeRunning
      ? "running, not answering"
      : unit.active || "unknown";
  const proxyFoot = reachable
    ? supervisor === "systemd"
      ? "via systemd · reachable"
      : `via ${supervisor} · reachable — systemd unit inactive, not the supervisor here`
    : runtimeRunning
      ? `via ${supervisor} · process up, health probe failing`
      : `via ${supervisor} · not reachable`;
  const healthValue = !reachable
    ? "unknown — proxy unreachable"
    : d.health?.ok
      ? "all checks pass"
      : "check failed";
  const dashSupervisor = dash.supervisor || "systemd";

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Services"
        sub={`dashboard ${d.version?.dashboard} · commit ${d.version?.commit}`}
        actions={
          <>
            <button className="btn" disabled={busy} onClick={runDoctor}>
              {busy ? "Running…" : "Run doctor"}
            </button>
            <button
              className="btn"
              onClick={() => {
                setModal("backup");
                setPw("");
              }}
            >
              Back up config
            </button>
            <button
              className="btn"
              onClick={() => {
                setModal({ unit: "proxy", action: "restart" });
                setPw("");
              }}
            >
              Restart proxy
            </button>
          </>
        }
        />

      <div className="strip">
        {([
          ["Proxy", proxyValue, proxyFoot],
          ["Dashboard", dash.active === "active" ? "running" : dash.active || "unknown",
            dashSupervisor === "systemd" ? "via systemd" : "running, not under systemd"],
          ["Health", healthValue,
            reachable ? "from the reachability probe + checks below" : "health is unknown, not zero, while unreachable"],
          // Populated from diagnostics, "checking…" while it loads, and
          // the card is removed entirely if diagnostics failed rather
          // than sitting on a permanent dash.
          ...(diag?.disk_free_gb != null
            ? [["Disk free", `${diag.disk_free_gb} GB`, "on the Atlas install volume"] as const]
            : diagFailed
              ? []
              : [["Disk free", "checking…", "from diagnostics"] as const]),
        ] as const).map(([l, v, foot]) => (
          <div className="strip-item" key={l}>
            <div className="strip-label">{l}</div>
            <div className="strip-value">{v}</div>
            <div className="strip-foot">{foot}</div>
          </div>
        ))}
      </div>

      <div className="grid grid-2">
        <Card title="Proxy service" sub={supervisor === "systemd" ? unit.unit : `${supervisor}${d.runtime?.session ? ` · session ${d.runtime.session}` : ""}`}>
          <KV
            rows={[
              ["Supervisor", supervisor],
              ["State", <Badge tone={reachable ? "ok" : proxyRunning ? "warn" : "bad"}>{proxyValue}</Badge>],
              ["Reachable", reachable ? "yes — health probe answered" : "no — health probe did not answer"],
              ["systemd unit", supervisor === "systemd" ? (unit.active || "unknown") : "inactive — expected, it is not supervising this proxy"],
              ["Sub-state", unit.sub || d.runtime?.message || "—"],
              ["PID", unit.pid || proc.pid || "—"],
              ["Since", unit.since || "—"],
              ["Command", proc.cmdline || "—"],
              ["RSS", proc.vms || "—"],
              ["Threads", proc.threads || "—"],
            ]}
          />
          <div className="row" style={{ marginTop: 14 }}>
            {["start", "stop", "restart"].map((a) => (
              <button
                key={a}
                className={`btn ${a === "stop" ? "btn-danger" : ""}`}
                disabled={(a === "start" && proxyRunning) || (a !== "start" && !proxyRunning)}
                title={(a === "start" && proxyRunning) ? `Proxy is already running via ${supervisor}` : (a !== "start" && !proxyRunning) ? "Proxy is not running" : undefined}
                onClick={() => {
                  setModal({ unit: "proxy", action: a });
                  setPw("");
                }}
              >
                {a} proxy
              </button>
            ))}
          </div>
        </Card>

        <Card title="Dashboard service" sub={dash.unit}>
          <KV
            rows={[
              ["Supervisor", dashSupervisor === "systemd" ? "systemd" : "direct — running, not under systemd"],
              ["State", <Badge tone={dash.active === "active" ? "ok" : "bad"}>{dash.active}</Badge>],
              ["Sub-state", dash.sub || "—"],
              ["PID", dash.pid || "—"],
              ["Since", dash.since || "—"],
            ]}
          />
          <div className="row" style={{ marginTop: 14 }}>
            {["start", "stop", "restart"].map((a) => (
              <button
                key={a}
                className={`btn ${a === "stop" ? "btn-danger" : ""}`}
                disabled={a === "start" && dash.active === "active"}
                title={a === "start" && dash.active === "active" ? "Dashboard is already running" : undefined}
                onClick={() => {
                  setModal({ unit: "dashboard", action: a });
                  setPw("");
                }}
              >
                {a} dashboard
              </button>
            ))}
          </div>
        </Card>
      </div>

      <div className="grid grid-2" style={{ marginTop: 12 }}>
        <Card title="Health checks">
          {d.health?.checks?.length ? (
            <div className="activity">
              {d.health.checks.map((c) => (
                <div className="activity-row" key={c.name}>
                  <span
                    className="activity-dot"
                    style={{ background: c.ok == null ? "var(--text-3)" : c.ok ? "var(--ok)" : "var(--bad)" }}
                  />
                  <span>{c.name}</span>
                  <span
                    className="activity-time mono"
                    style={{ color: c.ok === false ? "var(--bad)" : "var(--text-3)" }}
                  >
                    {c.detail}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <Empty>No checks</Empty>
          )}
        </Card>

        <Card title="Version & updates">
          <KV
            rows={[
              ["Dashboard", d.version?.dashboard || "—"],
              ["Commit", d.version?.commit || "—"],
              ["Branch", d.version?.branch || "—"],
              ["Working tree", d.version?.dirty ? "dirty" : "clean"],
              ["Install", upd?.method || "—"],
              ["CLI version", upd?.current || "—"],
              [
                "Updates",
                upd ? (
                  upd.available ? (
                    <Badge tone="warn">{upd.behind} behind</Badge>
                  ) : (
                    <Badge tone="ok">up to date</Badge>
                  )
                ) : ups ? (
                  ups.available ? (
                    <Badge tone="warn">{ups.behind} behind</Badge>
                  ) : (
                    <Badge tone="ok">up to date</Badge>
                  )
                ) : (
                  "—"
                ),
              ],
            ]}
          />
          <div className="row" style={{ marginTop: 14 }}>
            <button
              className="btn"
              disabled={busy || !upd?.available}
              onClick={() => {
                setModal("update");
                setPw("");
              }}
            >
              Update now
            </button>
            <button
              className="btn"
              onClick={() => {
                setPort(String(diag?.port || ""));
                setModal("port");
                setPw("");
              }}
            >
              Change port
            </button>
          </div>
          <div className="hint" style={{ marginTop: 10 }}>
            Update runs <span className="mono">atlas update</span> — incremental and
            data-preserving. It never restarts the proxy; do that when you are ready.
          </div>
        </Card>
      </div>

      <Card title="Backups" sub="config + key file, owner-only" style={{ marginTop: 12 }}>
        {backups.length ? (
          <table className="table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Created</th>
                <th>Path</th>
              </tr>
            </thead>
            <tbody>
              {backups.map((b) => (
                <tr key={b.name}>
                  <td className="mono" style={{ fontSize: 11 }}>
                    {b.name}
                  </td>
                  <td style={{ color: "var(--text-3)" }}>{ago(b.ts)}</td>
                  <td className="mono" style={{ fontSize: 11, color: "var(--text-3)" }}>
                    {b.path}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : (
          <Empty>No backups yet</Empty>
        )}
      </Card>

      {doc && (
        <Card
          title={doc.ok ? "doctor — all checks passed" : "doctor — issues found"}
          sub="atlas doctor, verbatim"
          style={{ marginTop: 12 }}
          link={
            <button className="card-link" onClick={() => setDoc(null)}>
              dismiss
            </button>
          }
        >
          <pre className="logview" style={{ maxHeight: 260, overflow: "auto", margin: 0 }}>
            {doc.output}
          </pre>
        </Card>
      )}

      {modal && (
        <Modal
          title={
            modal === "backup"
              ? "Back up configuration"
              : modal === "update"
                ? "Update Atlas"
                : modal === "port"
                  ? "Change dashboard port"
                  : `${modal.action[0].toUpperCase()}${modal.action.slice(1)} the ${modal.unit}`
          }
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className={`btn ${modal !== "backup" && modal !== "port" && modal !== "update" && modal.action === "stop" ? "btn-danger" : "btn-primary"}`}
                disabled={busy || !pw || (modal === "port" && !port)}
                onClick={run}
              >
                {busy ? "Working…"
                  : modal === "backup" ? "Back up"
                  : modal === "update" ? "Update"
                  : modal === "port" ? "Save port"
                  : `${modal.action[0].toUpperCase()}${modal.action.slice(1)} ${modal.unit}`}
              </button>
            </>
          }
        >
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            {modal === "backup"
              ? "Copies .env, the runtime provider file and the key file into an owner-only backup directory."
              : modal === "update"
                ? "Runs atlas update. Incremental and data-preserving; the proxy is not restarted."
                : modal === "port"
                  ? "Writes DASHBOARD_PORT to .env. Takes effect on the next dashboard restart."
                  : modal.unit === "dashboard"
                    ? modal.action === "restart"
                      ? "This dashboard restarts. You will be disconnected for a few seconds and may need to sign in again. The proxy keeps serving API traffic."
                      : modal.action === "stop"
                        ? "This dashboard stops. You will lose this page until someone starts it again on the machine (atlas dashboard start). The proxy keeps serving API traffic."
                        : "The dashboard service starts."
                    : modal.action === "restart"
                      ? "The proxy restarts. In-flight requests are dropped. This dashboard stays up."
                      : modal.action === "stop"
                        ? "The proxy stops. Coding agents lose their model endpoint until you start it again. This dashboard stays up."
                        : "The proxy starts. Coding agents can reach models again."}
          </p>
          {modal === "port" && (
            <div className="field">
              <label>Dashboard port</label>
              <input
                className="input mono"
                value={port}
                onChange={(e) => setPort(e.target.value)}
                placeholder="8080"
                inputMode="numeric"
              />
            </div>
          )}
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}
    </>
  );
}
