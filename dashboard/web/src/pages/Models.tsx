import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, errorMessage, type ProvidersResult, type ModelCatalogue, type AnalyticsModel, type LocalHardwareResult, type LocalCatalogueResult, type LocalInstalledResult, type LocalJob, type LocalQuant, type LocalActionResult } from "../lib/api";
import {
  Card,
  PageHead,
  Badge,
  Empty,
  KV,
  Modal,
  PasswordField,
  LoadError,
  fmt,
} from "../components/ui";
import { absTime } from "../lib/dates";
import { useToast } from "../components/Toast";

import {
  SCORE_EXPLAIN,
  recommendedId,
  scoreLabel,
  withActivePinned,
  type CatalogueModel,
} from "../lib/modelCatalogue";
export type { CatalogueModel };

const price = (v: number) =>
  v === 0 ? "0" : v < 0.001 ? `$${(v * 1_000_000).toFixed(2)}/1M` : `$${v}`;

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
const RATING: Record<string, { label: string; tone: "ok" | "warn" | "bad" | "muted" }> = {
  runs_well: { label: "Runs well", tone: "ok" },
  limitations: { label: "Runs with limitations", tone: "warn" },
  runs_with_limitations: { label: "Runs with limitations", tone: "warn" },
  not_recommended: { label: "Not recommended", tone: "bad" },
  too_big: { label: "Too big", tone: "bad" },
};

