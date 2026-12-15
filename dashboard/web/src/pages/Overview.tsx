import { useState } from "react";
import {
  api,
  errorMessage,
  type GitReposResult,
  type HarnessUsageResult,
  type Overview as OverviewData,
} from "../lib/api";
import { usePolling } from "../lib/usePolling";
import {
  Badge,
  Bar,
  Card,
  Empty,
  KV,
  LoadError,
  PageHead,
  StaleBanner,
  StatusBar,
  Strip,
  absTime,
  ago,
  clock,
  fmt,
  secs,
} from "../components/ui";

/* Overview, decluttered: proxy status and key health first, then the
   two things you actually check — how much each harness has been used
   (stored chat data) and the state of the current repository. Session
   traffic sparklines, integrations, top models and the audit list live
   on their own pages (Analytics / Integrations / Security). */

function compactTokens(n: number | null): string {
  if (n === null) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return fmt(n);
}

export default function Overview({ go }: { go: (p: string) => void }) {
  const [d, setD] = useState<OverviewData | null>(null);
  const [usage, setUsage] = useState<HarnessUsageResult | null>(null);
  const [git, setGit] = useState<GitReposResult | null>(null);
  const [err, setErr] = useState("");

  async function load() {
    try {
      setD(await api.overview());
      setErr("");
    } catch (e: unknown) {
      setErr(errorMessage(e));
    }
  }
  usePolling(load, 5000);

  /* Slower cadence: usage aggregation and git status probes are
     heavier than the proxy snapshot, and neither changes by the
     second. Failures leave the last good card (or its empty state). */
  async function loadSecondary() {
    const [u, g] = await Promise.allSettled([api.harnessUsage(), api.gitRepos()]);
    if (u.status === "fulfilled") setUsage(u.value);
    if (g.status === "fulfilled") setGit(g.value);
  }
  usePolling(loadSecondary, 30000);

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
  const repo = git?.default;

  return (
    <>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Overview"
        sub={`${live.service || "Atlas"} · ${config.provider} · ${config.default_model}`}
        actions={
          <>
            <button className="btn" onClick={() => { void load(); void loadSecondary(); }}>
              Refresh
            </button>
            <button className="btn btn-primary" onClick={() => go("chat")}>
              Open chat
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
              ]}
            />
          </div>
        </Card>

        <Card
          title="Repository"
          sub={
            repo?.is_repo
              ? git?.default_source === "chat-folder"
                ? "current chat folder"
                : "most recent repository"
              : "current chat folder"
          }
          link={
            <button className="card-link" onClick={() => go("git")}>
              git panel →
            </button>
          }
        >
          {!git ? (
            <div className="skeleton" style={{ height: 88 }} />
          ) : !repo?.is_repo ? (
            <Empty>
              {repo?.display || "The current folder"} is not a git
              repository. Open the Git panel to pick one.
            </Empty>
          ) : (
            <>
              <div className="ov-repo-head">
                <span className="ov-repo-name">{repo.root_name}</span>
                <Badge tone={repo.counts?.conflicts ? "bad" : repo.counts?.dirty ? "warn" : "ok"}>
                  {repo.counts?.conflicts
                    ? `${repo.counts.conflicts} conflicts`
                    : repo.counts?.dirty
                      ? `${repo.counts.total} changes`
                      : "clean"}
                </Badge>
              </div>
              <div style={{ marginTop: 10 }}>
                <KV
                  rows={[
                    ["Path", repo.root_display],
                    [
                      "Branch",
                      repo.branch?.detached
                        ? `detached @ ${(repo.branch.oid || "").slice(0, 10)}`
                        : repo.branch?.head || "—",
                    ],
                    [
                      "Upstream",
                      repo.branch?.upstream
                        ? `${repo.branch.upstream} · ${repo.branch.ahead ?? 0} ahead · ${repo.branch.behind ?? 0} behind`
                        : "none",
                    ],
                    [
                      "Changes",
                      repo.counts?.dirty
                        ? `${repo.counts.staged} staged · ${repo.counts.unstaged} modified · ${repo.counts.untracked} untracked`
                        : "none",
                    ],
                  ]}
                />
              </div>
            </>
          )}
        </Card>
      </div>

      <Card
        title="Usage by harness"
        sub="sessions, requests and provider-reported tokens from stored chat data"
        link={
          <button className="card-link" onClick={() => go("analytics")}>
            analytics →
          </button>
        }
        style={{ marginBottom: 12 }}
      >
        {!usage ? (
          <div className="skeleton" style={{ height: 110 }} />
        ) : (
          <div className="table-wrap ov-usage-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Harness</th>
                  <th className="num">Sessions</th>
                  <th className="num">Requests</th>
                  <th className="num">Tokens</th>
                  <th className="num">Cost</th>
                  <th className="num">Last active</th>
                </tr>
              </thead>
              <tbody>
                {usage.harnesses.map((h) => (
                  <tr key={h.agent}>
                    <td style={{ fontWeight: 550 }}>{h.display}</td>
                    <td className="num">
                      {fmt(h.sessions)}
                      {h.discovered_sessions > 0 && (
                        <div className="ov-cell-sub">
                          {h.owned_sessions} chat · {h.discovered_sessions} discovered
                        </div>
                      )}
                    </td>
                    <td className="num">
                      {h.owned_sessions ? fmt(h.requests) : "—"}
                    </td>
                    <td
                      className="num"
                      title={
                        h.has_usage
                          ? `${fmt(h.input_tokens)} in · ${fmt(h.output_tokens)} out · ${fmt(h.cache_read_tokens)} cache read`
                          : "Provider has not reported usage for stored turns"
                      }
                    >
                      {compactTokens(h.total_tokens)}
                    </td>
                    <td className="num">
                      {h.cost_usd === null ? "—" : `$${h.cost_usd.toFixed(2)}`}
                    </td>
                    <td className="num" title={h.last_activity ? absTime(h.last_activity) : undefined}>
                      {h.last_activity ? ago(h.last_activity) : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <div className="hint" style={{ marginTop: 8 }}>
          Dashes mean the provider never reported usage for stored turns —
          not zero usage.
        </div>
      </Card>

      {d.errors?.length ? (
        <Card title="Latest errors" sub="from the proxy log">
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
