import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage, type LocalHardwareResult, type LocalCatalogueResult, type LocalInstalledResult, type LocalJob, type LocalQuant, type LocalActionResult } from "../lib/api";
import { Badge, PasswordField } from "../components/ui";
import { useToast } from "../components/Toast";

// ---------------------------------------------------------------------------
// Local models: managed-by-Atlas discovery (plan §6 UI flow) + your-server
// form. Hardware/catalogue/estimates are detected on the inference host
// (the dashboard server), never on this client.
// ---------------------------------------------------------------------------
const fmtBytes = (n?: number | null) =>
  !n ? "—" : n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB`
    : n >= 1e6 ? `${(n / 1e6).toFixed(0)} MB` : `${n} B`;
const fmtParams = (n?: number) =>
  !n ? "" : n >= 1e9 ? `${(n / 1e9).toFixed(1).replace(/\.0$/, "")}B`
    : n >= 1e6 ? `${Math.round(n / 1e6)}M` : String(n);
const fmtCtx = (n?: number) =>
  !n ? "—" : n >= 1024 ? `${Math.round(n / 1024)}K` : String(n);
const estNum = (v: unknown): number | undefined => {
  if (typeof v === "number") return v;
  if (v && typeof v === "object" && "value" in v) {
    const n = (v as { value?: unknown }).value;
    return typeof n === "number" ? n : undefined;
  }
  return undefined;
};
const ttftNum = (q: LocalQuant, context: number): number | undefined => {
  const raw = q.ttft_seconds ?? q.est_ttft_seconds;
  if (typeof raw === "number") return raw;
  if (raw && typeof raw === "object") {
    for (const k of [String(context), `${Math.round(context / 1024)}k`,
                     "32768", "32k", "32000"]) {
      if (typeof raw[k] === "number") return raw[k];
    }
    const vals = Object.values(raw).filter((x) => typeof x === "number");
    return vals[0];
  }
  return undefined;
};
const clock = (ts: number) => new Date(ts).toLocaleTimeString([], { hour12: false });
/** Weights-size vs RAM bar. Size is on-disk quant size, a floor for RAM
    use (KV cache + runtime add more) — labelled as such, never exact. */
function RamBar({ sizeBytes, ramBytes, label }: {
  sizeBytes?: number; ramBytes?: number; label: string;
}) {
  if (!sizeBytes || !ramBytes) return null;
  const pct = Math.min(100, Math.round((sizeBytes / ramBytes) * 100));
  return (
    <div title={`${label}: ${fmtBytes(sizeBytes)} weights ≈ ${pct}% of ${fmtBytes(ramBytes)} RAM (floor — KV cache/runtime extra)`}
      style={{ display: "flex", alignItems: "center", gap: 6, minWidth: 130 }}>
      <div role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}
        aria-label={`${label} weights vs RAM`}
        style={{ flex: 1, height: 6, background: "var(--border)", borderRadius: 3 }}>
        <div style={{ height: 6, borderRadius: 3, width: `${pct}%`,
          background: pct > 85 ? "var(--bad)" : pct > 60 ? "var(--warn)" : "var(--ok)" }} />
      </div>
      <span className="card-sub">{pct}% RAM</span>
    </div>
  );
}
const SkeletonRows = ({ label }: { label: string }) => (
  <div aria-busy="true" aria-label={label}>
    <div className="card-sub" style={{ marginBottom: 6 }}>{label}</div>
    {[88, 72, 80].map((w, i) => (
      <div key={i} className="skeleton" style={{ height: 26, marginBottom: 5, width: `${w}%` }} />
    ))}
  </div>
);
const RATING: Record<string, { label: string; tone: "ok" | "warn" | "bad" | "muted" }> = {
  runs_well: { label: "Runs well", tone: "ok" },
  limitations: { label: "Runs with limitations", tone: "warn" },
  runs_with_limitations: { label: "Runs with limitations", tone: "warn" },
  not_recommended: { label: "Not recommended", tone: "bad" },
  too_big: { label: "Too big", tone: "bad" },
};

export default function ModelsLocalPanel({ customForm, onSwitched }: {
  customForm: React.ReactNode;
  onSwitched: () => Promise<void>;
}) {
  const toast = useToast();
  const [source, setSource] = useState<"managed" | "custom">("managed");
  const sourceDecided = useRef(false);
  const [hw, setHw] = useState<LocalHardwareResult | null>(null);
  const [cat, setCat] = useState<LocalCatalogueResult | null>(null);
  const [inst, setInst] = useState<LocalInstalledResult | null>(null);
  const [showAll, setShowAll] = useState(false);
  const [context, setContext] = useState(32768);
  const [kvQuant, setKvQuant] = useState("q8_0");
  const [quantSel, setQuantSel] = useState<Record<string, string>>({});
  const [pw, setPw] = useState("");
  const [job, setJob] = useState<LocalJob | null>(null);
  const [busy, setBusy] = useState("");
  const [actionError, setActionError] = useState("");
  const [logExcerpt, setLogExcerpt] = useState("");
  // Per-section load errors: a failed refresh keeps last-good on screen.
  const [hwError, setHwError] = useState("");
  const [instError, setInstError] = useState("");
  const [catError, setCatError] = useState("");
  const [catAt, setCatAt] = useState(0);
  const [catLoading, setCatLoading] = useState(false);

  const loadInstalled = useCallback(async () => {
    try {
      const r = await api.localInstalled();
      setInst(r);
      if (!sourceDecided.current) {
        sourceDecided.current = true;
        if (r.config?.active_source === "custom" && !r.models.length)
          setSource("custom");
      }
      setInstError("");
    } catch (e: unknown) { setInstError(errorMessage(e)); }
  }, []);
  const loadHardware = useCallback(async (refresh = false) => {
    try { setHw(await api.localHardware(refresh)); setHwError(""); }
    catch (e: unknown) { setHwError(errorMessage(e)); }
  }, []);
  const loadCatalogue = useCallback(async () => {
    setCatLoading(true);
    try {
      const r = await api.localCatalogue(showAll, context, kvQuant);
      if (r.ok === false) { setCatError(r.error || "Catalogue failed"); return; }
      setCat(r); setCatAt(Date.now()); setCatError("");
    } catch (e: unknown) { setCatError(errorMessage(e)); }
    finally { setCatLoading(false); }
  }, [showAll, context, kvQuant]);

  useEffect(() => { void loadHardware(); void loadInstalled(); },
    [loadHardware, loadInstalled]);
  useEffect(() => { void loadCatalogue(); }, [loadCatalogue]);

  const jobActive = !!job && !["ready", "done", "error", "cancelled", "failed"]
    .includes(job.state);
  useEffect(() => {
    if (!job || !jobActive) return;
    const t = setInterval(async () => {
      try {
        const r = await api.localJob(job.id);
        setJob(r.job);
        if (!["ready", "done", "error", "cancelled", "failed"].includes(r.job.state)) return;
        if (r.job.state === "ready" || r.job.state === "done") {
          toast(`${r.job.label || "Job"} — done`);
          void loadInstalled(); void loadCatalogue();
        } else if (r.job.error) {
          setActionError(r.job.error);
          setLogExcerpt(r.job.log_excerpt || "");
        }
      } catch { /* keep polling; transient */ }
    }, 1500);
    return () => clearInterval(t);
  }, [job, jobActive, loadInstalled, loadCatalogue, toast]);

  async function act(label: string, fn: () => Promise<LocalActionResult>) {
    setBusy(label); setActionError(""); setLogExcerpt("");
    try {
      const r = await fn();
      if (r.ok === false) {
        setActionError(r.error || `${label} failed`);
        setLogExcerpt(r.log_excerpt || "");
      } else {
        toast(label);
        if (r.warning) setActionError(r.warning);
      }
      await loadInstalled();
      return r;
    } catch (e: unknown) {
      setActionError(errorMessage(e));
      return null;
    } finally { setBusy(""); }
  }
  async function startJob(label: string, fn: () => Promise<LocalJob>) {
    setBusy(label); setActionError(""); setLogExcerpt("");
    try { setJob(await fn()); }
    catch (e: unknown) { setActionError(errorMessage(e)); }
    finally { setBusy(""); }
  }

  const env = inst?.env_overrides || hw?.env_overrides || cat?.env_overrides;
  const h = hw?.hardware;
  const cpuModel = typeof h?.cpu?.model === "string" ? h.cpu.model
    : h?.cpu?.model?.value;
  const summaryLines: string[] = !hw?.summary ? []
    : typeof hw.summary === "string" ? [hw.summary]
    : Array.isArray(hw.summary) ? hw.summary.map(String)
    : Object.entries(hw.summary).map(([k, v]) => `${k}: ${String(v)}`);
  const runtime = inst?.runtime || {};
  const runtimeRunning = runtime.running ?? runtime.state === "running";

  return (
    <div style={{ marginBottom: 14, padding: 12, border: "1px solid var(--border)", borderRadius: 10 }}>
      <div className="row" style={{ flexWrap: "wrap", gap: 8, marginBottom: 8 }}>
        <div style={{ fontWeight: 700 }}>LOCAL MODELS</div>
        <div className="seg" role="group" aria-label="Local model source">
          <button className={source === "managed" ? "on hot" : ""}
            aria-pressed={source === "managed"}
            onClick={() => setSource("managed")}>Managed by Atlas</button>
          <button className={source === "custom" ? "on hot" : ""}
            aria-pressed={source === "custom"}
            onClick={() => setSource("custom")}>Your server</button>
        </div>
        {inst?.config && (
          <span className="card-sub">
            active source: {inst.config.active_source}
            {inst.config.model ? ` · ${inst.config.model}` : ""}
          </span>
        )}
      </div>

      {env?.active && (
        <div className="form-error" role="alert" style={{ marginBottom: 10 }}>
          {env.warning} Saves below will not take effect until it is unset.
        </div>
      )}

      {source === "custom" ? customForm : (
        <>
          {/* Hardware card */}
          <div style={{ border: "1px solid var(--border)", borderRadius: 8, padding: 10, marginBottom: 10 }}>
            <div className="row" style={{ flexWrap: "wrap", gap: 8 }}>
              <strong style={{ fontSize: 13 }}>
                Hardware{h?.host?.hostname ? ` — detected on ${h.host.hostname}` : ""}
              </strong>
              <span className="card-sub">
                inference host{h?.host?.os ? ` · ${h.host.os}` : ""}
                {h?.host?.arch ? `/${h.host.arch}` : ""}
                {h?.host?.container ? " · container" : ""}
              </span>
              <button className="btn btn-sm" style={{ marginLeft: "auto" }}
                disabled={busy === "hw"}
                onClick={async () => {
                  setBusy("hw"); await loadHardware(true);
                  await loadCatalogue(); setBusy("");
                }}>Refresh</button>
            </div>
            {hwError && (
              <div className="form-error" role="alert" style={{ marginTop: 6 }}>
                Hardware detection failed: {hwError}
                {hw ? " — showing last detection." : ""}{" "}
                <button className="btn btn-sm" onClick={() => void loadHardware(true)}>Retry</button>
              </div>
            )}
            {!hw && !hwError ? <SkeletonRows label="Detecting hardware…" />
              : !hw ? null
              : !hw.ok ? <div className="form-error">{hw.error}</div>
              : (
                <div style={{ fontSize: 12.5, marginTop: 6, display: "grid", gap: 3 }}>
                  {summaryLines.map((l) => <div key={l}>{l}</div>)}
                  <div>
                    CPU: {cpuModel || "unknown"}
                    {h?.cpu?.physical_cores ? ` · ${h.cpu.physical_cores} cores` : ""}
                    {h?.cpu?.logical_cores ? `/${h.cpu.logical_cores} threads` : ""}
                    {h?.ram?.total_bytes ? ` · RAM ${fmtBytes(h.ram.total_bytes)}` : ""}
                    {h?.ram?.available_bytes ? ` (${fmtBytes(h.ram.available_bytes)} available)` : ""}
                    {h?.disk?.data_dir_free_bytes ? ` · disk free ${fmtBytes(h.disk.data_dir_free_bytes)}` : ""}
                  </div>
                  {h?.ram?.total_bytes ? (
                    <div className="row" style={{ gap: 8, alignItems: "center" }}>
                      <span>RAM {fmtBytes(h.ram.available_bytes)} free of {fmtBytes(h.ram.total_bytes)}</span>
                      <RamBar label="RAM in use"
                        sizeBytes={h.ram.total_bytes - (h.ram.available_bytes || 0)}
                        ramBytes={h.ram.total_bytes} />
                    </div>
                  ) : null}
                  {(h?.gpus || []).length ? (h?.gpus || []).map((g, i) => {
                    const bw = estNum(g.bandwidth_gbs);
                    const cores = typeof g.cores === "number" ? g.cores : g.cores?.value;
                    return (
                      <div key={i}>
                        GPU: {g.name || g.vendor || "unknown"}
                        {g.memory?.total_bytes ? ` · ${fmtBytes(g.memory.total_bytes)} ${g.memory.kind || ""}` : ""}
                        {bw ? ` · ~${bw} GB/s (lookup, est.)` : ""}
                        {cores ? ` · ${cores} ${typeof g.cores === "object" ? g.cores?.unit || "cores" : "cores"}` : ""}
                        {g.usable_for_compute === false ? " · not usable for compute" : ""}
                        {(g.notes || []).map((n) => <span key={n}> · {n}</span>)}
                      </div>
                    );
                  }) : <div>GPU: none detected — CPU only</div>}
                  {(h?.existing_runtimes || []).filter((r) => r.reachable).map((r) => (
                    <div key={r.kind}>
                      Detected {r.kind} at {r.url} — connect via “Your server” if you prefer it.
                    </div>
                  ))}
                </div>
              )}
          </div>

          {/* Runtime status */}
          <div className="row" style={{ flexWrap: "wrap", gap: 8, marginBottom: 10, fontSize: 12.5 }}>
            <span>
              Runtime: {runtime.version
                ? `llama.cpp ${runtime.version}${runtime.backend ? ` (${runtime.backend})` : ""}`
                : "not installed"}
              {runtime.port ? ` · 127.0.0.1:${runtime.port}` : ""}
              {" · "}{runtimeRunning ? "running" : "stopped"}
              {runtime.update_available ? " · update available" : ""}
            </span>
            <button className="btn btn-sm" disabled={!!busy || jobActive || !pw}
              title={pw ? "" : "Password required below"}
              onClick={() => void startJob("runtime-install",
                () => api.localInstallRuntime(pw))}>
              {runtime.version ? "Update runtime" : "Install runtime"}
            </button>
            {(["start", "stop", "restart"] as const).map((a) => (
              <button key={a} className="btn btn-sm" disabled={!!busy}
                onClick={() => void act(`Runtime ${a}`,
                  () => api.localRuntimeAction(a))}>{a}</button>
            ))}
          </div>
          {inst && !inst.available && inst.error && (
            <div className="form-error" style={{ marginBottom: 10 }}>{inst.error}</div>
          )}

          {/* Password for install/delete/select (reauth-strict) */}
          <div className="row" style={{ flexWrap: "wrap", gap: 8, marginBottom: 10 }}>
            <PasswordField value={pw} onChange={setPw} />
            <span className="card-sub">
              required to install, delete or use a managed model
            </span>
          </div>

          {job && (
            <div style={{ marginBottom: 10, fontSize: 12.5 }}>
              <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
                <span>{job.label || job.kind} — {job.state}
                  {job.message ? ` · ${job.message}` : ""}
                  {jobActive ? ` · ${Math.round((job.progress || 0) * 100)}%` : ""}
                </span>
                {jobActive && (
                  <button className="btn btn-sm"
                    onClick={async () => {
                      try { setJob((await api.localJobCancel(job.id)).job); }
                      catch (e: unknown) { setActionError(errorMessage(e)); }
                    }}>Cancel</button>
                )}
              </div>
              <div role="progressbar" aria-valuemin={0} aria-valuemax={100}
                aria-valuenow={Math.round((job.progress || 0) * 100)}
                aria-label={`${job.label || job.kind} progress`}
                style={{ height: 8, background: "var(--border)", borderRadius: 4, marginTop: 4 }}>
                <div style={{
                  height: 8, borderRadius: 4,
                  background: job.state === "error" || job.state === "failed"
                    ? "var(--bad)" : "var(--accent, #e07b39)",
                  width: `${Math.round((job.progress || 0) * 100)}%`,
                  transition: "width 0.4s ease",
                }} />
              </div>
              {jobActive && (
                <div className="card-sub" style={{ marginTop: 3 }}>
                  {job.kind === "install" || /install|download/i.test(job.label || "")
                    ? "Downloading / installing — progress polls every 1.5s; Cancel stops it."
                    : "Working — progress polls every 1.5s."}
                </div>
              )}
              {job.error && <div className="form-error">{job.error}</div>}
            </div>
          )}
          {actionError && <div className="form-error" role="alert" style={{ marginBottom: 8 }}>{actionError}</div>}
          {logExcerpt && (
            <pre className="mono" style={{
              fontSize: 11, whiteSpace: "pre-wrap", maxHeight: 180,
              overflow: "auto", border: "1px solid var(--border)",
              borderRadius: 8, padding: 8, marginBottom: 10,
            }}>{logExcerpt}</pre>
          )}

          {/* Installed */}
          <div style={{ marginBottom: 12 }}>
            <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 6 }}>
              Installed{inst ? ` · ${fmtBytes(inst.disk_total_bytes)} on disk` : ""}
            </div>
            {instError && (
              <div className="form-error" role="alert" style={{ marginBottom: 6 }}>
                Installed list failed: {instError}
                {inst ? " — showing last good list." : ""}{" "}
                <button className="btn btn-sm" onClick={() => void loadInstalled()}>Retry</button>
              </div>
            )}
            {!inst && !instError ? <SkeletonRows label="Loading installed models…" />
              : !inst ? null
              : !inst.models.length
                ? <div className="card-sub">No managed models installed yet.</div>
                : inst.models.map((m) => (
                  <div key={m.preset_name} className="row"
                    style={{ flexWrap: "wrap", gap: 8, fontSize: 12.5, padding: "4px 0" }}>
                    <span aria-hidden title={m.loaded ? "Loaded" : "Not loaded"}
                      style={{ width: 8, height: 8, borderRadius: "50%", flex: "none",
                        background: m.loaded ? "var(--ok)" : "transparent",
                        border: m.loaded ? "none" : "1px solid var(--text-3)" }} />
                    <span className="mono" style={{ fontSize: 12 }}>{m.preset_name}</span>
                    <span className="card-sub">
                      {m.quant || ""}{m.context ? ` · ${fmtCtx(m.context)} ctx` : ""}
                      {m.size_bytes ? ` · ${fmtBytes(m.size_bytes)}` : ""}
                      {m.loaded ? " · loaded" : m.state ? ` · ${m.state}` : " · unloaded"}
                      {m.measured?.decode_tok_s
                        ? ` · measured ${m.measured.decode_tok_s} tok/s` : ""}
                    </span>
                    <RamBar sizeBytes={m.size_bytes} ramBytes={h?.ram?.total_bytes}
                      label={m.preset_name} />
                    <span style={{ marginLeft: "auto" }} className="row tight">
                      <button className="btn btn-sm" disabled={!!busy || !pw}
                        title={pw ? "" : "Password required above"}
                        onClick={async () => {
                          const r = await act(`Using ${m.preset_name}`,
                            () => api.localSelect(m.preset_name, pw));
                          if (r?.ok) { setPw(""); await onSwitched(); }
                        }}>Use this model</button>
                      {m.loaded
                        ? <button className="btn btn-sm" disabled={!!busy}
                            onClick={() => void act(`Unloaded ${m.preset_name}`,
                              () => api.localUnload(m.preset_name))}>Unload</button>
                        : <button className="btn btn-sm" disabled={!!busy}
                            onClick={() => void act(`Loaded ${m.preset_name}`,
                              () => api.localLoad(m.preset_name))}>Load</button>}
                      <button className="btn btn-sm" disabled={!!busy || jobActive}
                        onClick={() => void startJob("benchmark",
                          () => api.localBenchmark(m.preset_name))}>Benchmark</button>
                      <button className="btn btn-sm" disabled={!!busy || jobActive}
                        onClick={() => void act(
                          `Tool-call probe ${m.preset_name}`,
                          async () => {
                            const r = await api.localProbe(m.preset_name);
                            return { ...r, ok: !!r.passed,
                              error: r.passed ? undefined
                                : "tool-call probe failed — see checks in job/log" };
                          })}>Probe tools</button>
                      <button className="btn btn-sm" disabled={!!busy || !pw}
                        title={pw ? "" : "Password required above"}
                        onClick={() => void act(`Deleted ${m.preset_name}`,
                          () => api.localDelete(m.preset_name, pw))}>Delete</button>
                    </span>
                  </div>
                ))}
          </div>

          {/* Catalogue */}
          <div className="row" style={{ flexWrap: "wrap", gap: 8, marginBottom: 8 }}>
            <div style={{ fontWeight: 600, fontSize: 13 }}>Catalogue</div>
            <label className="card-sub">
              context{" "}
              <select className="input" style={{ padding: "2px 6px" }}
                value={context} onChange={(e) => setContext(Number(e.target.value))}>
                {[8192, 16384, 32768, 65536, 131072].map((c) => (
                  <option key={c} value={c}>{fmtCtx(c)}{c >= 32768 ? " (agent)" : ""}</option>
                ))}
              </select>
            </label>
            <label className="card-sub">
              KV cache{" "}
              <select className="input" style={{ padding: "2px 6px" }}
                value={kvQuant} onChange={(e) => setKvQuant(e.target.value)}>
                <option value="f16">f16</option>
                <option value="q8_0">q8_0</option>
                <option value="q4_0">q4_0</option>
              </select>
            </label>
            <div className="seg" role="group" aria-label="Catalogue filter">
              <button className={!showAll ? "on hot" : ""} aria-pressed={!showAll}
                onClick={() => setShowAll(false)}>Recommended</button>
              <button className={showAll ? "on" : ""} aria-pressed={showAll}
                onClick={() => setShowAll(true)}>Show all</button>
            </div>
            <span className="card-sub">speeds are estimates (±30%), not benchmarks</span>
            {catLoading && cat && (
              <span className="card-sub" role="status">
                refreshing — last good{catAt ? ` ${clock(catAt)}` : ""} shown
              </span>
            )}
          </div>
          {catError && (
            <div className="form-error" role="alert" style={{ marginBottom: 8 }}>
              Local catalogue failed: {catError}
              {cat ? ` — showing last good${catAt ? ` from ${clock(catAt)}` : ""}.` : ""}{" "}
              <button className="btn btn-sm" disabled={catLoading}
                onClick={() => void loadCatalogue()}>Retry</button>
            </div>
          )}
          {!cat && !catError ? <SkeletonRows label="Loading local catalogue…" />
            : !cat ? null
            : (
              <>
                {cat.estimator_error && (
                  <div className="form-error" style={{ marginBottom: 8 }}>{cat.estimator_error}</div>
                )}
                {!cat.models.length && (
                  <div className="card-sub">
                    Nothing recommended for this hardware at {fmtCtx(context)} —
                    try Show all, a smaller context, or q4_0 KV cache.
                  </div>
                )}
                <div style={{
                  display: "grid", gap: 8,
                  gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))",
                }}>
                  {cat.models.map((e) => {
                    const quantName = quantSel[e.id] || e.quants[0]?.name || "";
                    const q = e.quants.find((x) => x.name === quantName) || e.quants[0];
                    const rating = q?.rating || e.rating;
                    const badge = rating ? RATING[rating] : undefined;
                    const decode = estNum(q?.est_decode_tok_s ?? q?.decode_tok_s);
                    const prefill = estNum(q?.est_prefill_tok_s ?? q?.prefill_tok_s);
                    const ttft = q ? ttftNum(q, context) : undefined;
                    const agentReady = q?.agent_ready ?? e.agent_ready;
                    const tool = typeof e.tool_calling === "string"
                      ? e.tool_calling : e.tool_calling?.level;
                    const threshold = e.licence?.commercial_threshold;
                    const warnings = [...new Set(
                      [...(e.warnings || []), ...(q?.warnings || [])])];
                    const installable = !!q && !e.gated && rating !== "too_big";
                    return (
                      <div key={e.id} style={{
                        border: "1px solid var(--border)", borderRadius: 8, padding: 10,
                      }}>
                        <div className="row tight" style={{ flexWrap: "wrap" }}>
                          <strong style={{ fontSize: 13 }}>{e.name}</strong>
                          {badge && <Badge tone={badge.tone}>{badge.label}</Badge>}
                          {rating === "runs_well" && <Badge tone="ok">fits your RAM</Badge>}
                          {(rating === "limitations" || rating === "runs_with_limitations")
                            && <Badge tone="warn">tight on RAM</Badge>}
                          {agentReady && <Badge tone="info">agent-ready</Badge>}
                          {e.gated && <Badge tone="warn">gated</Badge>}
                        </div>
                        <div className="card-sub" style={{ marginTop: 4 }}>
                          {fmtParams(e.params_total)} params
                          {e.params_active && e.params_active !== e.params_total
                            ? ` (${fmtParams(e.params_active)} active)` : ""}
                          {(q?.recommended_context || e.recommended_context
                            || e.context_recommended)
                            ? ` · recommended ctx ${fmtCtx(q?.recommended_context
                                || e.recommended_context || e.context_recommended)}` : ""}
                          {e.licence?.name ? ` · ${e.licence.name}` : ""}
                        </div>
                        <div className="row tight" style={{ flexWrap: "wrap", marginTop: 6 }}>
                          {tool && <Badge tone="muted">tools: {tool}</Badge>}
                          {(e.coding_tier || e.coding)
                            && <Badge tone="muted">coding: {e.coding_tier || e.coding}</Badge>}
                          {context < 32768 && (
                            <Badge tone="warn">chat / short tasks — not agent-ready below 32K</Badge>
                          )}
                        </div>
                        <div className="row" style={{ gap: 8, marginTop: 8, flexWrap: "wrap" }}>
                          <select className="input" style={{ padding: "2px 6px" }}
                            aria-label={`Quant for ${e.name}`} value={quantName}
                            onChange={(ev) => setQuantSel(
                              (s) => ({ ...s, [e.id]: ev.target.value }))}>
                            {e.quants.map((x) => (
                              <option key={x.name} value={x.name}>
                                {x.name}{x.size_bytes ? ` · ${fmtBytes(x.size_bytes)}` : ""}
                              </option>
                            ))}
                          </select>
                          <button className="btn btn-sm"
                            disabled={!!busy || jobActive || !pw || !installable}
                            title={!pw ? "Password required above"
                              : e.gated ? "Gated licence — needs a Hugging Face token"
                              : rating === "too_big" ? "Too big for this hardware" : ""}
                            onClick={() => q && void startJob("install",
                              () => api.localInstall(e.id, q.name, context, kvQuant, pw))}>
                            Install
                          </button>
                        </div>
                        {q?.size_bytes ? (
                          <div style={{ marginTop: 6 }}>
                            <RamBar sizeBytes={q.size_bytes}
                              ramBytes={h?.ram?.available_bytes || h?.ram?.total_bytes}
                              label={e.name} />
                          </div>
                        ) : null}
                        <div style={{ fontSize: 12.5, marginTop: 6 }}>
                          {rating === "too_big"
                            ? "Does not fit this hardware."
                            : <>
                                {decode !== undefined && <>est. {decode} tok/s decode</>}
                                {prefill !== undefined && <> · est. {prefill} tok/s prefill</>}
                                {ttft !== undefined && <> · est. TTFT {ttft}s at {fmtCtx(context)}</>}
                                {decode === undefined && prefill === undefined
                                  && "No speed estimate for this configuration."}
                              </>}
                        </div>
                        {(rating === "not_recommended" || rating === "too_big") && (
                          <div className="form-error" style={{ marginTop: 4 }}>
                            Not recommended on this hardware
                            {rating === "not_recommended" ? " — expect slow generation." : "."}
                          </div>
                        )}
                        {threshold && (
                          <div className="form-error" style={{ marginTop: 4 }}>
                            Licence limit: {threshold.warning_text
                              || `commercial use only below $${((threshold.limit || 0) / 1e6).toFixed(0)}M ${threshold.metric || "annual revenue"}`}
                          </div>
                        )}
                        {e.gated && (
                          <div className="form-error" style={{ marginTop: 4 }}>
                            Gated model — licence acceptance / Hugging Face token required before download.
                          </div>
                        )}
                        {warnings.map((w) => (
                          <div key={w} className="card-sub" style={{ marginTop: 2 }}>{w}</div>
                        ))}
                      </div>
                    );
                  })}
                </div>
              </>
            )}
        </>
      )}
    </div>
  );
}
