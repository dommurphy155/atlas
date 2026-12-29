import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage, type KeyPage, type KeyProviderInfo } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import {
  Card,
  PageHead,
  Badge,
  Empty,
  Modal,
  PasswordField,
  LoadError,
  StaleBanner,
  Bar,
  fmt,
  secs,
} from "../components/ui";
import { useToast } from "../components/Toast";
import ProxyAction from "../components/ProxyAction";
import ProviderLogo from "../components/ProviderLogo";
import { onDrill } from "../lib/drilldown";
import { ChevronLeft, ChevronRight } from "lucide-react";

export type KeyPoolKey = {
  provider?: string;
  last4?: string;
  index: number;
  pool_index?: number | null;
  masked: string;
  fingerprint: string;
  enabled: boolean;
  state: string;
  in_flight: number;
  consecutive_errors: number;
  total_requests: number;
  total_errors: number;
  last_status: number | null;
  last_latency_ms: number | null;
  cooldown_remaining_s: number;
};

const stateTone = (s: string): "ok" | "warn" | "bad" | "muted" => {
  if (!s) return "muted";
  if (s.startsWith("HEALTHY")) return "ok";
  if (s === "COOLING") return "warn";
  if (s === "SUSPENDED" || s === "DISABLED") return "bad";
  return "muted";
};