function LocalPanel({ customForm, onSwitched }: {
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

  const loadInstalled = useCallback(async () => {
    try {
      const r = await api.localInstalled();
      setInst(r);
      if (!sourceDecided.current) {
        sourceDecided.current = true;
        if (r.config?.active_source === "custom" && !r.models.length)
          setSource("custom");
      }
    } catch (e: unknown) { setActionError(errorMessage(e)); }
  }, []);
  const loadHardware = useCallback(async (refresh = false) => {
    try { setHw(await api.localHardware(refresh)); }
    catch (e: unknown) { setActionError(errorMessage(e)); }
  }, []);
  const loadCatalogue = useCallback(async () => {
    try { setCat(await api.localCatalogue(showAll, context, kvQuant)); }
    catch (e: unknown) { setActionError(errorMessage(e)); }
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
            {!hw ? <div className="card-sub">Detecting…</div>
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
              <div style={{ height: 6, background: "var(--border)", borderRadius: 3, marginTop: 4 }}>
                <div style={{
                  height: 6, borderRadius: 3, background: "var(--text-2)",
                  width: `${Math.round((job.progress || 0) * 100)}%`,
                }} />
              </div>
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
            {!inst ? <div className="card-sub">Loading…</div>
              : !inst.models.length
                ? <div className="card-sub">No managed models installed yet.</div>
                : inst.models.map((m) => (
                  <div key={m.preset_name} className="row"
                    style={{ flexWrap: "wrap", gap: 8, fontSize: 12.5, padding: "4px 0" }}>
                    <span className="mono" style={{ fontSize: 12 }}>{m.preset_name}</span>
                    <span className="card-sub">
                      {m.quant || ""}{m.context ? ` · ${fmtCtx(m.context)} ctx` : ""}
                      {m.size_bytes ? ` · ${fmtBytes(m.size_bytes)}` : ""}
                      {m.loaded ? " · loaded" : m.state ? ` · ${m.state}` : ""}
                      {m.measured?.decode_tok_s
                        ? ` · measured ${m.measured.decode_tok_s} tok/s` : ""}
                    </span>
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
          </div>
          {!cat ? <div className="card-sub">Loading catalogue…</div>
            : !cat.ok ? <div className="form-error">{cat.error}</div>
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


export default function Models() {
  const [base, setBase] = useState<ProvidersResult | null>(null);
  const [usage, setUsage] = useState<AnalyticsModel[]>([]);
  const [err, setErr] = useState("");
  const [provider, setProvider] = useState("");
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(null);
  const [cat, setCat] = useState<ModelCatalogue | null>(null);
  const catSeq = useRef(0);
  const [loading, setLoading] = useState(false);
  const [q, setQ] = useState("");
  const [freeOnly, setFreeOnly] = useState(true);
  const [pick, setPick] = useState<CatalogueModel | null>(null);
  const [localUrl, setLocalUrl] = useState("");
  const [localModel, setLocalModel] = useState("");
  const [localKey, setLocalKey] = useState("");
  const [localPw, setLocalPw] = useState("");
  const [localStatus, setLocalStatus] = useState("");
  const [pw, setPw] = useState("");
  const [busy, setBusy] = useState(false);
  const [shownCount, setShownCount] = useState(25);
  const toast = useToast();

  const loadBase = useCallback(async () => {
    try {
      const [b, a] = await Promise.all([api.modelProviders(), api.analytics()]);
      setBase(b);
      // Land on the ACTIVE provider's catalogue so the running model
      // is in the list you first see (critic: active missing entirely).
      setProvider((cur) => cur || b.active?.provider || b.resolved?.provider || "openrouter");
      setUsage(a.models || []);
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }, []);

  const loadCat = useCallback(async (p = provider, refresh = false, free = freeOnly) => {
    // A slow response for the previous provider must not overwrite the list
    // for the current one — that is how one provider's model id gets applied
    // to another.
    const seq = ++catSeq.current;
    setLoading(true);
    try {
      const r = await api.catalogue(p, refresh, free);
      if (seq === catSeq.current) setCat(r);
    } catch (e: unknown) {
      if (seq === catSeq.current)
        setCat({ ok: false, error: errorMessage(e), models: [] });
    } finally {
      if (seq === catSeq.current) setLoading(false);
    }
  }, [provider, freeOnly]);

  useEffect(() => { setShownCount(25); }, [q, provider, freeOnly]);
  useEffect(() => {
    void loadBase();
  }, [loadBase]);
  useEffect(() => {
    if (provider) void loadCat(provider, false, freeOnly);
  }, [loadCat, provider, freeOnly]);
  useEffect(() => {
    if (provider !== "local") return;
    api.localSettings().then((r) => {
      setLocalUrl((cur) => cur || r.local.base_url || "http://127.0.0.1:8000");
      setLocalModel((cur) => cur || r.local.model || "");
    }).catch(() => {});
  }, [provider]);

  const activeIdEarly = base?.active?.model || base?.resolved?.default_model;
  const activeProviderEarly = base?.active?.provider || base?.resolved?.provider;
  const models = useMemo(() => {
    let ms: CatalogueModel[] = withActivePinned(cat?.models || [], {
      activeId: activeIdEarly,
      activeProvider: activeProviderEarly,
      provider,
      query: q,
    });
    if (q.trim()) {
      const s = q.trim().toLowerCase();
      ms = ms.filter(
        (m) =>
          m.pinnedActive ||
          (m.id || "").toLowerCase().includes(s) ||
          (m.name || "").toLowerCase().includes(s) ||
          (m.tasks || []).some((t) => t.includes(s)),
      );
    }
    return ms;
  }, [cat, q, activeIdEarly, activeProviderEarly, provider]);
  const recommended = recommendedId(cat?.models || []);

  async function doSwitch() {
    if (!pick) return;
    setBusy(true);
    try {
      const prevProvider = base?.active?.provider || base?.resolved?.provider;
      const prevModel = base?.active?.model || base?.resolved?.default_model;
      await api.switchModel(pick.provider || provider, pick.id, pw);
      toast(`Switched to ${pick.id} — proxy restarted`);
      setUndo(
        prevProvider && prevModel && prevModel !== pick.id
          ? { provider: prevProvider, model: prevModel }
          : null,
      );
      setPick(null);
      setPw("");
      await loadBase();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && !base) return <LoadError message={err} onRetry={loadBase} />;
  if (!base) return <div className="skeleton" style={{ height: 420 }} />;

  const selectedMeta = (base.providers || []).find((p) => p.key === provider);
  const selectedPaid = selectedMeta?.tier === "paid";
  const rp = base.active || {};
  const r = base.resolved || {};
  const activeId = rp.model || r.default_model;
  const activeProvider = rp.provider || r.provider;

  return (
    <>
      <PageHead
        title="Models"
        sub="One routing model for every harness through the proxy. This page, the in-chat picker and `atlas switch` all write the same file — whichever you used last wins."
        actions={
          <button
            className="btn"
            disabled={loading}
            onClick={() => loadCat(provider, true, freeOnly)}
          >
            {loading ? "Fetching…" : "Refresh catalogue"}
          </button>
        }
      />

      <div className="strip">
        {[
          ["Provider", activeProvider],
          ["Active model", activeId],
          ["Catalogue", cat ? `${fmt(cat.count ?? 0)} ${selectedPaid ? "paid " : freeOnly ? "free " : ""}models · ${provider}` : "—"],
          ["Source", cat?.source === "live" ? "live fetch" : cat ? "cache" : "—"],
        ].map(([l, v]) => (
          <div className="strip-item" key={l}>
            <div className="strip-label">{l}</div>
            <div
              className="strip-value"
              style={{ fontSize: 13, fontFamily: "var(--font-mono)" }}
              title={typeof v === "string" ? v : undefined}
            >
              {v}
            </div>
          </div>
        ))}
      </div>

      {undo && (
        <div className="model-picker-undo" role="status" style={{ marginBottom: 12 }}>
          <span>
            Switched from <span className="mono">{undo.model}</span> ({undo.provider}).
          </span>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => {
              setPick({
                id: undo.model, name: undo.model, provider: undo.provider,
                context: "—", tasks: [], prompt_price: 0,
                completion_price: 0, is_free: undo.model.endsWith(":free"),
                score_hint: 0,
              });
              setPw("");
            }}
          >
            Undo switch
          </button>
        </div>
      )}

      <Card
        title="Switch model"
        sub="provider tabs only browse that provider's catalogue — nothing changes until you press Switch on a model"
        link={
          <div className="row tight" style={{ marginLeft: "auto" }}>
            <input
              className="input"
              style={{ width: 200, padding: "3px 8px", fontSize: 12 }}
              placeholder="search models"
              aria-label="Search models"
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
            {!selectedPaid && (<div className="seg" role="group" aria-label="Price filter">
              <button
                className={freeOnly ? "on hot" : ""}
                aria-pressed={freeOnly}
                onClick={() => setFreeOnly(true)}
              >
                free
              </button>
              <button
                className={!freeOnly ? "on" : ""}
                aria-pressed={!freeOnly}
                onClick={() => setFreeOnly(false)}
              >
                all
              </button>
            </div>)}
          </div>
        }
      >
        <div style={{ marginBottom: 12 }}>
          {([
            ["free", "FREE TIER"],
            ["no_api_key", "NO API KEY REQUIRED"],
            ["paid", "PAID TIER — billed to your account"],
            ["local", "LOCAL MODELS"],
          ] as const).map(([tier, heading]) => (
            <div className="row" key={tier} style={{ marginBottom: 8, alignItems: "center" }}>
              <span className="card-sub" style={{ minWidth: 190, fontWeight: 700 }}>
                {heading}
              </span>
              <div className="seg" role="group" aria-label={`${heading} catalogue providers (browse only, does not switch)`}>
                {(base.providers || []).filter((p) => (p.tier || p.category) === tier).map((p) => (
                  <button
                    key={p.key}
                    className={provider === p.key ? "on hot" : ""}
                    aria-pressed={provider === p.key}
                    onClick={() => { setProvider(p.key); if (tier === "paid") setFreeOnly(false); }}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            </div>
          ))}
          <span className="card-sub">
            Browsing {(base.providers || []).find((p) => p.key === provider)?.label} catalogue
            {provider !== activeProvider
              ? ` — active model is on ${activeProvider}, switch tabs to see it marked`
              : " — active model is marked below"}
            . {(base.providers || []).find((p) => p.key === provider)?.description}
          </span>
        </div>

        {selectedPaid && (
          <div className="hint" style={{ marginBottom: 10, color: "var(--bad, #e5534b)" }}>
            PAID TIER — switching to a {selectedMeta?.label} model bills usage
            to your {selectedMeta?.label} account. No free-tier filtering is applied.
          </div>
        )}
        {provider === "local" && (
          <LocalPanel onSwitched={loadBase} customForm={<>
            <div className="card-sub" style={{ marginBottom: 10 }}>
              Run a model on your own hardware (llama.cpp / Ollama / LM Studio / vLLM)
              and give Atlas its URL. No API key needed unless your server requires one.
            </div>
            <div className="row" style={{ flexWrap: "wrap", gap: 8 }}>
              <input className="input" style={{ width: 280 }} placeholder="http://127.0.0.1:8000"
                aria-label="Local model URL" value={localUrl}
                onChange={(e) => setLocalUrl(e.target.value)} />
              <input className="input" style={{ width: 220 }} placeholder="model name"
                aria-label="Local model name" value={localModel}
                onChange={(e) => setLocalModel(e.target.value)} />
              <input className="input" style={{ width: 180 }} placeholder="API key (optional)"
                aria-label="Local API key (optional)" type="password" value={localKey}
                onChange={(e) => setLocalKey(e.target.value)} />
              <button className="btn" disabled={busy} onClick={async () => {
                setBusy(true); setLocalStatus("");
                try {
                  const r = await api.testLocal(localUrl, localKey || undefined);
                  if (r.ok) {
                    setLocalStatus(`Connected — ${r.count ?? r.models.length} model(s) found.`);
                    if (!localModel && r.models[0]) setLocalModel(r.models[0].id);
                    void loadCat("local", true, freeOnly);
                  } else setLocalStatus(r.error || "Could not connect.");
                } catch (e: unknown) { setLocalStatus(errorMessage(e)); }
                finally { setBusy(false); }
              }}>Test connection</button>
            </div>
            <div className="row" style={{ flexWrap: "wrap", gap: 8, marginTop: 8 }}>
              <PasswordField value={localPw} onChange={setLocalPw} />
              <button className="btn" disabled={busy || !localUrl || !localModel} onClick={async () => {
                setBusy(true);
                try {
                  await api.saveLocal(localUrl, localModel, localKey, localPw);
                  toast(`Local model saved — ${localModel} via ${localUrl}`);
                  setLocalPw(""); await loadBase();
                } catch (e: unknown) { toast(errorMessage(e), "bad"); }
                finally { setBusy(false); }
              }}>Save &amp; switch to local</button>
              {localStatus && <span className="card-sub">{localStatus}</span>}
            </div>
          </>} />
        )}

        <div className="hint" style={{ marginBottom: 10 }}>
          Score: {SCORE_EXPLAIN} “Recommended” = first row in Atlas’s
          ranked order (task fit, then score) — a starting pick, not a benchmark winner. Prices are per token unless shown /1M.
          {!freeOnly && cat && (cat.count ?? 0) <= 12 && (
            <> Showing the full cached catalogue for {provider} — if
            this looks like only the free list, Refresh catalogue to
            refetch the paid models too.</>
          )}
        </div>
        {cat?.ok === false ? (
          <div className="form-error">{cat.error}</div>
        ) : loading && !cat ? (
          <div className="skeleton" style={{ height: 200 }} />
        ) : models.length ? (
          <>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Model</th>
                  <th>Tasks</th>
                  <th className="num col-hide-sm">Context</th>
                  <th className="num col-hide-sm">In / out price</th>
                  <th className="num col-hide-sm" title={SCORE_EXPLAIN}>Score ⓘ</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {models.slice(0, shownCount).map((m) => {
                  const active =
                    m.id === activeId && provider === activeProvider;
                  return (
                    <tr key={m.id} className="model-row">
                      <td>
                        <div className="mono" style={{ fontSize: 11.5 }}>
                          {m.id}
                        </div>
                        <div
                          style={{ color: "var(--text-3)", fontSize: 11.5 }}
                        >
                          {m.name}
                        </div>
                        <div className="model-meta-sm">
                          {m.context} context · {selectedPaid ? "PAID" : m.is_free ? "free" : `${price(m.prompt_price)} / ${price(m.completion_price)} tok`}
                          {scoreLabel(m.score_hint) !== "—" && ` · score ${scoreLabel(m.score_hint)}`}
                        </div>
                      </td>
                      <td>
                        <div className="row tight">
                          {(m.tasks || []).slice(0, 2).map((t) => (
                            <Badge key={t} tone="muted">
                              {t}
                            </Badge>
                          ))}
                        </div>
                      </td>
                      <td className="num col-hide-sm">{m.context}</td>
                      <td className="num col-hide-sm">
                        {selectedPaid ? (
                          <Badge tone="bad">PAID</Badge>
                        ) : m.is_free ? (
                          <Badge tone="ok">free</Badge>
                        ) : (
                          `${price(m.prompt_price)} / ${price(m.completion_price)} tok`
                        )}
                      </td>
                      <td className="num col-hide-sm" title={SCORE_EXPLAIN}>{scoreLabel(m.score_hint)}</td>
                      <td className="model-switch-cell">
                        {active ? (
                          <Badge tone="ok">active</Badge>
                        ) : m.id === recommended ? (
                          <>
                            <Badge tone="info">recommended</Badge>{" "}
                            <button
                              className="btn btn-sm"
                              onClick={() => { setPick(m); setPw(""); }}
                            >
                              Switch
                            </button>
                          </>
                        ) : (
                          <button
                            className="btn btn-sm"
                            onClick={() => {
                              setPick(m);
                              setPw("");
                            }}
                          >
                            Switch
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <div className="pager">
            <span className="pager-info">
              Showing {Math.min(shownCount, models.length)} of {fmt(models.length)} matching{models.some((m) => m.pinnedActive) ? " (incl. pinned active)" : ""}
            {cat ? ` · catalogue has ${fmt(cat.count ?? 0)} ${freeOnly ? "free " : ""}models on ${provider}${q.trim() ? `, search “${q.trim()}” narrows it` : ""}` : ""}
            </span>
            {shownCount < models.length && (
              <button className="btn btn-sm" onClick={() => setShownCount((n) => n + 25)}>
                Show 25 more
              </button>
            )}
            {shownCount > 25 && (
              <button className="btn btn-sm btn-ghost" onClick={() => setShownCount(25)}>
                Show less
              </button>
            )}
          </div>
          </>
        ) : (
          <Empty>No models match “{q}”</Empty>
        )}
      </Card>

      <div className="grid grid-2" style={{ marginTop: 12 }}>
        <Card
          title="Active routing"
          sub="routing file (data/proxy_data)"
        >
          <KV
            rows={[
              ["Provider", <Badge tone="info">{activeProvider}</Badge>],
              ["Model", activeId],
              [
                "Written",
                rp.selected_at
                  ? absTime(rp.selected_at)
                  : rp.timestamp
                    ? absTime(rp.timestamp)
                    : "—",
              ],
              ["Force default", r.force_default_model ? "yes" : "no"],
              [
                "Context window",
                r.context_window ? `${fmt(r.context_window)} tokens` : "—",
              ],
              [
                "Max input",
                r.max_input_tokens ? `${fmt(r.max_input_tokens)} tokens` : "—",
              ],
            ]}
          />
          <div className="hint" style={{ marginTop: 12 }}>
            Same file and same restart path as{" "}
            <span className="mono">atlas switch</span>. The CLI and this page
            stay in sync because there is only one file.
          </div>
        </Card>

        <Card
          title="Observed usage"
          sub="parsed from the proxy log this session"
        >
          {usage.length ? (
            <table className="table">
              <thead>
                <tr>
                  <th>Model</th>
                  <th className="num">Requests</th>
                  <th className="num">Errors</th>
                  <th className="num">Rate</th>
                </tr>
              </thead>
              <tbody>
                {usage.map((m) => (
                  <tr key={m.model}>
                    <td className="mono" style={{ fontSize: 11 }}>
                      {m.model}
                    </td>
                    <td className="num">{fmt(m.requests)}</td>
                    <td className="num">{m.errors}</td>
                    <td
                      className="num"
                      style={{
                        color: m.error_rate > 5 ? "var(--bad)" : undefined,
                      }}
                    >
                      {m.error_rate}%
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Empty>No requests observed yet</Empty>
          )}
        </Card>
      </div>

      {pick && (
        <Modal
          title={`Switch to ${pick.id}`}
          onClose={() => setPick(null)}
          actions={
            <>
              <button className="btn" onClick={() => setPick(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !pw}
                onClick={doSwitch}
              >
                {busy ? "Switching…" : "Switch & restart"}
              </button>
            </>
          }
        >
          <p
            style={{
              fontSize: 12,
              color: "var(--text-2)",
              marginBottom: 12,
            }}
          >
            Writes the routing file with provider{" "}
            <strong>{pick.provider || provider}</strong> and model{" "}
            <strong>{pick.id}</strong>, then restarts the proxy. In-flight
            requests are dropped; every harness uses the new model from
            its next message. You can switch back (Undo) any time.
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}
    </>
  );
}
