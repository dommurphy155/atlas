import { useEffect, useRef, useState } from "react";
import { api, errorMessage, type LiveData, type LiveRequest, type LiveError } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { useLiveSocket } from "../lib/useLiveSocket";
import { Card, PageHead, Badge, Empty, KV, LoadError, StaleBanner, Modal, fmt, secs } from "../components/ui";
import { absTimeSec, relTime, shortDate } from "../lib/dates";
import { drillTo, onDrill } from "../lib/drilldown";

/** Failed includes terminal-status records with no completion line and
    long-open stalled ones — the old state==="failed" filter hid the 400. */
export const isFailed = (r: LiveRequest): boolean =>
  r.state === "failed" || r.state === "stalled" ||
  (r.state === "open" && typeof r.status === "number" && r.status >= 400
    && r.status !== 408 && r.status !== 429);

export const failureReason = (r: LiveRequest): string => {
  // Only failures get a "why": a done request can carry a retry note
  // in detail, and labelling that "Why it failed" lied (swarm3).
  if (!isFailed(r)) return "";
  if (r.detail) return r.detail;
  if (r.state === "stalled")
    return "No completion line ever arrived — the request stalled or the proxy died mid-flight.";
  if (typeof r.status === "number" && r.status >= 400)
    return `Upstream returned ${r.status} and no completion was logged.`;
  if (r.state === "failed")
    return "The proxy logged a terminal failure (✗) with no upstream status or error detail — check View in Logs for the surrounding lines.";
  return "This request never completed and no error detail was logged — check View in Logs.";
};

