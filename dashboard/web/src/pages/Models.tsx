import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, errorMessage, type ProvidersResult, type ModelCatalogue, type AnalyticsModel } from "../lib/api";
import ModelsLocalPanel from "./ModelsLocalPanel";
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

// Catalogue prices are per-token; always show $/1M so rows compare.
const pricePerM = (v: number) =>
  !v ? "$0" : `$${(v * 1_000_000).toFixed(v * 1_000_000 < 0.1 ? 3 : 2)}`;
const clock = (ts: number) => new Date(ts).toLocaleTimeString([], { hour12: false });
// Runtime catalogue rows carry fields the shared type does not declare
// (context_length, modalities, and tool support if a provider sends it).
type RowExtra = {
  context_length?: number; modalities?: string[];
  supported_parameters?: string[]; tools?: boolean; tool_calling?: unknown;
};
const extra = (m: CatalogueModel) => m as CatalogueModel & RowExtra;
function toolLabel(m: CatalogueModel): string | null {
  const e = extra(m);
  if (e.tools === true || e.tool_calling === true) return "tools";
  if (Array.isArray(e.supported_parameters) && e.supported_parameters.includes("tools"))
    return "tools";
  // No tool flag is serialised today; "agentic" is a task hint, not proof.
  if ((m.tasks || []).includes("agentic")) return "agentic";
  return null;
}
type CatCacheEntry = { cat: ModelCatalogue; at: number };
type ProviderVisit = { ok: boolean; count?: number; error?: string; at: number };

