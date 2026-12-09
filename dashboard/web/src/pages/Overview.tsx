import { useState } from "react";
import { api, errorMessage, type Overview as OverviewData, type HarnessesResult } from "../lib/api";
import { usePolling } from "../lib/usePolling";
import { Card, Strip, StatusBar, Badge, Empty, KV, Bar, Spark, PageHead, LoadError, StaleBanner, fmt, secs, ago, clock } from "../components/ui";

export default function Overview({ go }: { go: (p: string) => void }) {
  const [d, setD] = useState<OverviewData | null>(null);
  const [hs, setHs] = useState<HarnessesResult | null>(null);
  const [err, setErr] = useState("");

  async function load() {
    try {
      setD(await api.overview());
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
    // Non-fatal: a harness read failure must not blank the overview.
    api.harnesses().then(setHs).catch(() => setHs(null));
  }
  usePolling(load, 5000);

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d)
    return (
      <>
        <div className="skeleton" style={{ height: 46, marginBottom: 12 }} />
        <div className="skeleton" style={{ height: 96, marginBottom: 12 }} />
        <div className="skeleton" style={{ height: 260 }} />
      </>
    );

  const live = d.live;
  const runtime = d.runtime;
  const config = d.config;
  const metrics = d.metrics;
  const k = live.keys || { total: 0, healthy: 0, suspended: 0, cooling: 0, in_flight: 0 };
  const healthyPct = k.total ? (k.healthy / k.total) * 100 : 0;
  const healthOk = live.reachable && healthyPct > 90;
  const series: number[] = (d.series || []).map((s) => s.active_reqs ?? 0);
  const errSeries: number[] = (d.series || []).map((s) => s.error_rate ?? 0);

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Overview"
        sub={`${live.service || "Atlas"} · ${config.provider} · ${config.default_model}`}
        actions={
          <>
            <button className="btn" onClick={load}>
              Refresh
            </button>
            <button className="btn btn-primary" onClick={() => go("harnesses")}>
              Integrations
            </button>
          </>
        }
      />

      <StatusBar
        ok={live.reachable ? healthOk : false}
        name={
          !live.reachable
            ? "Proxy unreachable"
            : healthOk
              ? "All systems operational"
              : "Degraded"
        }
        meta={`${config.listen} · ${runtime.mode || "unknown mode"}`}
        right={
          <span className="status-meta">
            {fmt(k.healthy)}/{fmt(k.total)} keys · {fmt(k.in_flight)} in flight
          </span>
        }
      />

      <Strip
        items={[
          {
            label: "Active requests",
            value: fmt(metrics.active_requests),
            foot: "in flight now",
          },
          {
            label: "Requests (pool)",
            value: fmt(metrics.total_requests),
            foot: "lifetime, all keys",
          },
          {
            label: "Avg latency",
            value: secs(metrics.avg_latency_ms),
            foot: "last upstream response",
          },
          {
            label: "Error rate",
            value: metrics.error_rate_pct,
            unit: "%",
            foot: "pool lifetime",
            tone: (metrics.error_rate_pct ?? 0) > 5 ? "bad" : undefined,
          },
        ]}
      />

      <div className="grid grid-2-wide" style={{ marginBottom: 12 }}>
        <Card
          title="Keypool health"
          sub={`${fmt(k.total)} keys · ${healthyPct.toFixed(0)}% healthy`}
          link={
            <button className="card-link" onClick={() => go("keypool")}>
              manage →
            </button>
          }
        >
          <Bar
            segments={[
              { label: "Healthy", value: k.healthy, color: "var(--ok)" },
              { label: "Cooling", value: k.cooling ?? 0, color: "var(--warn)" },
              { label: "Suspended", value: k.suspended ?? 0, color: "var(--bad)" },
            ]}
          />
          <div style={{ marginTop: 14 }}>
            <KV
              rows={[
                ["Provider", config.provider],
                ["Default model", config.default_model],
                ["Context window", config.context_window ? `${Math.round(config.context_window / 1000)}K` : "—"],
                ["Concurrency / key", String(config.max_concurrent_per_key)],
                ["Cooldown", `${config.cooldown_base_seconds}s`],
              ]}
            />
          </div>
        </Card>

        <Card title="Session traffic" sub={`${metrics.session_requests ?? 0} requests parsed this session`}>
          <Spark data={series} />
          <div style={{ height: 10 }} />
          <div className="card-sub" style={{ marginBottom: 4 }}>
            Error rate %
          </div>
          <Spark data={errSeries} color="var(--bad)" />
          <div style={{ marginTop: 14 }}>
            <KV
              rows={[
                ["Failed (session)", fmt(metrics.session_failed ?? 0)],
                ["Samples", fmt((d.series || []).length)],
              ]}
            />
          </div>
        </Card>
      </div>

      {hs?.harnesses?.length ? (
        <Card
          title="Integrations"
          sub={`${hs.summary.configured}/${hs.summary.total} integrations routed through Atlas`}
          link={
            <button className="card-link" onClick={() => go("harnesses")}>
              manage →
            </button>
          }
          style={{ marginBottom: 12 }}
        >
          <div className="activity">
            {hs.harnesses.map((h) => (
              <div className="activity-row" key={h.name}>
                <span
                  className="activity-dot"
                  style={{
                    background: !h.installed
                      ? "var(--bad)"
                      : h.configured
                        ? "var(--ok)"
                        : "var(--warn)",
                  }}
                />
                <span style={{ fontWeight: 550 }}>{h.display}</span>
                <span
                  className="mono"
                  style={{ fontSize: 10.5, color: "var(--text-3)", flex: 1 }}
                >
                  {h.configured ? "routed" : h.installed ? "not configured" : "not installed"}
                </span>
                <span className="activity-time mono">{h.active ? "verified" : ""}</span>
              </div>
            ))}
          </div>
        </Card>
      ) : null}

      <div className="grid grid-2">
        <Card
          title="Top models"
          sub="from parsed request log"
          link={
            <button className="card-link" onClick={() => go("analytics")}>
              analytics →
            </button>
          }
        >
          {d.models?.length ? (
            <table className="table">
              <thead>
                <tr>
                  <th>Model</th>
                  <th className="num">Requests</th>
                  <th className="num">Errors</th>
                </tr>
              </thead>
              <tbody>
                {d.models.map((m) => (
                  <tr key={m.model}>
                    <td className="mono" style={{ fontSize: 11 }}>
                      {m.model}
                    </td>
                    <td className="num">{fmt(m.requests)}</td>
                    <td className="num">
                      {m.errors ? (
                        <span style={{ color: "var(--bad)" }}>{m.errors}</span>
                      ) : (
                        "0"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ) : (
            <Empty>No requests parsed yet</Empty>
          )}
        </Card>

        <Card
          title="Recent activity"
          sub="administrative audit"
          link={
            <button className="card-link" onClick={() => go("security")}>
              all →
            </button>
          }
        >
          {d.audit?.length ? (
            <div className="activity">
              {d.audit.map((a, i: number) => (
                <div className="activity-row" key={i}>
                  <span
                    className="activity-dot"
                    style={{
                      background: a.event.includes("fail")
                        ? "var(--bad)"
                        : "var(--accent)",
                    }}
                  />
                  <span style={{ textTransform: "capitalize" }}>
                    {a.event.replace(/_/g, " ")}
                  </span>
                  <span className="activity-time mono">{ago(a.ts)}</span>
                </div>
              ))}
            </div>
          ) : (
            <Empty>No administrative activity yet</Empty>
          )}
        </Card>
      </div>

      {d.errors?.length ? (
        <Card title="Latest errors" sub="from the proxy log" style={{ marginTop: 12 }}>
          <div className="activity">
            {d.errors.map((e, i: number) => (
              <div className="activity-row" key={i}>
                <Badge tone="bad">{e.status ?? "ERR"}</Badge>
                <span className="mono" style={{ fontSize: 11 }}>
                  {e.id}
                </span>
                <span
                  style={{
                    color: "var(--text-2)",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                    flex: 1,
                  }}
                >
                  {e.detail}
                </span>
                <span className="activity-time mono">{clock(e.ts)}</span>
              </div>
            ))}
          </div>
        </Card>
      ) : null}
    </>
  );
}
