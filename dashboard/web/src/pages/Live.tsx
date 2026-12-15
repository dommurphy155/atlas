import { useState } from "react";
import { api, errorMessage, type LiveData, type LiveRequest, type LiveError } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { useLiveSocket } from "../lib/useLiveSocket";
import { Card, PageHead, Badge, Empty, KV, LoadError, StaleBanner, Modal, fmt, secs, clock } from "../components/ui";
import { absTimeSec } from "../lib/dates";

export default function Live() {
  const [d, setD] = useState<LiveData | null>(null);
  const [errs, setErrs] = useState<LiveError[]>([]);
  const [err, setErr] = useState("");
  const [q, setQ] = useState("");
  const [onlyErr, setOnlyErr] = useState(false);
  const [insp, setInsp] = useState<LiveRequest | null>(null);
  const [shownCount, setShownCount] = useState(50);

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
      setD(live);
      setErrs(live.errors || []);
      setErr("");
    }
  });
  usePolling(load, 30000);

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d) return <div className="skeleton" style={{ height: 420 }} />;

  let reqs: LiveRequest[] = d.requests || [];
  if (onlyErr) reqs = reqs.filter((r) => r.state === "failed");
  if (q.trim()) {
    const s = q.trim().toLowerCase();
    reqs = reqs.filter(
      (r) => (r.id || "").toLowerCase().includes(s) || (r.model || "").toLowerCase().includes(s),
    );
  }
  const p = d.proxy || {};
  const summary = d.summary || {};

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Live Requests"
        sub={`${summary.total ?? 0} parsed · ${summary.failed ?? 0} failed · ${fmt(p.keys?.in_flight)} in flight`}
      />

      <div className="strip">
        {[
          ["In flight", fmt(p.keys?.in_flight)],
          ["Keys healthy", `${fmt(p.keys?.healthy)}/${fmt(p.keys?.total)}`],
          ["Session avg latency", secs(summary.avg_latency_ms)],
          ["Proxy", p.reachable ? "reachable" : "down"],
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
              placeholder="filter id / model"
              aria-label="Filter by id or model"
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
            <table className="table">
              <thead>
                <tr>
                  <th>Time</th>
                  <th>Id</th>
                  <th>Model</th>
                  <th>Provider</th>
                  <th className="num">Key</th>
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
                    <td className="mono" style={{ color: "var(--text-3)" }}>
                      {clock(r.ts)}
                    </td>
                    <td className="mono" style={{ fontSize: 11 }}>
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
                    <td className="mono" style={{ fontSize: 11 }}>
                      {r.model || "—"}
                    </td>
                    <td style={{ color: "var(--text-3)" }}>{r.provider || "—"}</td>
                    <td className="num">{r.key_index ?? "—"}</td>
                    <td className="num">{r.status ?? "—"}</td>
                    <td className="num">
                      {secs(r.duration_ms)}
                    </td>
                    <td>
                      <Badge
                        tone={
                          r.state === "done"
                            ? "ok"
                            : r.state === "failed"
                              ? "bad"
                              : "muted"
                        }
                      >
                        {r.state}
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
          <Empty>No requests match</Empty>
        )}
      </Card>

      <Card title="Errors" sub="latest upstream failures" style={{ marginTop: 12 }}>
        {errs.length ? (
          <div className="activity">
            {errs.map((e, i) => (
              <div className="activity-row" key={i}>
                <Badge tone={e.kind === "error" ? "bad" : "warn"}>
                  {e.status ?? e.kind}
                </Badge>
                <span className="mono" style={{ fontSize: 11 }}>
                  {e.id}
                </span>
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
                <span className="activity-time mono">{clock(e.ts)}</span>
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
            <button className="btn" onClick={() => setInsp(null)}>
              Close
            </button>
          }
        >
            <KV
              rows={[
                ["Time", absTimeSec(insp.ts)],
                ["Provider", insp.provider || "—"],
                ["Model", insp.model || "—"],
                ["Stream", insp.stream ? "yes" : "no"],
                ["Key index", insp.key_index ?? "—"],
                ["Status", insp.status ?? "—"],
                ["Duration", secs(insp.duration_ms)],
                ["State", insp.state],
              ]}
            />
            {insp.detail && (
              <div style={{ marginTop: 12 }}>
                <div className="card-sub" style={{ marginBottom: 4 }}>
                  Detail (redacted)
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
                  {insp.detail}
                </pre>
              </div>
            )}
        </Modal>
      )}
    </>
  );
}
