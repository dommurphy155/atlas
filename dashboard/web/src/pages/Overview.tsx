import { useState } from "react";
import {
  api,
  errorMessage,
  type GitReposResult,
  type HarnessUsageResult,
  type Overview as OverviewData,
} from "../lib/api";
import { usePolling } from "../lib/usePolling";
import ProxyAction from "../components/ProxyAction";
import OverviewSwitcher from "../components/OverviewSwitcher";
import { drillTo } from "../lib/drilldown";
import { absTimeSec, relTime, shortDate } from "../lib/dates";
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
  // One plain-English truth: configured-on-disk counts are the truth
  // when the proxy is down (live counts are then zero/unknown, which
  // used to read as "0/0 keys · 0% healthy" next to 1,175 real keys).
  const configured = d.keypool;
  const checked = live.checked_at ? clock(live.checked_at) : null;
  const statusName = !live.reachable
    ? runtime.running
      ? "Atlas isn't working — the proxy process is running but not answering"
      : "Atlas isn't working — the proxy is stopped"
    : healthOk
      ? "Atlas is working"
      : "Atlas is working, but degraded";
  const statusMeta = !live.reachable
    ? `${configured?.keyless ? "keyless provider" : `${fmt(configured?.total)} keys configured (${fmt(configured?.enabled)} enabled)`} · health unknown until the proxy is up${checked ? ` · checked ${checked}` : ""}`
    : `${fmt(k.healthy)}/${fmt(k.total)} keys healthy${checked ? ` · checked ${checked}` : ""}`;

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

      {/* Hero switcher (mockup 1): current provider+model pill with
          one-tap switch. Routing file values win over resolved config,
          same precedence as the Models page. */}
      <div
        className="row"
        style={{
          flexWrap: "wrap",
          gap: 10,
          alignItems: "center",
          marginBottom: 12,
        }}
      >
        <span className="card-sub" style={{ fontWeight: 700 }}>
          CURRENT MODEL
        </span>
        <OverviewSwitcher
          provider={d.runtime_provider?.provider || config.provider}
          model={d.runtime_provider?.model || config.default_model}
          onSwitched={() => void load()}
        />
        <span className="card-sub">
          switching restarts the proxy · every harness uses the new model
          from its next request
        </span>
      </div>

      <StatusBar
        ok={live.reachable ? healthOk : false}
        name={statusName}
        meta={statusMeta}
        right={
          !live.reachable ? (
            <ProxyAction
              action={runtime.running ? "restart" : "start"}
              onDone={() => void load()}
            />
          ) : !healthOk ? (
            <ProxyAction action="restart" primary={false} onDone={() => void load()} />
          ) : (
            <span className="status-meta">
              {config.listen} · {fmt(k.in_flight)} in flight
            </span>
          )
        }
      />

      {/* P0-1: every number carries its window. Pool counters are
          in-memory per-key totals in the proxy — they reset on proxy
          restart, so "pool lifetime" means since proxy start, not
          forever. Latency is the mean of each key's last response,
          not a windowed average. The log-tail line below is the
          window Analytics / Live Requests parse. */}
      <Strip
        items={[
          {
            label: "Active requests · now",
            value: fmt(metrics.active_requests),
            foot: live.reachable ? "in flight right now" : "proxy down",
          },
          {
            label: "Requests · pool since proxy start",
            value: fmt(metrics.total_requests),
            foot: live.reachable
              ? "all keys · resets on proxy restart"
              : "proxy down",
          },
          {
            label: "Avg latency · last response per key",
            value: secs(metrics.avg_latency_ms),
            foot: live.reachable
              ? "mean of keys' most recent upstream response"
              : "proxy down",
          },
          {
            label: "Error rate · pool since proxy start",
            value: metrics.error_rate_pct ?? "—",
            unit: live.reachable ? "%" : undefined,
            foot: live.reachable
              ? "pool errors ÷ pool requests · resets on restart"
              : "proxy down",
            tone: (metrics.error_rate_pct ?? 0) > 5 ? "bad" : undefined,
          },
        ]}
      />
      <div className="hint" style={{ marginTop: -4, marginBottom: 12 }}>
        Log tail (last ≤400 parsed requests — the Analytics / Live
        Requests window): {fmt(metrics.session_requests)} requests ·{" "}
        {fmt(metrics.session_failed)} failed. Pool numbers above count
        only since the proxy last started, so the two windows will not
        match.
      </div>

      <div className="grid grid-2-wide" style={{ marginBottom: 12 }}>
        <Card
          title="Keypool health"
          sub={
            live.reachable
              ? `${fmt(k.total)} keys · ${healthyPct.toFixed(0)}% healthy · live now`
              : configured?.keyless
                ? "keyless provider · configured on disk · proxy down"
                : `${fmt(configured?.total)} keys configured (${fmt(configured?.enabled)} enabled) · configured on disk · proxy down`
          }
          link={
            <button className="card-link" onClick={() => go("keypool")}>
              manage →
            </button>
          }
        >
          {live.reachable ? (
            <Bar
              segments={[
                { label: "Healthy", value: k.healthy, color: "var(--ok)" },
                { label: "Cooling", value: k.cooling ?? 0, color: "var(--warn)" },
                { label: "Suspended", value: k.suspended ?? 0, color: "var(--bad)" },
              ]}
            />
          ) : (
            <div className="hint">
              {runtime.running ? "Restart" : "Start"} the proxy above to
              read live key health (dashes are not zero).
            </div>
          )}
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
        sub="all stored sessions · sessions, requests and provider-reported tokens from stored chat data"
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
            <table className="table stack-table">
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
                    <td data-label="Harness" style={{ fontWeight: 550 }}>{h.display}</td>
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
        <Card title="Latest errors" sub={`log tail · from the proxy log, grouped by request — select one to inspect${d.errors[0]?.ts ? ` · newest ${relTime(d.errors[0].ts)}` : ""}`}
          link={
            <button className="card-link"
              onClick={() => drillTo({ page: "live", failedOnly: true }, go)}>
              all failed →
            </button>
          }>
          <div className="activity">
            {Object.values(d.errors.reduce((acc: Record<string, any>, e: any) => {
              const k = `${e.id || ""}|${e.status ?? ""}|${(e.detail || "").replace(/attempt=\d+/g, "attempt=N")}`;
              if (acc[k]) acc[k].count += 1; else acc[k] = { ...e, count: 1 };
              return acc;
            }, {})).map((e: any, i: number) => (
              <div className="activity-row" key={i}>
                <Badge tone="bad">{e.status ?? "ERR"}{e.count > 1 ? ` ×${e.count}` : ""}</Badge>
                {e.id ? (
                  <button type="button" className="row-link mono"
                    title={`Inspect request ${e.id}`}
                    onClick={() => drillTo(
                      { page: "live", q: e.id, requestId: e.id, failedOnly: true }, go)}>
                    {e.id}
                  </button>
                ) : (
                  <span className="mono" style={{ fontSize: 12 }}>—</span>
                )}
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
                <span className="activity-time mono"
                  title={e.ts ? `${absTimeSec(e.ts)} · ${relTime(e.ts)}` : undefined}>
                  {e.ts ? shortDate(e.ts) : ""}
                </span>
              </div>
            ))}
          </div>
        </Card>
      ) : null}
    </>
  );
}