export default function Live({ go }: { go: (p: string) => void }) {
  const [d, setD] = useState<LiveData | null>(null);
  const [errs, setErrs] = useState<LiveError[]>([]);
  const [err, setErr] = useState("");
  const [q, setQ] = useState("");
  const [onlyErr, setOnlyErr] = useState(false);
  const [insp, setInsp] = useState<LiveRequest | null>(null);
  const [shownCount, setShownCount] = useState(50);
  const pendingInspect = useRef("");

  // Drill-down in: Overview error / Analytics model lands here filtered,
  // with the request inspector open when the row exists.
  useEffect(() => onDrill("live", (intent) => {
    // Reset ALL local filter state to the intent (swarm3): pages stay
    // mounted, so a previous q/failed/inspector silently narrowed
    // the next drill-down to nothing.
    setQ(intent.q ?? "");
    setOnlyErr(!!intent.failedOnly);
    setInsp(null);
    setShownCount(50);
    pendingInspect.current = intent.requestId ?? "";
  }), []);

  async function load() {
    try {
      const [l, e] = await Promise.all([api.live(), api.liveErrors()]);
      setD(l);
      setErrs(e.errors || []);
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }
  // WS-primary (Stage 4.7): topic frames carry the same snapshot REST
  // returns. The 30s poll is a safety net only (socket down / missed
  // frame), not the mechanism.
  useLiveSocket((topic, data) => {
    if (topic === "live") {
      const live = data as import("../lib/useLiveSocket").LiveTopicPayload;
      // A frame without proxy state must never erase the last known
      // one (that read as a false "proxy down" every tick).
      setD((prev) => ({ ...live, proxy: live.proxy ?? prev?.proxy }));
      setErrs(live.errors || []);
      setErr("");
    }
  });
  usePolling(load, 30000);

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d) return <div className="skeleton" style={{ height: 420 }} />;

  let reqs: LiveRequest[] = d.requests || [];
  if (onlyErr) reqs = reqs.filter(isFailed);
  if (pendingInspect.current && !insp) {
    const hit = (d.requests || []).find((r) => r.id === pendingInspect.current);
    if (hit) {
      pendingInspect.current = "";
      // Defer: setState during render of the same component.
      queueMicrotask(() => setInsp(hit));
    }
  }
  if (q.trim()) {
    const s = q.trim().toLowerCase();
    reqs = reqs.filter(
      (r) => [r.id, r.model, r.provider, r.detail, String(r.status ?? "")]
        .some((v) => (v || "").toLowerCase().includes(s)),
    );
  }
  const p = d.proxy ?? ({} as Partial<NonNullable<LiveData["proxy"]>>);
  const summary = d.summary || {};
  // Dead columns: when every row is provider-unknown / key #0 (older
  // log lines), drop the columns instead of repeating the lie.
  const allReqs = d.requests || [];
  const showProvider = allReqs.some((r) => r.provider && r.provider !== "unknown");
  const showKey = allReqs.some((r) => r.key_index != null && r.key_index !== 0);
  const newest = allReqs.reduce((m, r) => Math.max(m, r.ts || 0), 0);
  const proxyKnown = typeof p.reachable === "boolean";
  const stale = p.reachable === false || !!p.stale ||
    (newest > 0 && Date.now() / 1000 - newest > 900);

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Live Requests"
        sub={`${summary.total ?? 0} parsed · ${summary.failed ?? 0} failed · ${fmt(p.keys?.in_flight)} in flight${newest ? ` · newest ${relTime(newest)}` : ""}`}
      />

      {stale && (
        <div className="hint" role="status" style={{ marginBottom: 10 }}>
          {p.stale
            ? "Proxy probe just failed — showing the last good state while Atlas re-checks."
            : p.reachable
              ? "No recent requests."
              : proxyKnown
                ? "Proxy is down — this is history from the log, not live traffic."
                : "Proxy state unknown yet — waiting for the first check."}
          {newest ? ` Newest request ${relTime(newest)} (${shortDate(newest)}).` : ""}
        </div>
      )}
      <div className="strip">
        {[
          ["In flight", fmt(p.keys?.in_flight)],
          ["Keys healthy", p.reachable ? `${fmt(p.keys?.healthy)}/${fmt(p.keys?.total)}` : proxyKnown ? "unknown — proxy down" : "unknown yet"],
          ["Avg latency (log window)", secs(summary.avg_latency_ms)],
          ["Proxy", p.stale ? "re-checking…" : p.reachable ? "reachable" : proxyKnown ? "down" : "unknown"],
        ].map(([l, v]) => (
          <div className="strip-item" key={l}>
            <div className="strip-label">{l}</div>
            <div className="strip-value">{v}</div>
          </div>
        ))}
      </div>

      <Card
        title="Request stream"
        sub="assembled from the proxy log — no bodies retained"
        link={
          <div className="row tight" style={{ marginLeft: "auto" }}>
            <input
              className="input"
              style={{ width: 160, padding: "3px 8px", fontSize: 12 }}
              placeholder="filter id / model / provider / status"
              aria-label="Filter requests"
              value={q}
              onChange={(e) => setQ(e.target.value)}
            />
            <div className="seg" role="group" aria-label="Request state filter">
              <button
                className={!onlyErr ? "on" : ""}
                aria-pressed={!onlyErr}
                onClick={() => setOnlyErr(false)}
              >
                all
              </button>
              <button
                className={onlyErr ? "on hot" : ""}
                aria-pressed={onlyErr}
                onClick={() => setOnlyErr(true)}
              >
                failed
              </button>
            </div>
          </div>
        }
      >
        {reqs.length ? (
          <>
          <div className="table-wrap">
            <table className="table stack-table">
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Id</th>
                  <th>Model</th>
                  {showProvider && <th>Provider</th>}
                  {showKey && <th className="num">Key</th>}
                  <th className="num">Status</th>
                  <th className="num">Duration</th>
                  <th>State</th>
                </tr>
              </thead>
              <tbody>
                {reqs.slice(0, shownCount).map((r) => (
                  <tr
                    key={r.id}
                    style={{ cursor: "pointer" }}
                    onClick={() => setInsp(r)}
                  >
                    <td className="mono" data-label="Time" style={{ color: "var(--text-3)" }}
                      title={`${absTimeSec(r.ts)} · ${relTime(r.ts)}`}>
                      {shortDate(r.ts)}
                    </td>
                    <td className="mono" data-label="Id" style={{ fontSize: 12 }}>
                      <button
                        type="button"
                        className="row-link"
                        onClick={(e) => {
                          e.stopPropagation();
                          setInsp(r);
                        }}
                        aria-label={`Inspect request ${r.id}`}
                      >
                        {r.id}
                      </button>
                    </td>
                    <td className="mono" data-label="Model" style={{ fontSize: 12 }}>
                      {r.model || "—"}
                    </td>
                    {showProvider && (
                    <td data-label="Provider" style={{ color: "var(--text-3)" }}
                      title={r.format ? `Client format ${r.format}` : undefined}>
                      {r.provider && r.provider !== "unknown" ? r.provider : "—"}
                    </td>)}
                    {showKey && (
                    <td className="num" data-label="Key">
                      {r.key_index === null || r.key_index === undefined ? "—" : (
                        <button type="button" className="row-link"
                          title={`Open key #${r.key_index} in API Keys`}
                          onClick={(e) => {
                            e.stopPropagation();
                            drillTo({ page: "keypool", q: `#${r.key_index}` }, go);
                          }}>
                          #{r.key_index}
                        </button>
                      )}
                    </td>)}
                    <td className="num" data-label="Status">{r.status ?? "—"}</td>
                    <td className="num" data-label="Duration">
                      {secs(r.duration_ms)}
                    </td>
                    <td data-label="State">
                      <Badge
                        tone={
                          r.state === "done"
                            ? "ok"
                            : isFailed(r)
                              ? "bad"
                              : "muted"
                        }
                      >
                        {isFailed(r) && r.state === "open" ? "failed" : r.state}
                      </Badge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="pager">
            <span className="pager-info">
              Showing {Math.min(shownCount, reqs.length)} of {fmt(reqs.length)} requests
            </span>
            {shownCount < reqs.length && (
              <button className="btn btn-sm" onClick={() => setShownCount((n) => n + 50)}>
                Show 50 more
              </button>
            )}
            {shownCount > 50 && (
              <button className="btn btn-sm btn-ghost" onClick={() => setShownCount(50)}>
                Show less
              </button>
            )}
          </div>
          </>
        ) : (
          <Empty>
            {onlyErr
              ? "No failed requests in the current log window."
              : "No requests match"}
          </Empty>
        )}
      </Card>

      <Card title="Errors" sub={`latest upstream failures, grouped by request${errs[0]?.ts ? ` · newest ${relTime(errs[0].ts)}` : ""}`} style={{ marginTop: 12 }}>
        {errs.length ? (
          <div className="activity">
            {Object.values(errs.reduce((acc: Record<string, typeof errs[number] & { count: number }>, e) => {
              const k = `${e.id || ""}|${e.status ?? e.kind}|${(e.detail || "").replace(/attempt=\d+/g, "attempt=N")}`;
              if (acc[k]) acc[k].count += 1; else acc[k] = { ...e, count: 1 };
              return acc;
            }, {})).map((e, i) => (
              <div className="activity-row" key={i}>
                <Badge tone={e.kind === "error" ? "bad" : "warn"}>
                  {e.status ?? e.kind}{e.count > 1 ? ` ×${e.count}` : ""}
                </Badge>
                {e.id ? (
                  <button type="button" className="row-link mono"
                    title="Inspect this request"
                    onClick={() => {
                      setQ(e.id || "");
                      setOnlyErr(true);
                      pendingInspect.current = e.id || "";
                    }}>
                    {e.id}
                  </button>
                ) : (
                  <span className="mono" style={{ fontSize: 12 }}>—</span>
                )}
                <span
                  style={{
                    color: "var(--text-2)",
                    flex: 1,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {e.detail}
                </span>
                <span className="activity-time mono"
                  title={e.ts ? `${absTimeSec(e.ts)} · ${relTime(e.ts)}` : undefined}>
                  {e.ts ? shortDate(e.ts) : ""}
                </span>
              </div>
            ))}
          </div>
        ) : (
          <Empty>No errors recorded</Empty>
        )}
      </Card>

      {insp && (
        <Modal
          title={`Request ${insp.id}`}
          onClose={() => setInsp(null)}
          actions={
            <>
              <button className="btn" onClick={() => {
                setInsp(null);
                drillTo({ page: "logs", q: insp.id }, go);
              }}>
                View in Logs
              </button>
              {insp.key_index !== null && insp.key_index !== undefined && (
                <button className="btn" onClick={() => {
                  setInsp(null);
                  drillTo({ page: "keypool", q: `#${insp.key_index}` }, go);
                }}>
                  View key #{insp.key_index}
                </button>
              )}
              <button className="btn btn-primary" onClick={() => setInsp(null)}>
                Close
              </button>
            </>
          }
        >
            <KV
              rows={[
                ["Time", `${absTimeSec(insp.ts)} (${relTime(insp.ts)})`],
                ["Provider", insp.provider || "unknown (older log line)"],
                ["Client format", insp.format || "—"],
                ["Model", insp.model || "—"],
                ["Stream", insp.stream ? "yes" : "no"],
                ["Key index", insp.key_index ?? "—"],
                ["Status", insp.status ?? "—"],
                ["Duration", secs(insp.duration_ms)],
                ["State", isFailed(insp) && insp.state === "open" ? "failed" : insp.state],
              ]}
            />
            {failureReason(insp) && (
              <div style={{ marginTop: 12 }}>
                <div className="card-sub" style={{ marginBottom: 4 }}>
                  Why it failed (redacted)
                </div>
                <pre
                  className="mono"
                  style={{
                    fontSize: 11,
                    whiteSpace: "pre-wrap",
                    wordBreak: "break-word",
                    background: "var(--bg)",
                    border: "1px solid var(--border-soft)",
                    borderRadius: "var(--r-1)",
                    padding: 8,
                  }}
                >
                  {failureReason(insp)}
                </pre>
              </div>
            )}
        </Modal>
      )}
    </>
  );
}