export default function Models() {
  const [base, setBase] = useState<ProvidersResult | null>(null);
  const [usage, setUsage] = useState<AnalyticsModel[]>([]);
  const [err, setErr] = useState("");
  const [provider, setProvider] = useState("");
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(null);
  const [cat, setCat] = useState<ModelCatalogue | null>(null);
  const [catAt, setCatAt] = useState(0); // when shown catalogue was fetched
  const [catError, setCatError] = useState<{ msg: string; at: number } | null>(null);
  const catCache = useRef(new Map<string, CatCacheEntry>()); // last-good per provider+filter
  const [visits, setVisits] = useState<Record<string, ProviderVisit>>({});
  // Key pool is provider-scoped server-side: counts below are the ACTIVE
  // provider's only. providers() reports no per-provider key presence.
  const [keyPool, setKeyPool] = useState<{ total: number; enabled: number;
    healthy?: number; cooling?: number; suspended?: number } | null>(null);
  const [localInfo, setLocalInfo] = useState<{ count: number; loaded: number;
    running: boolean } | null>(null);
  const [sort, setSort] = useState("recommended");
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
      const [b, a, keys, local] = await Promise.allSettled([
        api.modelProviders(), api.analytics(), api.keys(1), api.localInstalled(),
      ]);
      if (b.status === "rejected") throw b.reason;
      setBase(b.value);
      // Land on the ACTIVE provider's catalogue so the running model
      // is in the list you first see (critic: active missing entirely).
      setProvider((cur) => cur || b.value.active?.provider || b.value.resolved?.provider || "openrouter");
      if (a.status === "fulfilled") setUsage(a.value.models || []);
      if (keys.status === "fulfilled")
        setKeyPool({ total: keys.value.pool?.total ?? 0,
          enabled: keys.value.pool?.enabled ?? 0,
          healthy: keys.value.summary?.healthy,
          cooling: keys.value.summary?.cooling,
          suspended: keys.value.summary?.suspended });
      if (local.status === "fulfilled")
        setLocalInfo({ count: local.value.count ?? local.value.models.length,
          loaded: local.value.models.filter((m) => m.loaded).length,
          running: !!(local.value.runtime?.running
            ?? local.value.runtime?.state === "running") });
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
    const cacheKey = `${p}|${free}`;
    // Show last-good instantly (with a refreshing chip) instead of a
    // blank box; a provider with no cache gets skeleton rows.
    const cached = catCache.current.get(cacheKey);
    if (cached) { setCat(cached.cat); setCatAt(cached.at); }
    else { setCat(null); setCatAt(0); }
    setCatError(null);
    setLoading(true);
    const fail = (msg: string) => {
      if (seq !== catSeq.current) return;
      setCatError({ msg, at: Date.now() });
      setVisits((v) => ({ ...v, [p]: { ok: false, error: msg, at: Date.now() } }));
      // Keep last-good on screen; only blank when there is none.
      if (!cached) setCat(null);
    };
    try {
      const r = await api.catalogue(p, refresh, free);
      if (seq !== catSeq.current) return;
      if (r.ok === false) { fail(r.error || "Catalogue fetch failed"); return; }
      const at = Date.now();
      catCache.current.set(cacheKey, { cat: r, at });
      setCat(r); setCatAt(at); setCatError(null);
      setVisits((v) => ({ ...v, [p]: { ok: true, count: r.count ?? r.models.length, at } }));
    } catch (e: unknown) {
      fail(errorMessage(e));
    } finally {
      if (seq === catSeq.current) setLoading(false);
    }
  }, [provider, freeOnly]);

  useEffect(() => { setShownCount(25); }, [q, provider, freeOnly, sort]);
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
    if (sort !== "recommended") {
      const pinned = ms.filter((m) => m.pinnedActive);
      const rest = ms.filter((m) => !m.pinnedActive);
      if (sort === "cheapest")
        rest.sort((a, b) => (a.prompt_price + a.completion_price)
          - (b.prompt_price + b.completion_price));
      else if (sort === "context")
        rest.sort((a, b) => (extra(b).context_length || 0)
          - (extra(a).context_length || 0));
      else if (sort === "errors") {
        const rate = (id: string) =>
          usage.find((u) => u.model === id)?.error_rate ?? -1;
        rest.sort((a, b) => rate(a.id) - rate(b.id));
      }
      ms = [...pinned, ...rest];
    }
    return ms;
  }, [cat, q, activeIdEarly, activeProviderEarly, provider, sort, usage]);
  const usageById = useMemo(
    () => new Map(usage.map((u) => [u.model, u])), [usage]);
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

  // Dot + sublabel per provider, from real signals only: the active
  // provider's key pool, catalogue results this session, local installs.
  // Non-active key presence is not reported by the API, so it says so.
  const providerState = (p: { key: string; tier?: string; category?: string;
    requires_key?: boolean }) => {
    const visit = visits[p.key];
    const authError = !!visit && !visit.ok
      && /api.?key|auth|401|403|unauthor|forbidden/i.test(visit.error || "");
    if (p.key === "local")
      return localInfo
        ? { dot: localInfo.loaded || localInfo.running ? "var(--ok)" : "var(--text-3)",
            sub: `${localInfo.count} installed${localInfo.loaded ? ` · ${localInfo.loaded} loaded` : ""}`,
            grey: localInfo.count === 0 }
        : { dot: "var(--text-3)", sub: "local", grey: false };
    if (p.key === activeProvider && p.requires_key && keyPool) {
      if (keyPool.total === 0)
        return { dot: "var(--bad)", sub: "active · no key — add key →", grey: true };
      const sick = (keyPool.cooling || 0) + (keyPool.suspended || 0);
      return { dot: sick ? "var(--warn)" : "var(--ok)",
        sub: `active · ${keyPool.enabled}/${keyPool.total} keys${keyPool.healthy !== undefined ? ` · ${keyPool.healthy} healthy` : ""}${sick ? ` · ${sick} cooling/suspended` : ""}`,
        grey: false };
    }
    if (authError)
      return { dot: "var(--bad)", sub: "no key — add key →", grey: true };
    if (visit && !visit.ok)
      return { dot: "var(--bad)", sub: "catalogue error", grey: false };
    if (!p.requires_key)
      return { dot: p.key === activeProvider || visit?.ok ? "var(--ok)" : "var(--text-3)",
        sub: `${p.key === activeProvider ? "active · " : ""}no key needed`, grey: false };
    if (visit?.ok)
      return { dot: "var(--ok)", sub: `${fmt(visit.count ?? 0)} models · key not reported`, grey: false };
    return { dot: "transparent", sub: p.key === activeProvider ? "active · needs key" : "needs key",
      grey: p.tier === "paid" };
  };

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
          ["Catalogue", cat ? `${fmt(cat.count ?? 0)} ${selectedPaid ? "paid " : freeOnly ? "free " : ""}models · ${provider}` : loading ? "fetching…" : "—"],
          ["Source", cat ? `${cat.source === "live" ? "live fetch" : "cache"}${catAt ? ` · ${clock(catAt)}` : ""}${loading ? " · refreshing…" : ""}` : loading ? "fetching…" : "—"],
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
            <select className="input" style={{ padding: "3px 6px", fontSize: 12 }}
              aria-label="Sort models" value={sort}
              onChange={(e) => setSort(e.target.value)}>
              <option value="recommended">Recommended</option>
              <option value="cheapest">Cheapest</option>
              <option value="context">Biggest context</option>
              <option value="errors">Lowest observed error</option>
            </select>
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
              <div className="row tight" role="group" style={{ flexWrap: "wrap" }}
                aria-label={`${heading} catalogue providers (browse only, does not switch)`}>
                {(base.providers || []).filter((p) => (p.tier || p.category) === tier).map((p) => {
                  const st = providerState(p);
                  const selected = provider === p.key;
                  return (
                    <button
                      key={p.key}
                      className={`btn btn-sm${selected ? " btn-primary" : ""}`}
                      aria-pressed={selected}
                      title={`${p.label}: ${st.sub}${p.description ? ` — ${p.description}` : ""}`}
                      style={{ display: "inline-flex", flexDirection: "column",
                        alignItems: "flex-start", gap: 1, padding: "5px 10px",
                        opacity: st.grey && !selected ? 0.55 : 1, textAlign: "left" }}
                      onClick={() => { setProvider(p.key); if (tier === "paid") setFreeOnly(false); }}
                    >
                      <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
                        <span aria-hidden style={{ width: 8, height: 8, borderRadius: "50%",
                          flex: "none", background: st.dot,
                          border: st.dot === "transparent" ? "1px solid var(--text-3)" : "none" }} />
                        {p.label}
                        {p.key === activeProvider && <Badge tone="ok">active</Badge>}
                      </span>
                      <span style={{ fontSize: 10.5, color: "var(--text-3)", paddingLeft: 14 }}>
                        {st.sub}
                      </span>
                    </button>
                  );
                })}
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
          <ModelsLocalPanel onSwitched={loadBase} customForm={<>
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
                  const r = await api.testLocal(localUrl, localKey || undefined, localPw || undefined);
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
          Prices $/1M tokens (in / out). Observed = your proxy log this
          session; “—” means no requests seen for that model.{" "}
          <details style={{ display: "inline" }}>
            <summary style={{ display: "inline", cursor: "pointer" }}>Score?</summary>{" "}
            {SCORE_EXPLAIN} “Recommended” = first row in Atlas’s ranked
            order (task fit, then score) — a starting pick, not a benchmark winner.
          </details>
          {!freeOnly && cat && (cat.count ?? 0) <= 12 && (
            <> Showing the full cached catalogue for {provider} — if
            this looks like only the free list, Refresh catalogue to
            refetch the paid models too.</>
          )}
        </div>
        {loading && cat && (
          <div className="hint" role="status" style={{ marginBottom: 8 }}>
            Refreshing {provider} catalogue — showing last good
            {catAt ? ` from ${clock(catAt)}` : ""} meanwhile.
          </div>
        )}
        {catError && (
          <div className="form-error" role="alert" style={{ marginBottom: 10,
            display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <span>
              Catalogue failed for {provider}: {catError.msg}
              {cat ? ` — showing last good catalogue${catAt ? ` from ${clock(catAt)}` : ""}.` : ""}
            </span>
            <button className="btn btn-sm" disabled={loading}
              onClick={() => void loadCat(provider, true, freeOnly)}>
              Retry
            </button>
          </div>
        )}
        {loading && !cat ? (
          <div aria-busy="true" aria-label={`Fetching ${provider} catalogue`}>
            <div className="card-sub" style={{ marginBottom: 8 }}>
              Fetching {provider} catalogue…
            </div>
            {[92, 78, 85, 70, 88, 64].map((w, i) => (
              <div key={i} className="skeleton"
                style={{ height: 34, marginBottom: 6, width: `${w}%` }} />
            ))}
          </div>
        ) : !cat ? (
          <Empty>
            No catalogue loaded for {provider}
            {catError ? " — retry above." : "."}
          </Empty>
        ) : models.length ? (
          <>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Model</th>
                  <th>Tasks</th>
                  <th className="num col-hide-sm">Context</th>
                  <th className="num col-hide-sm">In / out $/1M</th>
                  <th className="col-hide-sm">Tools</th>
                  <th className="num col-hide-sm" title="Error rate in your proxy log this session">Observed err</th>
                  <th className="num col-hide-sm" title={SCORE_EXPLAIN}>Score ⓘ</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {models.slice(0, shownCount).map((m) => {
                  const active =
                    m.id === activeId && provider === activeProvider;
                  const seen = usageById.get(m.id);
                  const tools = toolLabel(m);
                  const vision = (extra(m).modalities || []).includes("image");
                  return (
                    <tr key={m.id} className="model-row"
                      style={active ? { background: "var(--surface-2, rgba(224,123,57,0.08))" } : undefined}>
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
                          {m.context} context · {m.is_free && !selectedPaid ? "free" : `${pricePerM(m.prompt_price)} / ${pricePerM(m.completion_price)} per 1M${selectedPaid ? " · PAID" : ""}`}
                          {tools && ` · ${tools}`}
                          {vision && " · vision"}
                          {seen && ` · ${seen.error_rate}% err (${fmt(seen.requests)} req, your logs)`}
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
                      <td className="num col-hide-sm"
                        title={extra(m).context_length ? `${fmt(extra(m).context_length!)} tokens` : undefined}>
                        {m.context}
                      </td>
                      <td className="num col-hide-sm">
                        {m.is_free && !selectedPaid ? (
                          <Badge tone="ok">free</Badge>
                        ) : (
                          <>
                            {pricePerM(m.prompt_price)} / {pricePerM(m.completion_price)}
                            {selectedPaid && <> <Badge tone="bad">PAID</Badge></>}
                          </>
                        )}
                      </td>
                      <td className="col-hide-sm">
                        {tools
                          ? <Badge tone={tools === "tools" ? "ok" : "muted"}>{tools}</Badge>
                          : <span title="Provider catalogue does not report tool support">—</span>}
                        {vision && <> <Badge tone="muted">vision</Badge></>}
                      </td>
                      <td className="num col-hide-sm">
                        {seen ? (
                          <span title={`${fmt(seen.requests)} requests · ${fmt(seen.errors)} errors in your proxy log this session`}
                            style={{ color: seen.error_rate > 20 ? "var(--bad)"
                              : seen.error_rate > 5 ? "var(--warn)" : undefined }}>
                            {seen.error_rate}% · {fmt(seen.requests)} req
                          </span>
                        ) : <span title="No requests for this model in your proxy log this session">—</span>}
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
          <Empty>{q.trim() ? <>No models match “{q}”</> : <>Catalogue returned no models for {provider}</>}</Empty>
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
