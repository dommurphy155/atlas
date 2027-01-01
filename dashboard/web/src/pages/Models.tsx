import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, errorMessage, type ProvidersResult, type ModelCatalogue, type AnalyticsModel } from "../lib/api";
import ModelsLocalPanel from "./ModelsLocalPanel";
import {
  Badge,
  Empty,
  Modal,
  LoadError,
  fmt,
} from "../components/ui";
import ProviderLogo from "../components/ProviderLogo";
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

const TIERS = [
  ["free", "Free"],
  ["no_api_key", "No key"],
  ["paid", "Paid · billed"],
  ["local", "Local"],
] as const;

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
  const [localStatus, setLocalStatus] = useState("");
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
      const res = await api.switchModel(pick.provider || provider, pick.id, "");
      toast(`Switched to ${pick.id} — ${res.hot_switched ? "hot-applied" : "proxy restarted"}`);
      setUndo(
        prevProvider && prevModel && prevModel !== pick.id
          ? { provider: prevProvider, model: prevModel }
          : null,
      );
      setPick(null);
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
  const activeId = base.active?.model || base.resolved?.default_model;
  const activeProvider = base.active?.provider || base.resolved?.provider;
  const activeLabel =
    (base.providers || []).find((p) => p.key === activeProvider)?.label || activeProvider;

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
    <div className="mdl">
      <style>{MODELS_CSS}</style>

      {/* Compact header: title, what's actually running, refresh. */}
      <div className="mdl-head">
        <h1 className="mdl-title">Models</h1>
        <div className="mdl-active" title={activeId ? `${activeLabel} · ${activeId}` : undefined}>
          {activeProvider && (
            <ProviderLogo providerKey={activeProvider} label={activeLabel || "?"} size={15} />
          )}
          <span className="mdl-active-provider">{activeLabel}</span>
          <span className="mdl-active-model mono">{activeId || "—"}</span>
          <Badge tone="ok">active</Badge>
        </div>
        <button
          className="btn btn-sm mdl-refresh"
          disabled={loading}
          onClick={() => loadCat(provider, true, freeOnly)}
        >
          {loading ? "Fetching…" : "Refresh catalogue"}
        </button>
      </div>

      {undo && (
        <div className="model-picker-undo mdl-undo" role="status">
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
              }}
          >
            Undo switch
          </button>
        </div>
      )}

      {/* Provider selector: grouped pills, browse-only until Switch. */}
      <div className="mdl-providers">
        {TIERS.map(([tier, heading]) => {
          const ps = (base.providers || []).filter((p) => (p.tier || p.category) === tier);
          if (!ps.length) return null;
          return (
            <div className="mdl-tier" key={tier}>
              <span className={`mdl-tier-label${tier === "paid" ? " paid" : ""}`}>{heading}</span>
              <div className="mdl-pills" role="group"
                aria-label={`${heading} catalogue providers (browse only, does not switch)`}>
                {ps.map((p) => {
                  const st = providerState(p);
                  const selected = provider === p.key;
                  return (
                    <button
                      key={p.key}
                      type="button"
                      className={`mdl-pill${selected ? " on" : ""}${st.grey && !selected ? " grey" : ""}`}
                      aria-pressed={selected}
                      title={`${p.label}: ${st.sub}${p.description ? ` — ${p.description}` : ""}`}
                      onClick={() => { setProvider(p.key); if (tier === "paid") setFreeOnly(false); }}
                    >
                      <ProviderLogo providerKey={p.key} label={p.label} />
                      <span className="mdl-pill-label">{p.label}</span>
                      <span aria-hidden className="mdl-dot"
                        style={{ background: st.dot,
                          border: st.dot === "transparent" ? "1px solid var(--text-3)" : "none" }} />
                      {p.key === activeProvider && <Badge tone="ok">active</Badge>}
                    </button>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>

      {/* Search / sort / free-all, one inline toolbar. */}
      <div className="mdl-toolbar">
        <input
          className="input mdl-search"
          placeholder={`Search ${selectedMeta?.label || provider} models`}
          aria-label="Search models"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <select className="input mdl-sort" aria-label="Sort models" value={sort}
          onChange={(e) => setSort(e.target.value)}>
          <option value="recommended">Recommended</option>
          <option value="cheapest">Cheapest</option>
          <option value="context">Biggest context</option>
          <option value="errors">Lowest observed error</option>
        </select>
        {!selectedPaid && (
          <div className="seg" role="group" aria-label="Price filter">
            <button className={freeOnly ? "on hot" : ""} aria-pressed={freeOnly}
              onClick={() => setFreeOnly(true)}>free</button>
            <button className={!freeOnly ? "on" : ""} aria-pressed={!freeOnly}
              onClick={() => setFreeOnly(false)}>all</button>
          </div>
        )}
        <span className="mdl-count">
          {cat
            ? `${fmt(cat.count ?? 0)} ${selectedPaid ? "paid " : freeOnly ? "free " : ""}models · ${cat.source === "live" ? "live" : "cache"}${catAt ? ` ${clock(catAt)}` : ""}${loading ? " · refreshing…" : ""}`
            : loading ? "fetching…" : ""}
        </span>
      </div>

      {selectedPaid && (
        <div className="mdl-paid-note" role="note">
          Paid tier — switching bills usage to your {selectedMeta?.label} account.
        </div>
      )}

      {provider === "local" && (
        <ModelsLocalPanel onSwitched={loadBase} customForm={<>
          <div className="row" style={{ flexWrap: "wrap", gap: 8 }}>
            <input className="input" style={{ width: 280, maxWidth: "100%" }} placeholder="http://127.0.0.1:8000"
              aria-label="Local model URL" value={localUrl}
              onChange={(e) => setLocalUrl(e.target.value)} />
            <input className="input" style={{ width: 220, maxWidth: "100%" }} placeholder="model name"
              aria-label="Local model name" value={localModel}
              onChange={(e) => setLocalModel(e.target.value)} />
            <input className="input" style={{ width: 180, maxWidth: "100%" }} placeholder="API key (optional)"
              aria-label="Local API key (optional)" type="password" value={localKey}
              onChange={(e) => setLocalKey(e.target.value)} />
            <button className="btn" disabled={busy} onClick={async () => {
              setBusy(true); setLocalStatus("");
              try {
                const r = await api.testLocal(localUrl, localKey || undefined, undefined);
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
            <button className="btn" disabled={busy || !localUrl || !localModel} onClick={async () => {
              setBusy(true);
              try {
                await api.saveLocal(localUrl, localModel, localKey, "");
                toast(`Local model saved — ${localModel} via ${localUrl}`);
                await loadBase();
              } catch (e: unknown) { toast(errorMessage(e), "bad"); }
              finally { setBusy(false); }
            }}>Save &amp; switch to local</button>
            {localStatus && <span className="card-sub">{localStatus}</span>}
          </div>
        </>} />
      )}

      <div className="mdl-footnote" title={SCORE_EXPLAIN}>
        Prices $/1M tokens in / out · Score: ranked fit, not a benchmark winner
        {!freeOnly && cat && (cat.count ?? 0) <= 12
          ? " · full cached catalogue — Refresh to refetch paid models too"
          : ""}
      </div>

      {catError && (
        <div className="form-error mdl-error" role="alert">
          <span>
            Catalogue failed for {provider}: {catError.msg}
            {cat ? ` — showing last good${catAt ? ` from ${clock(catAt)}` : ""}.` : ""}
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
          <table className="mdl-table">
            <thead>
              <tr>
                <th>Model</th>
                <th className="num mdl-col-hide">Context</th>
                <th className="num mdl-col-hide">Price</th>
                <th className="mdl-col-hide">Tools</th>
                <th aria-label="Switch" />
              </tr>
            </thead>
            <tbody>
              {models.slice(0, shownCount).map((m) => {
                const active = m.id === activeId && provider === activeProvider;
                const seen = usageById.get(m.id);
                const tools = toolLabel(m);
                const vision = (extra(m).modalities || []).includes("image");
                const price = m.is_free && !selectedPaid
                  ? "free"
                  : `${pricePerM(m.prompt_price)} / ${pricePerM(m.completion_price)}${selectedPaid ? " · PAID" : ""}`;
                return (
                  <tr key={m.id} className={active ? "mdl-row active" : "mdl-row"}>
                    <td className="mdl-cell-model">
                      <div className="mdl-model-name">
                        <span className="mdl-model-title">{m.name || m.id}</span>
                        {active && <Badge tone="ok">active</Badge>}
                        {!active && m.id === recommended && <Badge tone="info">recommended</Badge>}
                      </div>
                      <div className="mdl-model-id mono">{m.id}</div>
                      <div className="model-meta-sm">
                        {m.context} context · {price}
                        {tools && ` · ${tools}`}
                        {vision && " · vision"}
                        {seen && ` · ${seen.error_rate}% err (${fmt(seen.requests)} req)`}
                        {scoreLabel(m.score_hint) !== "—" && ` · score ${scoreLabel(m.score_hint)}`}
                      </div>
                      {(vision || seen || scoreLabel(m.score_hint) !== "—") && (
                        <div className="mdl-model-meta">
                          {vision && <span>vision</span>}
                          {seen && (
                            <span title={`${fmt(seen.requests)} requests · ${fmt(seen.errors)} errors in your proxy log this session`}
                              style={{ color: seen.error_rate > 20 ? "var(--bad)"
                                : seen.error_rate > 5 ? "var(--warn)" : undefined }}>
                              {seen.error_rate}% err · {fmt(seen.requests)} req
                            </span>
                          )}
                          {scoreLabel(m.score_hint) !== "—" && (
                            <span title={SCORE_EXPLAIN}>score {scoreLabel(m.score_hint)}</span>
                          )}
                        </div>
                      )}
                    </td>
                    <td className="num mdl-col-hide"
                      title={extra(m).context_length ? `${fmt(extra(m).context_length!)} tokens` : undefined}>
                      {m.context}
                    </td>
                    <td className="num mdl-col-hide">
                      {m.is_free && !selectedPaid ? (
                        <Badge tone="ok">free</Badge>
                      ) : (
                        <span className="mdl-price">
                          {pricePerM(m.prompt_price)} / {pricePerM(m.completion_price)}
                          {selectedPaid && <> <Badge tone="bad">PAID</Badge></>}
                        </span>
                      )}
                    </td>
                    <td className="mdl-col-hide">
                      {tools
                        ? <Badge tone={tools === "tools" ? "ok" : "muted"}>{tools}</Badge>
                        : <span className="mdl-dash" title="Provider catalogue does not report tool support">—</span>}
                    </td>
                    <td className="mdl-cell-switch">
                      {!active && (
                        <button className="btn btn-sm"
                          onClick={() => { setPick(m); }}>
                          Switch
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <div className="pager mdl-pager">
            <span className="pager-info">
              {Math.min(shownCount, models.length)} of {fmt(models.length)} matching
              {models.some((m) => m.pinnedActive) ? " (incl. pinned active)" : ""}
              {q.trim() ? ` · search “${q.trim()}”` : ""}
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
                disabled={busy}
                onClick={doSwitch}
              >
                {busy ? "Switching…" : "Switch model"}
              </button>
            </>
          }
        >
          <p className="mdl-modal-note">
            <strong>{pick.provider || provider}</strong> · <strong>{pick.id}</strong> —
            writes the routing file and hot-applies it; in-flight requests keep running.
          </p>
        </Modal>
      )}
    </div>
  );
}

/* Models-page-only styles (mdl- prefix; shared shell.css untouched so
   concurrent page work cannot collide). Tokens only — black/blue-purple
   Atlas theme, logos never recoloured. */
const MODELS_CSS = `
.mdl{min-width:0;max-width:100%}
.mdl-head{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px;min-width:0}
.mdl-title{font-size:var(--t-xl);font-weight:700;margin:0;flex:none}
.mdl-active{display:flex;align-items:center;gap:8px;min-width:0;flex:1 1 auto;
  padding:5px 10px 5px 6px;border:1px solid var(--accent-line,var(--border));
  border-radius:var(--r-pill);background:var(--accent-wash)}
.mdl-active-provider{font-weight:650;font-size:var(--t-sm);flex:none}
.mdl-active-model{font-size:12px;color:var(--text-2);min-width:0;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mdl-refresh{flex:none;margin-left:auto}
.mdl-undo{margin-bottom:12px}
.mdl-logo{display:inline-flex;align-items:center;justify-content:center;flex:none;
  width:26px;height:26px;border-radius:7px;background:var(--surface-2);
  border:1px solid var(--border-soft)}
.mdl-logo svg,.mdl-logo img{filter:none!important;display:block}
.mdl-logo-initial{font-weight:700;font-size:12px;color:var(--text-2)}
.mdl-providers{display:flex;flex-direction:column;gap:7px;margin-bottom:14px;min-width:0}
.mdl-tier{display:flex;align-items:center;gap:10px;min-width:0}
.mdl-tier-label{flex:0 0 92px;font-size:var(--t-2xs);font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;color:var(--text-3)}
.mdl-tier-label.paid{color:var(--bad)}
.mdl-pills{display:flex;flex-wrap:wrap;gap:6px;min-width:0}
.mdl-pill{display:inline-flex;align-items:center;gap:7px;padding:4px 10px 4px 5px;
  border:1px solid var(--border-soft);border-radius:var(--r-pill);
  background:var(--surface);color:var(--text-2);font:inherit;font-size:var(--t-sm);
  cursor:pointer;min-height:36px;max-width:100%}
.mdl-pill:hover{border-color:var(--border);color:var(--text)}
.mdl-pill.on{border-color:var(--accent-line,var(--accent));background:var(--accent-wash);color:var(--text)}
.mdl-pill.grey{opacity:.55}
.mdl-pill-label{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mdl-dot{width:7px;height:7px;border-radius:50%;flex:none}
.mdl-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;min-width:0}
.mdl-search{flex:1 1 180px;min-width:0}
.mdl-sort{flex:0 1 auto;min-width:0}
.mdl-count{margin-left:auto;font-size:var(--t-xs);color:var(--text-3);white-space:nowrap}
.mdl-paid-note{margin-bottom:10px;padding:7px 10px;border:1px solid var(--bad-wash);
  border-radius:var(--r-2);background:var(--bad-wash);color:var(--bad);font-size:var(--t-sm)}
.mdl-footnote{font-size:var(--t-xs);color:var(--text-3);margin-bottom:8px}
.mdl-error{margin-bottom:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mdl-table{width:100%;max-width:100%;border-collapse:collapse;table-layout:fixed;
  border:1px solid var(--border-soft);border-radius:var(--r-3);overflow:hidden;
  background:var(--surface)}
.mdl-table th{font-size:var(--t-2xs);font-weight:700;letter-spacing:.06em;
  text-transform:uppercase;color:var(--text-3);text-align:left;
  padding:8px 12px;border-bottom:1px solid var(--border-soft)}
.mdl-table td{padding:9px 12px;border-bottom:1px solid var(--border-soft);
  vertical-align:middle;min-width:0}
.mdl-table tbody tr:last-child td{border-bottom:none}
.mdl-table th.num,.mdl-table td.num{text-align:right}
.mdl-table th:nth-child(2){width:84px}
.mdl-table th:nth-child(3){width:132px}
.mdl-table th:nth-child(4){width:76px}
.mdl-table th:nth-child(5){width:88px}
.mdl-row:hover{background:var(--surface-2)}
.mdl-row.active{background:var(--accent-wash)}
.mdl-model-name{display:flex;align-items:center;gap:7px;min-width:0;flex-wrap:wrap}
.mdl-model-title{font-weight:600;font-size:var(--t-sm);overflow-wrap:anywhere}
.mdl-model-id{font-size:11.5px;color:var(--text-3);overflow-wrap:anywhere;margin-top:1px}
.mdl-model-meta{display:flex;gap:10px;flex-wrap:wrap;font-size:11.5px;
  color:var(--text-3);margin-top:2px}
.mdl-price{font-size:var(--t-sm);white-space:nowrap}
.mdl-dash{color:var(--text-3)}
.mdl-cell-switch{text-align:right}
.mdl-pager{margin-top:10px}
.mdl-modal-note{font-size:12px;color:var(--text-2);margin-bottom:12px;overflow-wrap:anywhere}
/* iPad portrait / narrow: context+price+tools fold into .model-meta-sm
   (shell.css shows it <=640px; widen that here so nothing overflows). */
@media (max-width:900px){
  .mdl .model-meta-sm{display:block}
  .mdl-model-meta{display:none}
  .mdl-col-hide{display:none}
  .mdl-table th:nth-child(5){width:84px}
}
@media (max-width:700px){
  .mdl-tier{align-items:flex-start;flex-direction:column;gap:5px}
  .mdl-tier-label{flex:none}
  .mdl-count{margin-left:0}
  .mdl-active{order:3;flex-basis:100%}
  .mdl-refresh{margin-left:auto}
}
`;
