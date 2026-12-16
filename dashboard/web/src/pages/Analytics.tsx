import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage, type AnalyticsResult } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { drillTo } from "../lib/drilldown";
import {
  Card,
  PageHead,
  Empty,
  Bar,
  Spark,
  KV,
  LoadError,
  StaleBanner,
  fmt,
} from "../components/ui";

export default function Analytics({ go }: { go: (p: string) => void }) {
  const [d, setD] = useState<AnalyticsResult | null>(null);
  const [hours, setHours] = useState(6);
  const [err, setErr] = useState("");

  // Generation guard (Models.tsx catSeq pattern): a slow response for a
  // previous range must not overwrite the current one.
  const loadSeq = useRef(0);
  const load = useCallback(async () => {
    const seq = ++loadSeq.current;
    try {
      // The range control is real: the series endpoint is what `hours` drives.
      const [a, series] = await Promise.all([
        api.analytics(),
        api.series(hours).catch(() => null),
      ]);
      if (seq !== loadSeq.current) return;
      setD(series && series.series ? { ...a, series: series.series } : a);
      setErr("");
    } catch (e: unknown) {
      if (seq === loadSeq.current) setErr(errorMessage(e));
    }
  }, [hours]);
  usePolling(load, 15000);
  // Range changes fetch now — waiting up to 15s for the next tick made the
  // control look dead. (Depends on `load`, which changes with `hours`.)
  // Mount is skipped: usePolling's immediate first tick already fetches,
  // so running here too was a double-fetch on every mount.
  const firstLoad = useRef(true);
  useEffect(() => {
    if (firstLoad.current) { firstLoad.current = false; return; }
    void load();
  }, [load]);

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d) return <div className="skeleton" style={{ height: 420 }} />;

  const s = d.series || [];
  const totalReq = (d.models || []).reduce((a: number, m) => a + m.requests, 0);
  const totalErr = (d.models || []).reduce((a: number, m) => a + m.errors, 0);

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Analytics"
        sub={`sampled every ${d.interval_seconds}s · ${d.samples} buckets retained · nothing fabricated`}
        actions={
          <div className="seg">
            {[3, 6, 24].map((h) => (
              <button
                key={h}
                className={hours === h ? "on hot" : ""}
                onClick={() => setHours(h)}
              >
                {h}h
              </button>
            ))}
          </div>
        }
      />

      <div className="strip">
        {[
          ["Requests (session)", fmt(totalReq)],
          ["Errors (session)", fmt(totalErr)],
          [
            "Error rate",
            totalReq ? `${((totalErr / totalReq) * 100).toFixed(1)}%` : "—",
          ],
          ["Samples", fmt(s.length)],
        ].map(([l, v]) => (
          <div className="strip-item" key={l}>
            <div className="strip-label">{l}</div>
            <div className="strip-value">{v}</div>
          </div>
        ))}
      </div>

      <div className="grid grid-2">
        <Card title="Active requests" sub="sampled in-flight concurrency">
          <Spark data={s.map((x) => x.active_reqs ?? 0)} />
          <div style={{ marginTop: 10 }}>
            <KV
              rows={[
                ["Buckets", String(s.length)],
                [
                  "Peak",
                  s.length ? String(Math.max(...s.map((x) => x.active_reqs ?? 0))) : "—",
                ],
              ]}
            />
          </div>
        </Card>
        <Card title="Error rate %" sub="sampled from live key stats">
          <Spark data={s.map((x) => x.error_rate ?? 0)} color="var(--bad)" />
          <div style={{ marginTop: 10 }}>
            <KV
              rows={[
                [
                  "Peak",
                  s.length
                    ? `${Math.max(...s.map((x) => x.error_rate ?? 0))}%`
                    : "—",
                ],
              ]}
            />
          </div>
        </Card>
      </div>

      <div className="grid grid-2" style={{ marginTop: 12 }}>
        <Card title="Model distribution" sub="share of parsed requests">
          {(d.models || []).length ? (
            <>
              <Bar
                segments={(d.models || []).slice(0, 6).map((m, i: number) => ({
                  label: m.model.length > 22 ? m.model.slice(0, 20) + "…" : m.model,
                  value: m.requests,
                  color: ["var(--accent)", "var(--info)", "var(--ok)", "var(--warn)", "var(--bad)", "var(--text-3)"][i % 6],
                }))}
              />
              <table className="table stack-table" style={{ marginTop: 14 }}>
                <thead>
                  <tr>
                    <th>Model</th>
                    <th className="num">Requests</th>
                    <th className="num">Share</th>
                  </tr>
                </thead>
                <tbody>
                  {(d.models || []).map((m) => (
                    <tr key={m.model}>
                      <td className="mono" data-label="Model" style={{ fontSize: 12 }}>
                        <button type="button" className="row-link mono"
                          title={`See ${m.model} requests in Live`}
                          onClick={() => drillTo({ page: "live", q: m.model }, go)}>
                          {m.model}
                        </button>
                        {m.provider && (
                          <div className="ov-cell-sub">{m.provider}</div>
                        )}
                      </td>
                      <td className="num" data-label="Requests">{fmt(m.requests)}</td>
                      <td className="num" data-label="Share">
                        {totalReq ? ((m.requests / totalReq) * 100).toFixed(1) : 0}%
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          ) : (
            <Empty>No model data yet</Empty>
          )}
        </Card>

        <Card title="Key utilisation" sub="busiest keys this session">
          {(d.keys || []).length ? (
            <table className="table stack-table">
              <thead>
                <tr>
                  <th>#</th>
                  <th>Key</th>
                  <th>State</th>
                  <th className="num">Requests</th>
                  <th className="num">Errors</th>
                </tr>
              </thead>
              <tbody>
                {(d.keys || []).map((k) => (
                  <tr key={k.index}>
                    <td className="num" data-label="#" style={{ color: "var(--text-3)" }}>
                      <button type="button" className="row-link"
                        title={`Open key #${k.index} in API Keys`}
                        onClick={() => drillTo({ page: "keypool", q: `#${k.index}` }, go)}>
                        #{k.index}
                      </button>
                    </td>
                    <td className="mono" data-label="Key" style={{ fontSize: 12 }}>
                      {k.masked}
                    </td>
                    <td data-label="State" style={{ color: "var(--text-3)" }}>{k.state}</td>
                    <td className="num" data-label="Requests">{fmt(k.requests)}</td>
                    <td className="num" data-label="Errors">{k.errors}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Empty>No key usage recorded yet</Empty>
          )}
        </Card>
      </div>
    </>
  );
}
