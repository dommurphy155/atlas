import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage, type KeyPage } from "../lib/api";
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
import { onDrill } from "../lib/drilldown";
import { ChevronLeft, ChevronRight } from "lucide-react";

export type KeyPoolKey = {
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
        filter === "all" ? "" : filter);
      if (seq !== loadSeq.current) return;
      setD(r);
      setErr("");
    } catch (e: unknown) {
      if (seq === loadSeq.current) setErr(errorMessage(e));
    }
  }, [page, debouncedQ, filter]);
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

  const p = d.pool || { total: 0, enabled: 0, disabled: 0 };
  const matched = d.page?.matched ?? p.total;
  const searching = !!debouncedQ.trim() || filter !== "all";
  const s = d.summary || {};
  // Proxy down => states are UNKNOWN because health cannot be read,
  // not because keys broke; strip shows unknown, not 0% healthy.
  const proxyDown = d.proxy_reachable === false;

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="API Keys"
        sub={`${fmt(p.total)} keys on disk · ${fmt(p.enabled)} enabled · ${fmt(p.disabled)} disabled`}
        actions={
          <>
            <button
              className="btn"
              onClick={() => {
                setModal("import");
                setPw("");
              }}
            >
              Import keys
            </button>
            <button
              className="btn"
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
              disabled={!sel.size}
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

      {proxyDown && (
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

      <div className="strip" style={{ gridTemplateColumns: "repeat(auto-fit,minmax(155px,1fr))" }}>
        {[
          ["Total keys", fmt(p.total), `${fmt(p.enabled)} enabled · ${fmt(p.disabled)} disabled`],
          ["Healthy", proxyDown ? "—" : fmt(s.healthy ?? 0), proxyDown ? "proxy down" : p.total ? `${Math.round(((s.healthy ?? 0) / p.total) * 100)}% of pool` : "—"],
          ["Cooling", proxyDown ? "—" : fmt(s.cooling ?? 0), proxyDown ? "proxy down" : "waiting out cooldown"],
          ["Suspended", proxyDown ? "—" : fmt(s.suspended ?? 0), proxyDown ? "proxy down" : "needs attention"],
          ["In flight", proxyDown ? "—" : fmt(s.in_flight ?? 0), proxyDown ? "proxy down" : "requests running now"],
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
        sub={proxyDown ? "proxy down" : "share of the pool by state"}
        style={{ marginBottom: 16 }}
      >
        {proxyDown ? (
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
        title="Keys"
        sub={`${PAGE} per page · search and filters cover all ${fmt(p.total)} keys`}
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
                disabled={proxyDown && f !== "all" && f !== "disabled"}
                title={proxyDown && f !== "all" && f !== "disabled" ? "Health filters need the proxy running" : undefined}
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
                        {k.pool_index !== null && k.pool_index !== undefined ? (
                          <button type="button" className="row-link mono" title={`Show only key #${k.pool_index}`}
                            onClick={() => { setQ(`#${k.pool_index}`); setPage(0); }}>pool #{k.pool_index}</button>
                        ) : null}{k.pool_index != null ? " · " : ""}line {k.index} · {k.fingerprint.slice(0, 10)}
                        {k.in_flight ? ` · ${k.in_flight} in flight` : ""}
                        {k.cooldown_remaining_s ? ` · cools ${Math.ceil(k.cooldown_remaining_s)}s` : ""}
                      </div>
                    </td>
                    <td data-label="State">
                      <Badge tone={stateTone(k.state)}>{k.state}</Badge>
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
            {proxyDown && filter !== "all" && filter !== "disabled"
              ? `“${filter}” can’t be known while the proxy is down — this is not 0 ${filter} keys. `
              : <>No keys match{debouncedQ.trim() ? ` “${debouncedQ.trim()}”` : filter !== "all" ? ` the “${filter}” filter` : ""} in the whole pool.{" "}</>}
            <button type="button" className="row-link"
              onClick={() => { setQ(""); setDebouncedQ(""); setFilter("all"); setPage(0); }}>
              Clear search
            </button>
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
          title="Import keys"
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
                      ),
                    "Keys imported",
                  )
                }
              >
                {busy ? "Importing…" : "Import"}
              </button>
            </>
          }
        >
          <div className="field">
            <label htmlFor="keypool-import-keys">Keys — one per line, or comma separated</label>
            <textarea
              id="keypool-import-keys"
              className="input mono"
              rows={8}
              value={bulk}
              onChange={(e) => setBulk(e.target.value)}
              placeholder="sk-…"
            />
            <div className="hint">
              Duplicates are skipped. Keys are appended, never overwritten.
            </div>
          </div>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}

      {modal === "import-file" && (
        <Modal
          title="Import keys from a file"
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
                    () => api.importKeyFile(filePath.trim(), pw),
                    "Keys imported from file",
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
          title={`Remove ${target.masked}`}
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
                    () => api.removeKey(target.fingerprint, pw),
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
          title={`${target.enabled ? "Disable" : "Enable"} ${target.masked}`}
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
                    () => api.toggleKey(target.fingerprint, !target.enabled, pw),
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
                    () => api.bulkToggle([...sel], false, pw),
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
                    () => api.bulkToggle([...sel], true, pw),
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