export default function Keypool({ go: _go }: { go: (p: string) => void }) {
  const [d, setD] = useState<KeyPage | null>(null);
  const [err, setErr] = useState("");
  const [q, setQ] = useState("");
  const [debouncedQ, setDebouncedQ] = useState("");
  useEffect(() => {
    const t = setTimeout(() => { setDebouncedQ(q); setPage(0); }, 300);
    return () => clearTimeout(t);
  }, [q]);
  // Drill-down in: Live/Analytics key link lands here searching #pool.
  useEffect(() => onDrill("keypool", (intent) => {
    setQ(intent.q ?? "");
    setDebouncedQ(intent.q ?? "");
    setFilter("all");
    setPage(0);
    setSel(new Set());
    setModal(null);
    setTarget(null);
  }), []);
  const [filter, setFilter] = useState<"all" | "healthy" | "cooling" | "suspended" | "disabled">("all");
  const [sel, setSel] = useState<Set<string>>(new Set());
  const [modal, setModal] = useState<null | "import" | "import-file" | "remove" | "toggle" | "bulk">(null);
  const [pw, setPw] = useState("");
  const [bulk, setBulk] = useState("");
  const [filePath, setFilePath] = useState("");
  const [target, setTarget] = useState<KeyPoolKey | null>(null);
  // Selected provider pool. "" = not picked yet: first load returns the
  // active runtime provider's pool plus the full catalogue, then we pin
  // the selection to the active provider (if it has a pool at all).
  const [provider, setProvider] = useState("");
  const pickedProvider = useRef(false);
  const selectProvider = (key: string) => {
    pickedProvider.current = true;
    setProvider(key);
    setPage(0);
    setSel(new Set());
    setQ("");
    setDebouncedQ("");
    setFilter("all");
    setModal(null);
    setTarget(null);
  };
  const [busy, setBusy] = useState(false);
  const toast = useToast();

  const [page, setPage] = useState(0);
  const PAGE = 25;

  // Generation guard (Models.tsx catSeq pattern): a slow page-N response
  // must not overwrite page N+1 after a fast pager click.
  const loadSeq = useRef(0);
  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      // Search/filter run on the server across the WHOLE pool, then
      // paginate — page-local search hid keys on other pages.
      const r = await api.keysPage(page * PAGE, PAGE, debouncedQ.trim(),
        filter === "all" ? "" : filter, provider);
      if (seq !== loadSeq.current) return;
      setD(r);
      if (!pickedProvider.current && (r.providers || []).length) {
        // Pin to the active provider; if it has no pool here (local),
        // land on the first catalogue provider instead of an empty pool
        // wearing another provider's name.
        const cat = r.providers || [];
        setProvider(cat.some((x) => x.key === r.active_provider)
          ? (r.active_provider as string)
          : cat[0].key);
      }
      setErr("");
    } catch (e: unknown) {
      if (seq === loadSeq.current) setErr(errorMessage(e));
    }
  }, [page, debouncedQ, filter, provider]);
  usePolling(load, 6000);
  // Page changes fetch now (the pager otherwise appeared broken for up to
  // one 6s poll interval). `load` identity tracks `page`. Mount is
  // skipped: usePolling's immediate first tick already fetches.
  const firstLoad = useRef(true);
  useEffect(() => {
    if (firstLoad.current) { firstLoad.current = false; return; }
    void load();
  }, [load]);

  const rows: KeyPoolKey[] = d?.keys || [];
  const shown = rows;

  async function act(fn: () => Promise<unknown>, okMsg: string) {
    setBusy(true);
    try {
      await fn();
      toast(okMsg);
      setModal(null);
      setPw("");
      setBulk("");
      setSel(new Set());
      await load();
    } catch (e: unknown) {
      toast(errorMessage(e), "bad");
    } finally {
      setBusy(false);
    }
  }

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d) return <div className="skeleton" style={{ height: 400 }} />;

  const providers: KeyProviderInfo[] = d.providers || [];
  const selected =
    providers.find((x) => x.key === provider) ||
    providers.find((x) => x.active) ||
    providers[0];
  const selProvider = selected?.key || provider;
  const selLabel = selected?.label || selProvider || "provider";
  const isActive = !!selected?.active;
  const keyless = !!selected && !selected.requires_key;
  const allTotal = providers.reduce((n, x) => n + x.total, 0);
  const allEnabled = providers.reduce((n, x) => n + x.enabled, 0);
  const p = d.pool || { total: 0, enabled: 0, disabled: 0 };
  const matched = d.page?.matched ?? p.total;
  const searching = !!debouncedQ.trim() || filter !== "all";
  const s = d.summary || {};
  // Proxy down => states are UNKNOWN because health cannot be read,
  // not because keys broke; strip shows unknown, not 0% healthy.
  const proxyDown = d.proxy_reachable === false;
  // Live health exists only for the active provider's pool.
  const healthKnown = isActive && !keyless && !proxyDown;
  const healthFoot = keyless ? "no key needed"
    : !isActive ? "active provider only"
    : proxyDown ? "proxy down" : null;

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="API Keys"
        sub={`${fmt(allTotal)} keys across ${providers.length} providers · ${fmt(allEnabled)} enabled · showing ${selLabel}${isActive ? " (active)" : ""}`}
        actions={
          <>
            <button
              className="btn btn-primary"
              disabled={keyless}
              title={keyless ? `${selLabel} needs no API key` : undefined}
              onClick={() => {
                setModal("import");
                setPw("");
              }}
            >
              Add {selLabel} key
            </button>
            <button
              className="btn"
              disabled={keyless}
              title={keyless ? `${selLabel} needs no API key` : undefined}
              onClick={() => {
                setModal("import-file");
                setPw("");
                setFilePath("");
              }}
            >
              From file
            </button>
            <button
              className="btn"
              disabled={!sel.size || keyless}
              onClick={() => {
                setModal("bulk");
                setPw("");
              }}
            >
              Bulk ({sel.size})
            </button>
          </>
        }
      />

      {proxyDown && isActive && !keyless && (
        <div className="statusbar" style={{ marginBottom: 12 }}>
          <span className="dot" style={{ background: "var(--bad)" }} />
          <span className="status-name">
            The proxy is down, so key health is unknown — the counts below
            are what is configured on disk.
          </span>
          <span className="grow" />
          <ProxyAction action="start" onDone={() => void load()} />
        </div>
      )}

      <Card
        title="Providers"
        sub="keys for every provider, not just the active one — pick a provider to view or add its keys"
        style={{ marginBottom: 16 }}
      >
        {([
          ["free", "FREE"],
          ["no_api_key", "NO KEY"],
          ["paid", "PAID — billed to your account with that provider"],
        ] as const).map(([tier, heading]) => {
          const group = providers.filter((x) => x.tier === tier);
          if (!group.length) return null;
          return (
            <div key={tier} style={{ marginBottom: 12 }}>
              <div className="strip-label" style={{ marginBottom: 6 }}>{heading}</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                {group.map((x) => {
                  const on = x.key === selProvider;
                  return (
                    <button
                      key={x.key}
                      type="button"
                      aria-pressed={on}
                      onClick={() => selectProvider(x.key)}
                      style={{
                        display: "flex", alignItems: "center", gap: 8,
                        padding: "6px 10px 6px 6px", cursor: "pointer",
                        borderRadius: "var(--r-2)", textAlign: "left",
                        border: `1px solid ${on ? "var(--accent)" : "var(--border)"}`,
                        background: on ? "var(--accent-wash)" : "var(--surface-2)",
                        color: "var(--text)", fontFamily: "inherit",
                      }}
                    >
                      <ProviderLogo providerKey={x.key} label={x.label} size={18} />
                      <span>
                        <span style={{ display: "flex", alignItems: "center", gap: 6, fontWeight: 600, fontSize: 13 }}>
                          {x.label}
                          {x.active && <Badge tone="ok">active</Badge>}
                        </span>
                        <span style={{ display: "block", fontSize: 11.5, color: "var(--text-3)" }}>
                          {!x.requires_key
                            ? "no key needed"
                            : x.total
                              ? `${fmt(x.enabled)} enabled · ${fmt(x.total)} keys`
                              : "no keys yet"}
                        </span>
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          );
        })}
      </Card>

      <div className="strip" style={{ gridTemplateColumns: "repeat(auto-fit,minmax(155px,1fr))" }}>
        {[
          [`${selLabel} keys`, fmt(p.total), keyless ? "no key needed" : `${fmt(p.enabled)} enabled · ${fmt(p.disabled)} disabled`],
          ["Healthy", healthKnown ? fmt(s.healthy ?? 0) : "—", healthFoot ?? (p.total ? `${Math.round(((s.healthy ?? 0) / p.total) * 100)}% of pool` : "—")],
          ["Cooling", healthKnown ? fmt(s.cooling ?? 0) : "—", healthFoot ?? "waiting out cooldown"],
          ["Suspended", healthKnown ? fmt(s.suspended ?? 0) : "—", healthFoot ?? "needs attention"],
          ["In flight", healthKnown ? fmt(s.in_flight ?? 0) : "—", healthFoot ?? "requests running now"],
          ["Showing", `${shown.length}`, searching
            ? `of ${fmt(matched)} matching · page ${page + 1}/${Math.max(1, Math.ceil(matched / PAGE))}`
            : `of ${fmt(p.total)} · page ${page + 1}/${Math.max(1, Math.ceil(p.total / PAGE))}`],
        ].map(([l, v, foot]) => (
          <div className="strip-item" key={l}>
            <div className="strip-label">{l}</div>
            <div className="strip-value">{v}</div>
            <div className="strip-foot">{foot}</div>
          </div>
        ))}
      </div>

      <Card
        title="Pool health"
        sub={keyless ? `${selLabel} needs no key` : !isActive ? `${selLabel} is not the active provider` : proxyDown ? "proxy down" : "share of the pool by state"}
        style={{ marginBottom: 16 }}
      >
        {keyless ? (
          <div className="hint">
            {selLabel} runs keyless — there is no key pool and nothing to add.
          </div>
        ) : !isActive ? (
          <div className="hint">
            Live health is only measured for the active provider. The{" "}
            {selLabel} keys below are what is configured on disk; they join
            the pool when {selLabel} becomes active.
          </div>
        ) : proxyDown ? (
          <div className="hint">
            Start the proxy above to read live health (dashes are not zero).
          </div>
        ) : (
          <Bar
            segments={[
              { label: "Healthy", value: s.healthy ?? 0, color: "var(--ok)" },
              { label: "Cooling", value: s.cooling ?? 0, color: "var(--warn)" },
              { label: "Suspended", value: s.suspended ?? 0, color: "var(--bad)" },
            ]}
          />
        )}
      </Card>

      <Card
        title={`${selLabel} keys`}
        sub={keyless
          ? `${selLabel} needs no API key`
          : `${PAGE} per page · search and filters cover all ${fmt(p.total)} ${selLabel} keys · masked, last 4 shown`}
      >
        <div className="toolbar">
          <input
            className="input"
            style={{ width: 240 }}
            placeholder="Search all keys: masked / fingerprint / #pool"
            aria-label="Search all keys"
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
          <div className="seg" role="group" aria-label="Key state filter">
            {(["all", "healthy", "cooling", "suspended", "disabled"] as const).map((f) => (
              <button
                key={f}
                className={filter === f ? "on hot" : ""}
                aria-pressed={filter === f}
                disabled={!healthKnown && f !== "all" && f !== "disabled"}
                title={!healthKnown && f !== "all" && f !== "disabled" ? (healthFoot ?? "Health filters unavailable") : undefined}
                onClick={() => { setFilter(f); setPage(0); }}
              >
                {f}
              </button>
            ))}
          </div>
          <span className="spacer" />
          <span className="card-sub">
            {sel.size ? `${sel.size} selected`
              : searching ? `${fmt(matched)} matching`
              : `${shown.length} shown`}
          </span>
        </div>
        {shown.length ? (
          <div className="table-wrap">
            <table className="table stack-table">
              <thead>
                <tr>
                  <th style={{ width: 24 }} />
                  <th>Key</th>
                  <th>State</th>
                  <th className="usage-cell">Usage</th>
                  <th className="num col-hide-sm">Errors</th>
                  <th className="num col-hide-sm">Last</th>
                  <th className="num col-hide-sm">Latency</th>
                  <th style={{ textAlign: "right" }}>Actions</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((k) => {
                  const maxReq = Math.max(1, ...shown.map((x) => x.total_requests));
                  return (
                  <tr key={k.fingerprint}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`Select key ${k.masked}`}
                        checked={sel.has(k.fingerprint)}
                        onChange={(e) => {
                          const n = new Set(sel);
                          e.target.checked ? n.add(k.fingerprint) : n.delete(k.fingerprint);
                          setSel(n);
                        }}
                      />
                    </td>
                    <td data-label="Key">
                      <div className="mono" style={{ fontSize: 12 }}>
                        <span className="key-mask" title={k.masked}>{k.masked}</span>
                      </div>
                      <div className="mono" style={{ fontSize: 11.5, color: "var(--text-3)" }}>
                        {isActive && k.pool_index !== null && k.pool_index !== undefined ? (
                          <button type="button" className="row-link mono" title={`Show only key #${k.pool_index}`}
                            onClick={() => { setQ(`#${k.pool_index}`); setPage(0); }}>pool #{k.pool_index}</button>
                        ) : null}{isActive && k.pool_index != null ? " · " : ""}line {k.index} · {k.fingerprint.slice(0, 10)}
                        {k.in_flight ? ` · ${k.in_flight} in flight` : ""}
                        {k.cooldown_remaining_s ? ` · cools ${Math.ceil(k.cooldown_remaining_s)}s` : ""}
                      </div>
                    </td>
                    <td data-label="State">
                      <Badge tone={k.enabled && !isActive ? "muted" : stateTone(k.state)}>
                        {k.enabled && !isActive ? "configured" : k.state}
                      </Badge>
                    </td>
                    <td className="usage-cell" data-label="Usage">
                      <span className="mono" style={{ fontSize: 11.5 }}>{fmt(k.total_requests)} req</span>
                      <div className="usage-bar" aria-hidden="true">
                        <div className="usage-fill" style={{ width: `${Math.max(2, (k.total_requests / maxReq) * 100)}%` }} />
                      </div>
                    </td>
                    <td className="num" data-label="Errors">
                      {k.total_errors ? (
                        <span style={{ color: "var(--bad)" }}>{k.total_errors}</span>
                      ) : (
                        "0"
                      )}
                    </td>
                    <td className="num" data-label="Last status">{k.last_status ?? "—"}</td>
                    <td className="num" data-label="Latency">
                      {secs(k.last_latency_ms)}
                    </td>
                    <td data-label="Actions">
                      <div className="row tight" style={{ justifyContent: "flex-end" }}>
                        <button
                          className="btn btn-sm btn-ghost"
                          onClick={() => {
                            setTarget(k);
                            setModal("toggle");
                            setPw("");
                          }}
                        >
                          {k.enabled ? "Disable" : "Enable"}
                        </button>
                        <button
                          className="btn btn-sm btn-danger"
                          onClick={() => {
                            setTarget(k);
                            setModal("remove");
                            setPw("");
                          }}
                        >
                          Remove
                        </button>
                      </div>
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty>
            {keyless ? (
              <>{selLabel} needs no API key — pick another provider above to manage its keys.</>
            ) : p.total === 0 && !debouncedQ.trim() && filter === "all" ? (
              <>
                No {selLabel} keys yet.{" "}
                <button type="button" className="row-link"
                  onClick={() => { setModal("import"); setPw(""); }}>
                  Add a {selLabel} key
                </button>
              </>
            ) : !healthKnown && filter !== "all" && filter !== "disabled"
              ? `“${filter}” can’t be known for ${selLabel} right now (${healthFoot ?? "no live health"}) — this is not 0 ${filter} keys. `
              : <>No {selLabel} keys match{debouncedQ.trim() ? ` “${debouncedQ.trim()}”` : filter !== "all" ? ` the “${filter}” filter` : ""} in the whole pool.{" "}</>}
            {!keyless && p.total > 0 && (
              <button type="button" className="row-link"
                onClick={() => { setQ(""); setDebouncedQ(""); setFilter("all"); setPage(0); }}>
                Clear search
              </button>
            )}
          </Empty>
        )}
        <div className="pager">
          <span className="pager-info">
            Page {page + 1} of {Math.max(1, Math.ceil(matched / PAGE))} · keys {matched ? page * PAGE + 1 : 0}–{Math.min(matched, (page + 1) * PAGE)} of {fmt(matched)}{searching ? " matching" : ""}
          </span>
          <button className="btn btn-sm" disabled={page === 0} onClick={() => setPage(0)}>First</button>
          <button className="btn btn-sm" disabled={page === 0} aria-label="Previous page" onClick={() => setPage((n) => n - 1)}>
            <ChevronLeft size={14} strokeWidth={1.75} aria-hidden="true" /> Prev
          </button>
          <button className="btn btn-sm" disabled={(page + 1) * PAGE >= matched} aria-label="Next page" onClick={() => setPage((n) => n + 1)}>
            Next <ChevronRight size={14} strokeWidth={1.75} aria-hidden="true" />
          </button>
          <button className="btn btn-sm" disabled={(page + 1) * PAGE >= matched} onClick={() => setPage(Math.max(0, Math.ceil(matched / PAGE) - 1))}>Last</button>
        </div>
      </Card>

      {modal === "import" && (
        <Modal
          title={`Add ${selLabel} key`}
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !bulk.trim() || !pw}
                onClick={() =>
                  act(
                    () =>
                      api.importKeys(
                        bulk.split(/[\s,]+/).filter(Boolean),
                        pw,
                        selProvider,
                      ),
                    `${selLabel} key added`,
                  )
                }
              >
                {busy ? "Importing…" : "Import"}
              </button>
            </>
          }
        >
          <div className="field">
            <label htmlFor="keypool-import-keys">{selLabel} keys — one per line, or comma separated</label>
            <textarea
              id="keypool-import-keys"
              className="input mono"
              rows={8}
              value={bulk}
              onChange={(e) => setBulk(e.target.value)}
              placeholder={selected?.key_prefix ? `${selected.key_prefix}…` : "paste key"}
            />
            <div className="hint">
              Saved to {selLabel}&rsquo;s own key file
              {isActive ? " (the active provider)" : " — it takes effect when " + selLabel + " becomes active"}.
              Duplicates are skipped; keys are appended, never overwritten.
              {selected?.tier === "paid" && (
                <> {selLabel} is a PAID provider — usage is billed to your {selLabel} account.</>
              )}
            </div>
          </div>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}

      {modal === "import-file" && (
        <Modal
          title={`Import ${selLabel} keys from a file`}
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !filePath.trim() || !pw}
                onClick={() =>
                  act(
                    () => api.importKeyFile(filePath.trim(), pw, selProvider),
                    `${selLabel} keys imported from file`,
                  )
                }
              >
                {busy ? "Importing…" : "Import"}
              </button>
            </>
          }
        >
          <div className="field">
            <label>Path on the server</label>
            <input
              className="input mono"
              value={filePath}
              onChange={(e) => setFilePath(e.target.value)}
              placeholder="~/keys.txt"
            />
            <div className="hint">
              One key per line; <span className="mono">#</span> comments and blank
              lines are ignored. Must be under the repo or your home directory.
              Duplicates are skipped — the file is appended, never overwritten.
            </div>
          </div>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}

      {modal === "remove" && target && (
        <Modal
          title={`Remove ${selLabel} key ${target.masked}`}
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className="btn btn-danger"
                disabled={busy || !pw}
                onClick={() =>
                  act(
                    () => api.removeKey(target.fingerprint, pw, selProvider),
                    "Key removed",
                  )
                }
              >
                Remove permanently
              </button>
            </>
          }
        >
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            This deletes the key from the key file and retires it. It cannot be
            undone without the original value.
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}

      {modal === "toggle" && target && (
        <Modal
          title={`${target.enabled ? "Disable" : "Enable"} ${selLabel} key ${target.masked}`}
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !pw}
                onClick={() =>
                  act(
                    () => api.toggleKey(target.fingerprint, !target.enabled, pw, selProvider),
                    target.enabled ? "Key disabled" : "Key enabled",
                  )
                }
              >
                {target.enabled ? "Disable" : "Enable"}
              </button>
            </>
          }
        >
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            {target.enabled
              ? "The key is commented out of the key file. The running proxy keeps using it until restart."
              : "The key is uncommented and rejoins the pool on next proxy restart."}
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}

      {modal === "bulk" && (
        <Modal
          title={`Bulk action on ${sel.size} keys`}
          onClose={() => setModal(null)}
          actions={
            <>
              <button className="btn" onClick={() => setModal(null)}>
                Cancel
              </button>
              <button
                className="btn"
                disabled={busy || !pw}
                onClick={async () => {
                  await act(
                    () => api.bulkToggle([...sel], false, pw, selProvider),
                    "Keys disabled",
                  );
                }}
              >
                Disable
              </button>
              <button
                className="btn btn-primary"
                disabled={busy || !pw}
                onClick={async () => {
                  await act(
                    () => api.bulkToggle([...sel], true, pw, selProvider),
                    "Keys enabled",
                  );
                }}
              >
                Enable
              </button>
            </>
          }
        >
          <p style={{ fontSize: 12, color: "var(--text-2)", marginBottom: 12 }}>
            Applies to {sel.size} selected keys. Takes effect on next proxy
            restart.
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}
    </>
  );
}
