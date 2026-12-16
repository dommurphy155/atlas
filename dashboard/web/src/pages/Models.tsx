import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, errorMessage, type ProvidersResult, type ModelCatalogue, type AnalyticsModel } from "../lib/api";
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
          ["Catalogue", cat ? `${fmt(cat.count ?? 0)} ${freeOnly ? "free " : ""}models · ${provider}` : "—"],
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
            <div className="seg" role="group" aria-label="Price filter">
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
            </div>
          </div>
        }
      >
        <div className="row" style={{ marginBottom: 12 }}>
          <div className="seg" role="group" aria-label="Catalogue provider (browse only, does not switch)">
            {(base.providers || []).map((p) => (
              <button
                key={p.key}
                className={provider === p.key ? "on hot" : ""}
                aria-pressed={provider === p.key}
                onClick={() => setProvider(p.key)}
              >
                {p.label}
              </button>
            ))}
          </div>
          <span className="card-sub">
            Browsing {(base.providers || []).find((p) => p.key === provider)?.label} catalogue
            {provider !== activeProvider
              ? ` — active model is on ${activeProvider}, switch tabs to see it marked`
              : " — active model is marked below"}
            . {(base.providers || []).find((p) => p.key === provider)?.description}
          </span>
        </div>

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
                          {m.context} context · {m.is_free ? "free" : `${price(m.prompt_price)} / ${price(m.completion_price)} tok`}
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
                        {m.is_free ? (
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
