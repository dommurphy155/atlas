import { useState } from "react";
import {
  Activity,
  ArrowLeftRight,
  ArrowUpRight,
  BookOpen,
  Boxes,
  Gauge,
  Heart,
  KeyRound,
  MessageSquare,
  RefreshCw,
  Server,
} from "lucide-react";
import {
  api,
  errorMessage,
  type AnalyticsResult,
  type Diagnostics,
  type GitReposResult,
  type HarnessUsageResult,
  type LiveData,
  type LocalHardwareResult,
  type Overview as OverviewData,
  type ProvidersResult,
  type SystemStatus,
} from "../lib/api";
import { usePolling } from "../lib/usePolling";
import ProxyAction from "../components/ProxyAction";
import { KOFI_URL } from "../components/Sidebar";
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
  Spark,
  StaleBanner,
  Strip,
  absTime,
  ago,
  clock,
  fmt,
  secs,
} from "../components/ui";

/* Overview: the whole stack on one screen — active provider/model and
   its health, traffic (requests / errors / latency, each labelled with
   its window), every provider with its real logo and whether it has
   carried traffic, recent requests + audit activity, the machine
   (CPU / RAM / disk) and the services, then keypool, repository and
   per-harness usage.
   Data is all existing endpoints, no backend changes:
     /overview (5s)            proxy, keys, metrics, series, models, errors, audit
     /live + /analytics (15s)  recent requests, per-model/provider traffic
     /models/providers, /system/status, /system/diagnostics,
     /models/local/hardware, /analytics/harness-usage, /git/repos (30s)
   Honesty rules kept from the old page: every number names its window,
   dashes are not zero, and nothing is probed that no endpoint reports
   (there is no per-provider health probe and no CPU-usage figure in
   the API, so idle providers say "no traffic" and CPU shows the chip
   and cores, never an invented percentage). */

const DOCS_URL = "https://improving-scuba-silver.ngrok-free.dev/docs";

/* Real provider logos, paths and fills verbatim from the published
   marks (same set as the onboarding front door; sources recorded
   there in src/assets/logos/SOURCES.md). Never recoloured, never
   tinted to the theme — they sit on a plain dark tile as published.
   Dahl and Inferaft publish no mark we hold, and Local has no brand,
   so those three get a neutral tile instead of a fake logo. */
type Logo = { viewBox: string; paths: { d: string; fill: string }[] };
const PROVIDER_LOGOS: Record<string, Logo> = {
  openrouter: { viewBox: "0 0 1024 730", paths: [{"d": "M795.893 0C915.776 0 1012.95 97.9963 1012.95 218.88C1012.95 339.764 915.776 437.76 795.893 437.76L1011.2 654.869C1038.55 682.447 1019.18 729.6 980.504 729.6H361.77C161.97 729.6 0 566.273 0 364.8C0 163.327 161.97 0 361.77 0L795.893 0ZM361.77 145.92C241.89 145.92 144.708 243.916 144.708 364.8C144.708 485.684 241.89 583.68 361.77 583.68C481.649 583.68 578.831 485.684 578.831 364.8C578.831 243.916 481.649 145.92 361.77 145.92Z", "fill": "#C8FF00"}] },
  nvidia: { viewBox: "0 0 24 24", paths: [{"d": "M8.948 8.798v-1.43a6.7 6.7 0 0 1 .424-.018c3.922-.124 6.493 3.374 6.493 3.374s-2.774 3.851-5.75 3.851c-.398 0-.787-.062-1.158-.185v-4.346c1.528.185 1.837.857 2.747 2.385l2.04-1.714s-1.492-1.952-4-1.952a6.016 6.016 0 0 0-.796.035m0-4.735v2.138l.424-.027c5.45-.185 9.01 4.47 9.01 4.47s-4.08 4.964-8.33 4.964c-.37 0-.733-.035-1.095-.097v1.325c.3.035.61.062.91.062 3.957 0 6.82-2.023 9.593-4.408.459.371 2.34 1.263 2.73 1.652-2.633 2.208-8.772 3.984-12.253 3.984-.335 0-.653-.018-.971-.053v1.864H24V4.063zm0 10.326v1.131c-3.657-.654-4.673-4.46-4.673-4.46s1.758-1.944 4.673-2.262v1.237H8.94c-1.528-.186-2.73 1.245-2.73 1.245s.68 2.412 2.739 3.11M2.456 10.9s2.164-3.197 6.5-3.533V6.201C4.153 6.59 0 10.653 0 10.653s2.35 6.802 8.948 7.42v-1.237c-4.84-.6-6.492-5.936-6.492-5.936z", "fill": "#76B900"}] },
  kilo: { viewBox: "0 0 512 512", paths: [{"d": "M512 0H0V512H512V0Z", "fill": "black"}, {"d": "M512 512H0V0H512V512ZM322.783 322.784H278.261V392.747L308.472 422.958H378.435V378.437H322.782L322.783 322.784ZM422.957 308.474L392.746 278.263H322.783V322.784H378.435L378.435 378.437H422.957L422.957 308.474ZM233.739 278.263H189.217V322.784H233.739V278.263ZM89.0435 392.747L119.254 422.958H233.739V378.437H133.565V278.263H89.043L89.0435 392.747ZM372.538 189.217V119.254L342.327 89.0435H278.261V133.565H328.017V189.217H278.261V233.739H422.957V189.217H372.538ZM133.565 89.0435H89.0435V233.739H133.565V183.652H189.218V233.739H233.74V183.652L189.218 139.13H133.565V89.0435ZM233.739 89.0435H189.217L189.218 139.13H233.739V89.0435Z", "fill": "#FFDD00"}] },
  openai: { viewBox: "1.68 1.75 16.65 16.5", paths: [{"d": "M11.248 18.25q-.825 0-1.568-.314a4.3 4.3 0 0 1-1.32-.874 4 4 0 0 1-1.304.214 4 4 0 0 1-2.046-.544 4.27 4.27 0 0 1-1.518-1.485 4 4 0 0 1-.56-2.095q0-.48.131-1.04A4.4 4.4 0 0 1 2.04 10.71a4.07 4.07 0 0 1 .017-3.4 4.2 4.2 0 0 1 1.056-1.418 3.8 3.8 0 0 1 1.6-.842 3.9 3.9 0 0 1 .76-1.683q.593-.759 1.451-1.188a4.04 4.04 0 0 1 1.832-.429q.825 0 1.567.313.742.314 1.32.875a4 4 0 0 1 1.304-.215q1.106 0 2.046.545a4.14 4.14 0 0 1 1.501 1.485q.578.941.578 2.095 0 .48-.132 1.04.66.61 1.023 1.419.363.792.363 1.666 0 .892-.38 1.717a4.3 4.3 0 0 1-1.072 1.435 3.8 3.8 0 0 1-1.584.825 3.8 3.8 0 0 1-.775 1.683 4.06 4.06 0 0 1-1.436 1.188 4.04 4.04 0 0 1-1.832.429m-4.076-2.062q.825 0 1.435-.347l3.103-1.782a.36.36 0 0 0 .164-.313v-1.42L7.881 14.62a.67.67 0 0 1-.726 0l-3.118-1.798a.5.5 0 0 1-.017.115v.198q0 .841.396 1.551.413.693 1.139 1.089a3.2 3.2 0 0 0 1.617.412m.165-2.69a.4.4 0 0 0 .181.05q.083 0 .165-.05l1.238-.71-3.977-2.31a.7.7 0 0 1-.363-.643v-3.58q-.825.362-1.32 1.122a2.9 2.9 0 0 0-.495 1.65q0 .809.413 1.55.412.743 1.072 1.123zm3.91 3.663q.875 0 1.585-.396a2.96 2.96 0 0 0 1.534-2.64v-3.564a.32.32 0 0 0-.165-.297l-1.254-.726v4.604a.7.7 0 0 1-.363.643l-3.119 1.799a3 3 0 0 0 1.783.577m.627-6.039V8.878L10.01 7.822 8.129 8.878v2.244l1.881 1.056zM7.057 5.859a.7.7 0 0 1 .363-.644l3.119-1.798a3 3 0 0 0-1.782-.578q-.874 0-1.584.396A2.96 2.96 0 0 0 6.05 4.324a3.07 3.07 0 0 0-.396 1.551v3.547q0 .199.165.314l1.237.726zm8.383 7.887q.825-.364 1.303-1.123.495-.758.495-1.65a3.15 3.15 0 0 0-.412-1.55q-.413-.743-1.073-1.123l-3.086-1.782q-.099-.065-.181-.049a.3.3 0 0 0-.165.05l-1.238.692 3.993 2.327a.6.6 0 0 1 .264.264.64.64 0 0 1 .1.363zm-3.317-8.382a.63.63 0 0 1 .726 0l3.135 1.831v-.297q0-.792-.396-1.501a2.86 2.86 0 0 0-1.105-1.155q-.71-.43-1.65-.43-.825 0-1.436.347L8.294 5.941a.36.36 0 0 0-.165.314v1.418z", "fill": "#ffffff"}] },
  anthropic: { viewBox: "0 0 24 24", paths: [{"d": "M17.3041 3.541h-3.6718l6.696 16.918H24Zm-10.6082 0L0 20.459h3.7442l1.3693-3.5527h7.0052l1.3693 3.5528h3.7442L10.5363 3.5409Zm-.3712 10.2232 2.2914-5.9456 2.2914 5.9456Z", "fill": "#D97757"}] },
  google: { viewBox: "0 0 24 24", paths: [{"d": "M11.04 19.32Q12 21.51 12 24q0-2.49.93-4.68.96-2.19 2.58-3.81t3.81-2.55Q21.51 12 24 12q-2.49 0-4.68-.93a12.3 12.3 0 0 1-3.81-2.58 12.3 12.3 0 0 1-2.58-3.81Q12 2.49 12 0q0 2.49-.96 4.68-.93 2.19-2.55 3.81a12.3 12.3 0 0 1-3.81 2.58Q2.49 12 0 12q2.49 0 4.68.96 2.19.93 3.81 2.55t2.55 3.81", "fill": "#9B8AFB"}] },
  xai: { viewBox: "0 0 24 24", paths: [{"d": "M14.234 10.162 22.977 0h-2.072l-7.591 8.824L7.251 0H.258l9.168 13.343L.258 24H2.33l8.016-9.318L16.749 24h6.993zm-2.837 3.299-.929-1.329L3.076 1.56h3.182l5.965 8.532.929 1.329 7.754 11.09h-3.182z", "fill": "#ffffff"}] },
  deepseek: { viewBox: "0 0 24 24", paths: [{"d": "M23.748 4.651c-.254-.124-.364.113-.512.233-.051.04-.094.09-.137.137-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.155-.708-.311-.955-.65-.172-.24-.219-.509-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.094.172.187.129.323-.082.28-.18.553-.266.833-.055.179-.137.218-.328.14a5.5 5.5 0 0 1-1.737-1.179c-.857-.828-1.631-1.743-2.597-2.46a12 12 0 0 0-.689-.47c-.985-.957.13-1.743.387-1.836.27-.098.094-.433-.778-.428-.872.003-1.67.295-2.687.685a3 3 0 0 1-.465.136 9.6 9.6 0 0 0-2.883-.101c-1.885.21-3.39 1.1-4.497 2.622C.082 8.776-.231 10.854.152 13.02c.403 2.284 1.568 4.175 3.36 5.653 1.857 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.132-.284 4.994-1.86.47.234.962.328 1.78.398.629.058 1.235-.031 1.705-.129.735-.155.684-.836.418-.961-2.155-1.004-1.682-.595-2.112-.926 1.095-1.295 2.768-3.598 3.284-6.733.05-.346.115-.834.108-1.114-.004-.171.035-.238.23-.257a4.2 4.2 0 0 0 1.545-.475c1.397-.763 1.96-2.016 2.093-3.517.02-.23-.004-.467-.247-.588M11.58 18.168c-2.088-1.642-3.101-2.183-3.52-2.16-.39.024-.32.472-.234.763.09.288.207.487.371.74.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.168-1.361-.801-2.5-1.86-3.301-3.306-.775-1.393-1.225-2.888-1.299-4.482-.02-.385.094-.522.477-.592a4.7 4.7 0 0 1 1.53-.038c2.131.311 3.946 1.264 5.467 2.774.868.86 1.525 1.887 2.202 2.89.72 1.066 1.494 2.082 2.48 2.915.348.291.626.513.892.677-.802.09-2.14.109-3.055-.615zm1.001-6.44a.306.306 0 0 1 .415-.287.3.3 0 0 1 .113.074.3.3 0 0 1 .086.214c0 .17-.136.307-.308.307a.303.303 0 0 1-.306-.307m3.11 1.596c-.2.081-.4.151-.591.16a1.25 1.25 0 0 1-.798-.254c-.274-.23-.47-.358-.551-.758a1.7 1.7 0 0 1 .015-.588c.07-.327-.007-.537-.238-.727-.188-.156-.426-.199-.689-.199a.6.6 0 0 1-.254-.078.253.253 0 0 1-.114-.358 1 1 0 0 1 .192-.21c.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.392.451.462.576.685.915.176.264.336.536.446.848.066.194-.02.353-.25.45", "fill": "#5786FE"}] },
  zai: { viewBox: "0 0 24 24", paths: [{"d": "M12.606 1.806l-1.677 2.388c-0.258 0.374-0.697 0.606-1.161 0.606h-9.162V1.794C0.594 1.806 12.606 1.806 12.606 1.806zM24 1.806L9.6 22.206 0 22.206 14.4 1.806zM11.394 22.206l1.69-2.4c0.258-0.374 0.697-0.606 1.161-0.606h9.149v3.006H11.394z", "fill": "#ffffff"}] },
  moonshot: { viewBox: "0 0 24 24", paths: [{"d": "m1.053 16.91 9.538 2.55a21 20.981 0 0 0 .06 2.031l5.956 1.592a12 11.99 0 0 1-15.554-6.172m-1.02-5.79 11.352 3.035a21 20.981 0 0 0-.469 2.01l10.817 2.89a12 11.99 0 0 1-1.845 2.004L.658 15.918a12 11.99 0 0 1-.625-4.796m1.593-5.146L13.573 9.17a21 20.981 0 0 0-1.01 1.874l11.297 3.02a21 20.981 0 0 1-.67 2.362l-11.55-3.087L.125 10.26a12 11.99 0 0 1 1.499-4.285ZM6.067 1.58l11.285 3.016a21 20.981 0 0 0-1.688 1.719l7.824 2.091a21 20.981 0 0 1 .513 2.664L2.107 5.218a12 11.99 0 0 1 3.96-3.638M21.68 4.866 7.222 1.003A12 11.99 0 0 1 21.68 4.866", "fill": "#ffffff"}] },
  minimax: { viewBox: "0 0 24 24", paths: [{"d": "M11.43 3.92a.86.86 0 1 0-1.718 0v14.236a1.999 1.999 0 0 1-3.997 0V9.022a.86.86 0 1 0-1.718 0v3.87a1.999 1.999 0 0 1-3.997 0V11.49a.57.57 0 0 1 1.139 0v1.404a.86.86 0 0 0 1.719 0V9.022a1.999 1.999 0 0 1 3.997 0v9.134a.86.86 0 0 0 1.719 0V3.92a1.998 1.998 0 1 1 3.996 0v11.788a.57.57 0 1 1-1.139 0zm10.572 3.105a2 2 0 0 0-1.999 1.997v7.63a.86.86 0 0 1-1.718 0V3.923a1.999 1.999 0 0 0-3.997 0v16.16a.86.86 0 0 1-1.719 0V18.08a.57.57 0 1 0-1.138 0v2a1.998 1.998 0 0 0 3.996 0V3.92a.86.86 0 0 1 1.719 0v12.73a1.999 1.999 0 0 0 3.996 0V9.023a.86.86 0 1 1 1.72 0v6.686a.57.57 0 0 0 1.138 0V9.022a2 2 0 0 0-1.998-1.997", "fill": "#E73562"}] },
  alibaba: { viewBox: "0 0 24 24", paths: [{"d": "M3.996 4.517h5.291L8.01 6.324 4.153 7.506a1.668 1.668 0 0 0-1.165 1.601v5.786a1.668 1.668 0 0 0 1.165 1.6l3.857 1.183 1.277 1.807H3.996A3.996 3.996 0 0 1 0 15.487V8.513a3.996 3.996 0 0 1 3.996-3.996m16.008 0h-5.291l1.277 1.807 3.857 1.182c.715.227 1.17.889 1.165 1.601v5.786a1.668 1.668 0 0 1-1.165 1.6l-3.857 1.183-1.277 1.807h5.291A3.996 3.996 0 0 0 24 15.487V8.513a3.996 3.996 0 0 0-3.996-3.996m-4.007 8.345H8.002v-1.804h7.995Z", "fill": "#FF6A00"}] },
  mistral: { viewBox: "0 0 24 24", paths: [{"d": "M17.143 3.429v3.428h-3.429v3.429h-3.428V6.857H6.857V3.43H3.43v13.714H0v3.428h10.286v-3.428H6.857v-3.429h3.429v3.429h3.429v-3.429h3.428v3.429h-3.428v3.428H24v-3.428h-3.43V3.429z", "fill": "#FA520F"}] },
  cohere: { viewBox: "0 0 24 24", paths: [{"d": "M8.128 14.099c.592 0 1.77-.033 3.398-.703 1.897-.781 5.672-2.2 8.395-3.656 1.905-1.018 2.74-2.366 2.74-4.18A4.56 4.56 0 0018.1 1H7.549A6.55 6.55 0 001 7.55c0 3.617 2.745 6.549 7.128 6.549z", "fill": "#39594D"}, {"d": "M9.912 18.61a4.387 4.387 0 012.705-4.052l3.323-1.38c3.361-1.394 7.06 1.076 7.06 4.715a5.104 5.104 0 01-5.105 5.104l-3.597-.001a4.386 4.386 0 01-4.386-4.387z", "fill": "#D18EE2"}, {"d": "M4.776 14.962A3.775 3.775 0 001 18.738v.489a3.776 3.776 0 007.551 0v-.49a3.775 3.775 0 00-3.775-3.775z", "fill": "#FF7759"}] },
};

function ProviderLogo({
  providerKey,
  label,
  size = 22,
}: {
  providerKey: string;
  label: string;
  size?: number;
}) {
  const logo = PROVIDER_LOGOS[providerKey];
  return (
    <span
      className="ov2-logo"
      style={{ width: size + 14, height: size + 14 }}
      aria-hidden="true"
    >
      {logo ? (
        <svg
          width={size}
          height={size}
          viewBox={logo.viewBox}
          focusable="false"
          style={{ display: "block" }}
        >
          {logo.paths.map((p, i) => (
            <path key={i} d={p.d} fill={p.fill} />
          ))}
        </svg>
      ) : providerKey === "local" ? (
        <Server size={size - 2} strokeWidth={1.75} />
      ) : (
        <span className="ov2-logo-initial">{(label || "?").slice(0, 1)}</span>
      )}
    </span>
  );
}

function compactTokens(n: number | null): string {
  if (n === null) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return fmt(n);
}

function gb(bytes: number | undefined | null): string {
  if (!bytes) return "—";
  return `${(bytes / 1e9).toFixed(1)} GB`;
}

const TIER_LABEL: Record<string, string> = {
  free: "FREE",
  no_api_key: "NO KEY",
  paid: "PAID — billed",
  local: "LOCAL",
};
const TIER_ORDER = ["free", "no_api_key", "paid", "local"];

export default function Overview({ go }: { go: (p: string) => void }) {
  const [d, setD] = useState<OverviewData | null>(null);
  const [usage, setUsage] = useState<HarnessUsageResult | null>(null);
  const [git, setGit] = useState<GitReposResult | null>(null);
  const [providers, setProviders] = useState<ProvidersResult | null>(null);
  const [analytics, setAnalytics] = useState<AnalyticsResult | null>(null);
  const [liveData, setLiveData] = useState<LiveData | null>(null);
  const [sys, setSys] = useState<SystemStatus | null>(null);
  const [diag, setDiag] = useState<Diagnostics | null>(null);
  const [hw, setHw] = useState<LocalHardwareResult | null>(null);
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

  /* Traffic cadence: recent requests + analytics aggregates. */
  async function loadTraffic() {
    const [l, a] = await Promise.allSettled([api.live(), api.analytics()]);
    if (l.status === "fulfilled") setLiveData(l.value);
    if (a.status === "fulfilled") setAnalytics(a.value);
  }
  usePolling(loadTraffic, 15000);

  /* Slower cadence: provider menu, services, hardware (server-cached),
     usage aggregation and git probes are heavier and change slowly.
     Failures leave the last good card (or its empty state). */
  async function loadSecondary() {
    const [u, g, p, s, dg, h] = await Promise.allSettled([
      api.harnessUsage(),
      api.gitRepos(),
      api.modelProviders(),
      api.systemStatus(),
      api.diagnostics(),
      api.localHardware(),
    ]);
    if (u.status === "fulfilled") setUsage(u.value);
    if (g.status === "fulfilled") setGit(g.value);
    if (p.status === "fulfilled") setProviders(p.value);
    if (s.status === "fulfilled") setSys(s.value);
    if (dg.status === "fulfilled") setDiag(dg.value);
    if (h.status === "fulfilled") setHw(h.value);
  }
  usePolling(loadSecondary, 30000);

  if (err && !d) return <LoadError message={err} onRetry={load} />;
  if (!d)
    return (
      <>
        <div className="skeleton" style={{ height: 46, marginBottom: 12 }} />
        <div className="skeleton" style={{ height: 150, marginBottom: 12 }} />
        <div className="skeleton" style={{ height: 260 }} />
      </>
    );

  const live = d.live || ({} as typeof d.live);
  const runtime = d.runtime || ({} as typeof d.runtime);
  const config = d.config || ({} as typeof d.config);
  const metrics = d.metrics || ({} as typeof d.metrics);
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

  const activeProvider = d.runtime_provider?.provider || config.provider || "";
  const activeModel = d.runtime_provider?.model || config.default_model || "";
  const providerList = providers?.providers || [];
  const activeMeta = providerList.find((p) => p.key === activeProvider);
  const activeLabel = activeMeta?.label || activeProvider || "No provider";
  const activeTier = activeMeta?.tier || activeMeta?.category || config.tier || config.category || "";

  /* Per-provider traffic from the analytics model table (session log
     window). Models whose provider the log didn't record are skipped
     here rather than guessed into a provider. */
  const traffic = new Map<string, { requests: number; errors: number }>();
  for (const m of analytics?.models || []) {
    if (!m.provider) continue;
    const t = traffic.get(m.provider) || { requests: 0, errors: 0 };
    t.requests += m.requests;
    t.errors += m.errors;
    traffic.set(m.provider, t);
  }
  const topModels = [...(analytics?.models?.length ? analytics.models : d.models || [])]
    .sort((a, b) => b.requests - a.requests)
    .slice(0, 6);
  const topModelTotal = topModels.reduce((a, m) => a + m.requests, 0);
  const series = analytics?.series?.length ? analytics.series : d.series || [];
  const recent = (liveData?.requests || []).slice(0, 8);
  const audit = (d.audit || []).slice(0, 6);
  const busiestKey = [...(analytics?.keys || [])].sort((a, b) => b.requests - a.requests)[0];

  const hardware = hw?.hardware || null;
  const cpuModel =
    typeof hardware?.cpu?.model === "string"
      ? hardware.cpu.model
      : hardware?.cpu?.model?.value;
  const ramTotal = hardware?.ram?.total_bytes;
  const ramAvail = hardware?.ram?.available_bytes;
  const ramUsedPct =
    ramTotal && ramAvail != null
      ? Math.max(0, Math.min(100, ((ramTotal - ramAvail) / ramTotal) * 100))
      : null;
  const gpu = hardware?.gpus?.[0];
  const diskFreeGb =
    diag?.disk_free_gb ??
    (hardware?.disk?.data_dir_free_bytes
      ? Math.round((hardware.disk.data_dir_free_bytes / 1e9) * 100) / 100
      : null);

  const proxyUnit = sys?.proxy_unit || {};
  const dashUnit = sys?.dashboard_unit || {};
  const supervisor = proxyUnit.supervisor || sys?.runtime?.mode || runtime.mode || "systemd";
  const totalTokens = usage
    ? usage.harnesses.reduce((a, h) => a + (h.total_tokens || 0), 0)
    : null;

  const switchModel = () => {
    const el = document.getElementById("ov2-switcher");
    el?.scrollIntoView({ behavior: "smooth", block: "center" });
    el?.querySelector<HTMLButtonElement>("button")?.click();
  };

  return (
    <>
      <style>{OVERVIEW_CSS}</style>
      {err && d && <StaleBanner message={err} />}
      <PageHead
        title="Overview"
        sub={`${live.service || "Atlas"} · ${activeLabel} · ${activeModel || "no model set"}`}
        actions={
          <>
            <button
              className="btn"
              onClick={() => {
                void load();
                void loadTraffic();
                void loadSecondary();
              }}
            >
              <RefreshCw size={14} aria-hidden="true" /> Refresh
            </button>
            <a className="btn" href={KOFI_URL} target="_blank" rel="noopener noreferrer" title="Support Atlas on Ko-fi">
              <Heart size={14} aria-hidden="true" /> Support Atlas
            </a>
            <button className="btn btn-primary" onClick={() => go("chat")}>
              <MessageSquare size={14} aria-hidden="true" /> Open chat
            </button>
          </>
        }
      />

      {/* Hero: active provider + model, health, switcher, quick actions. */}
      <section className="ov2-hero" aria-label="Active provider and model">
        <div className="ov2-hero-main">
          <ProviderLogo providerKey={activeProvider} label={activeLabel} size={40} />
          <div className="ov2-hero-text">
            <div className="ov2-hero-eyebrow">
              <span
                className="ov2-dot"
                style={{
                  background: !live.reachable
                    ? "var(--bad)"
                    : healthOk
                      ? "var(--ok)"
                      : "var(--warn)",
                }}
                aria-hidden="true"
              />
              {statusName}
              {activeTier && (
                <Badge tone={activeTier === "paid" ? "bad" : "info"}>
                  {TIER_LABEL[activeTier] || activeTier}
                </Badge>
              )}
              {live.reachable && (
                <Badge tone={healthOk ? "ok" : "warn"}>
                  {healthyPct.toFixed(0)}% keys healthy
                </Badge>
              )}
            </div>
            <div className="ov2-hero-provider">{activeLabel}</div>
            <div className="ov2-hero-model mono">{activeModel || "no model set"}</div>
            <div className="ov2-hero-meta">
              {statusMeta}
              {config.listen ? ` · ${config.listen}` : ""}
              {config.context_window
                ? ` · ${Math.round(config.context_window / 1000)}K context`
                : ""}
              {` · ${fmt(k.in_flight)} in flight`}
            </div>
          </div>
          <div className="ov2-hero-side">
            {!live.reachable ? (
              <ProxyAction
                action={runtime.running ? "restart" : "start"}
                onDone={() => void load()}
              />
            ) : !healthOk ? (
              <ProxyAction action="restart" primary={false} onDone={() => void load()} />
            ) : null}
            <div id="ov2-switcher">
              <OverviewSwitcher
                provider={activeProvider}
                model={activeModel}
                providerLabel={activeLabel}
                onSwitched={() => {
                  void load();
                  void loadSecondary();
                }}
              />
            </div>
            <div className="ov2-hero-note">
              switching restarts the proxy · every harness uses the new
              model from its next request
            </div>
          </div>
        </div>
        <div className="ov2-actions" aria-label="Quick actions">
          <button type="button" className="ov2-action ov2-action-primary" onClick={() => go("chat")}>
            <MessageSquare size={14} aria-hidden="true" /> Open chat
          </button>
          <button type="button" className="ov2-action" onClick={switchModel}>
            <ArrowLeftRight size={14} aria-hidden="true" /> Switch model
          </button>
          <button type="button" className="ov2-action" onClick={() => go("models")}>
            <Boxes size={14} aria-hidden="true" /> Models
          </button>
          <button type="button" className="ov2-action" onClick={() => go("live")}>
            <Activity size={14} aria-hidden="true" /> Live requests
          </button>
          <button type="button" className="ov2-action" onClick={() => go("analytics")}>
            <Gauge size={14} aria-hidden="true" /> Analytics
          </button>
          <button type="button" className="ov2-action" onClick={() => go("keypool")}>
            <KeyRound size={14} aria-hidden="true" /> API keys
          </button>
          <button type="button" className="ov2-action" onClick={() => go("system")}>
            <Server size={14} aria-hidden="true" /> Services
          </button>
          <a className="ov2-action" href={DOCS_URL} target="_blank" rel="noreferrer">
            <BookOpen size={14} aria-hidden="true" /> Docs
            <ArrowUpRight size={12} aria-hidden="true" />
          </a>
        </div>
      </section>

      {/* Every number carries its window. Pool counters are in-memory
          per-key totals — they reset on proxy restart. Latency is the
          mean of each key's last response. Log-tail numbers are the
          ≤400 parsed requests Analytics / Live Requests show. */}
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
            foot: live.reachable ? "all keys · resets on proxy restart" : "proxy down",
          },
          {
            label: "Error rate · pool since proxy start",
            value: metrics.error_rate_pct ?? "—",
            unit: live.reachable ? "%" : undefined,
            foot: live.reachable ? "pool errors ÷ pool requests" : "proxy down",
            tone: (metrics.error_rate_pct ?? 0) > 5 ? "bad" : undefined,
          },
          {
            label: "Avg latency · last response per key",
            value: secs(metrics.avg_latency_ms),
            foot: live.reachable ? "mean of keys' most recent upstream response" : "proxy down",
          },
          {
            label: "Requests · log tail",
            value: fmt(metrics.session_requests),
            foot: "last ≤400 parsed requests",
          },
          {
            label: "Failed · log tail",
            value: fmt(metrics.session_failed),
            foot:
              metrics.session_requests
                ? `${(((metrics.session_failed || 0) / metrics.session_requests) * 100).toFixed(1)}% of log tail`
                : "last ≤400 parsed requests",
            tone: (metrics.session_failed || 0) > 0 ? "warn" : "ok",
          },
          {
            label: "Healthy keys · live now",
            value: live.reachable ? `${fmt(k.healthy)}/${fmt(k.total)}` : "—",
            foot: live.reachable
              ? `${fmt(k.cooling ?? 0)} cooling · ${fmt(k.suspended ?? 0)} suspended`
              : configured?.keyless
                ? "keyless provider · proxy down"
                : `${fmt(configured?.total)} configured · proxy down`,
          },
          {
            label: "Tokens · all stored sessions",
            value: totalTokens === null ? "—" : compactTokens(totalTokens),
            foot: "provider-reported · dashes elsewhere mean unreported",
          },
        ]}
      />

      <div className="grid grid-2-wide" style={{ marginBottom: 12 }}>
        <Card
          title="Traffic"
          sub={
            series.length
              ? `sampled series · ${series.length} buckets${analytics ? ` · every ${analytics.interval_seconds}s` : ""}`
              : "sampled series · no samples yet"
          }
          link={
            <button className="card-link" onClick={() => go("analytics")}>
              analytics →
            </button>
          }
        >
          {series.length ? (
            <div className="ov2-sparks">
              <div>
                <div className="ov2-spark-label">
                  Active requests <strong>{fmt(series[series.length - 1]?.active_reqs)}</strong>
                </div>
                <Spark data={series.map((x) => x.active_reqs ?? 0)} />
              </div>
              <div>
                <div className="ov2-spark-label">
                  Error rate % <strong>{series[series.length - 1]?.error_rate ?? "—"}</strong>
                </div>
                <Spark data={series.map((x) => x.error_rate ?? 0)} color="var(--bad)" />
              </div>
              <div>
                <div className="ov2-spark-label">
                  Avg latency{" "}
                  <strong>{secs(series[series.length - 1]?.avg_latency_ms)}</strong>
                </div>
                <Spark
                  data={series.map((x) => x.avg_latency_ms ?? 0)}
                  color="var(--info)"
                />
              </div>
            </div>
          ) : (
            <Empty>No traffic samples yet — they appear once the proxy serves requests.</Empty>
          )}
          {topModels.length > 0 && (
            <div style={{ marginTop: 14 }}>
              <div className="ov2-subhead">Top models · session log window</div>
              {topModels.map((m) => (
                <div className="ov2-model-row" key={`${m.provider || ""}|${m.model}`}>
                  <button
                    type="button"
                    className="row-link mono ov2-model-name"
                    title={`See ${m.model} requests in Live`}
                    onClick={() => drillTo({ page: "live", q: m.model }, go)}
                  >
                    {m.model}
                  </button>
                  <span className="ov2-model-bar" aria-hidden="true">
                    <span
                      style={{
                        width: `${topModelTotal ? (m.requests / topModelTotal) * 100 : 0}%`,
                      }}
                    />
                  </span>
                  <span className="ov2-model-num">
                    {fmt(m.requests)} req
                    {m.errors ? ` · ${fmt(m.errors)} err` : ""}
                  </span>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card
          title="Recent requests"
          sub={
            liveData
              ? `log tail · ${fmt(liveData.summary?.total)} parsed · ${fmt(liveData.summary?.failed)} failed · avg ${secs(liveData.summary?.avg_latency_ms)}`
              : "log tail"
          }
          link={
            <button className="card-link" onClick={() => go("live")}>
              live →
            </button>
          }
        >
          {!liveData ? (
            <div className="skeleton" style={{ height: 180 }} />
          ) : recent.length ? (
            <div className="activity">
              {recent.map((r) => (
                <div className="activity-row" key={r.id}>
                  <Badge
                    tone={
                      r.state === "done"
                        ? "ok"
                        : r.state === "failed" || r.state === "stalled"
                          ? "bad"
                          : "muted"
                    }
                  >
                    {r.status ?? r.state ?? "—"}
                  </Badge>
                  <button
                    type="button"
                    className="row-link mono ov2-req-model"
                    title={`Inspect request ${r.id}`}
                    onClick={() =>
                      drillTo({ page: "live", q: r.id, requestId: r.id }, go)
                    }
                  >
                    {r.model || r.id}
                  </button>
                  <span className="ov2-req-meta">
                    {r.provider && r.provider !== "unknown" ? `${r.provider} · ` : ""}
                    {secs(r.duration_ms)}
                  </span>
                  <span
                    className="activity-time mono"
                    title={`${absTimeSec(r.ts)} · ${relTime(r.ts)}`}
                  >
                    {relTime(r.ts)}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <Empty>No requests in the log tail yet.</Empty>
          )}
        </Card>
      </div>

      {/* Every provider, real logo, honest status: only the active one
          has live health; the rest report traffic seen in the session
          log window, or idle. No invented probes. */}
      <Card
        title="Providers"
        sub="status from live key health (active) and session log traffic (the rest) · select one to open Models"
        link={
          <button className="card-link" onClick={() => go("models")}>
            models →
          </button>
        }
        style={{ marginBottom: 12 }}
      >
        {!providers ? (
          <div className="skeleton" style={{ height: 160 }} />
        ) : (
          TIER_ORDER.map((tier) => {
            const ps = providerList.filter((p) => (p.tier || p.category) === tier);
            if (!ps.length) return null;
            return (
              <div key={tier} className="ov2-tier">
                <div
                  className="ov2-tier-head"
                  style={tier === "paid" ? { color: "var(--bad)" } : undefined}
                >
                  {tier === "free"
                    ? "Free tier"
                    : tier === "no_api_key"
                      ? "No API key required"
                      : tier === "paid"
                        ? "Paid tier — billed to your account"
                        : "Local models"}
                </div>
                <div className="ov2-provider-grid">
                  {ps.map((p) => {
                    const isActive = p.key === activeProvider;
                    const t = traffic.get(p.key);
                    const errPct = t?.requests ? (t.errors / t.requests) * 100 : 0;
                    return (
                      <button
                        type="button"
                        key={p.key}
                        className={`ov2-provider${isActive ? " ov2-provider-active" : ""}`}
                        onClick={() => go("models")}
                        title={`${p.label}${p.description ? ` — ${p.description}` : ""}`}
                      >
                        <ProviderLogo providerKey={p.key} label={p.label} />
                        <span className="ov2-provider-text">
                          <span className="ov2-provider-name">
                            {p.label}
                            {isActive && <Badge tone="info">active</Badge>}
                          </span>
                          <span className="ov2-provider-sub">
                            {p.requires_key ? "API key" : tier === "local" ? "your hardware" : "no key needed"}
                            {p.description ? ` · ${p.description}` : ""}
                          </span>
                        </span>
                        <span className="ov2-provider-status">
                          {isActive ? (
                            <Badge tone={!live.reachable ? "bad" : healthOk ? "ok" : "warn"}>
                              {!live.reachable
                                ? "proxy down"
                                : healthOk
                                  ? `${healthyPct.toFixed(0)}% keys healthy`
                                  : "degraded"}
                            </Badge>
                          ) : t?.requests ? (
                            <Badge tone={errPct > 5 ? "warn" : "muted"}>
                              {fmt(t.requests)} req · {errPct.toFixed(1)}% err
                            </Badge>
                          ) : (
                            <Badge tone="muted">idle</Badge>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              </div>
            );
          })
        )}
      </Card>

      <div className="grid grid-2" style={{ marginBottom: 12 }}>
        <Card
          title="Machine"
          sub={
            hardware?.host
              ? `${hardware.host.hostname || "this machine"} · ${hardware.host.os || ""} ${hardware.host.arch || ""}`.trim()
              : "hardware detection"
          }
        >
          {!hw ? (
            <div className="skeleton" style={{ height: 150 }} />
          ) : !hardware ? (
            <Empty>{hw.error || "Hardware detection is not available."}</Empty>
          ) : (
            <>
              <div className="ov2-machine">
                <div className="ov2-machine-item">
                  <div className="ov2-machine-label">CPU</div>
                  <div className="ov2-machine-value">
                    {hardware.cpu?.logical_cores
                      ? `${hardware.cpu.logical_cores} threads`
                      : "—"}
                    {hardware.cpu?.physical_cores
                      ? ` · ${hardware.cpu.physical_cores} cores`
                      : ""}
                  </div>
                  <div className="ov2-machine-sub">{cpuModel || "model not reported"}</div>
                </div>
                <div className="ov2-machine-item">
                  <div className="ov2-machine-label">RAM</div>
                  <div className="ov2-machine-value">{gb(ramTotal)}</div>
                  <div className="ov2-machine-sub">
                    {ramAvail != null
                      ? `${gb(ramAvail)} available at detection`
                      : "available not reported"}
                  </div>
                  {ramUsedPct !== null && (
                    <div className="ov2-meter" aria-hidden="true">
                      <span style={{ width: `${ramUsedPct}%` }} />
                    </div>
                  )}
                </div>
                <div className="ov2-machine-item">
                  <div className="ov2-machine-label">Disk free</div>
                  <div className="ov2-machine-value">
                    {diskFreeGb === null ? "—" : `${diskFreeGb} GB`}
                  </div>
                  <div className="ov2-machine-sub">on the Atlas install volume</div>
                </div>
                <div className="ov2-machine-item">
                  <div className="ov2-machine-label">GPU</div>
                  <div className="ov2-machine-value ov2-machine-gpu">
                    {gpu?.name || "none detected"}
                  </div>
                  <div className="ov2-machine-sub">
                    {gpu?.memory?.total_bytes
                      ? `${gb(gpu.memory.total_bytes)} ${gpu.memory.kind || "VRAM"}`
                      : gpu
                        ? "memory not reported"
                        : "local models run on CPU here"}
                  </div>
                </div>
              </div>
              <div className="hint" style={{ marginTop: 10 }}>
                Capacity from hardware detection
                {hardware.detected_at ? ` (${hardware.detected_at})` : ""} — the API
                reports no live CPU/RAM usage, so none is shown.
              </div>
            </>
          )}
        </Card>

        <Card
          title="Services"
          sub={
            sys?.version
              ? `dashboard ${sys.version.dashboard || "—"} · commit ${sys.version.commit || "—"}${sys.version.branch ? ` · ${sys.version.branch}` : ""}${sys.version.dirty ? " · dirty tree" : ""}`
              : "proxy + dashboard"
          }
          link={
            <button className="card-link" onClick={() => go("system")}>
              services →
            </button>
          }
        >
          {!sys ? (
            <div className="skeleton" style={{ height: 150 }} />
          ) : (
            <>
              <div className="activity">
                <div className="activity-row">
                  <span
                    className="activity-dot"
                    style={{ background: live.reachable ? "var(--ok)" : "var(--bad)" }}
                  />
                  <span>Proxy</span>
                  <span className="ov2-svc-meta">
                    {live.reachable
                      ? "reachable"
                      : runtime.running
                        ? "running, not answering"
                        : "stopped"}{" "}
                    · via {supervisor}
                    {proxyUnit.pid || sys.process?.pid
                      ? ` · pid ${proxyUnit.pid || sys.process?.pid}`
                      : ""}
                    {config.listen ? ` · ${config.listen}` : ""}
                  </span>
                </div>
                <div className="activity-row">
                  <span
                    className="activity-dot"
                    style={{
                      background: dashUnit.active === "active" ? "var(--ok)" : "var(--warn)",
                    }}
                  />
                  <span>Dashboard</span>
                  <span className="ov2-svc-meta">
                    {dashUnit.active || "running"}
                    {dashUnit.supervisor && dashUnit.supervisor !== "systemd"
                      ? ` · via ${dashUnit.supervisor}`
                      : " · via systemd"}
                    {dashUnit.pid ? ` · pid ${dashUnit.pid}` : ""}
                    {diag?.port ? ` · port ${diag.port}` : ""}
                  </span>
                </div>
                {(sys.health?.checks || []).map((c) => (
                  <div className="activity-row" key={c.name}>
                    <span
                      className="activity-dot"
                      style={{
                        background:
                          c.ok == null ? "var(--text-3)" : c.ok ? "var(--ok)" : "var(--bad)",
                      }}
                    />
                    <span>{c.name}</span>
                    <span
                      className="ov2-svc-meta"
                      style={c.ok === false ? { color: "var(--bad)" } : undefined}
                    >
                      {c.detail}
                    </span>
                  </div>
                ))}
              </div>
              {(sys.process?.threads || sys.process?.vms) && (
                <div className="hint" style={{ marginTop: 10 }}>
                  Proxy process: {sys.process?.threads || "—"} threads · RSS{" "}
                  {sys.process?.vms || "—"}
                  {proxyUnit.since ? ` · since ${proxyUnit.since}` : ""}
                </div>
              )}
            </>
          )}
        </Card>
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
                ["Provider", activeLabel],
                ["Default model", activeModel || "—"],
                ["Context window", config.context_window ? `${Math.round(config.context_window / 1000)}K` : "—"],
                ["Concurrency / key", String(config.max_concurrent_per_key ?? "—")],
                ["In flight", fmt(k.in_flight)],
                ...(busiestKey
                  ? [
                      [
                        "Busiest key · session",
                        `#${busiestKey.index} · ${fmt(busiestKey.requests)} req · ${fmt(busiestKey.errors)} err · ${busiestKey.state}`,
                      ] as [string, string],
                    ]
                  : []),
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

      <div className="grid grid-2">
        {d.errors?.length ? (
          <Card
            title="Latest errors"
            sub={`log tail · grouped by request — select one to inspect${d.errors[0]?.ts ? ` · newest ${relTime(d.errors[0].ts)}` : ""}`}
            link={
              <button
                className="card-link"
                onClick={() => drillTo({ page: "live", failedOnly: true }, go)}
              >
                all failed →
              </button>
            }
          >
            <div className="activity">
              {Object.values(
                d.errors.reduce((acc: Record<string, any>, e: any) => {
                  const key = `${e.id || ""}|${e.status ?? ""}|${(e.detail || "").replace(/attempt=\d+/g, "attempt=N")}`;
                  if (acc[key]) acc[key].count += 1;
                  else acc[key] = { ...e, count: 1 };
                  return acc;
                }, {}),
              ).map((e: any, i: number) => (
                <div className="activity-row" key={i}>
                  <Badge tone="bad">
                    {e.status ?? "ERR"}
                    {e.count > 1 ? ` ×${e.count}` : ""}
                  </Badge>
                  {e.id ? (
                    <button
                      type="button"
                      className="row-link mono"
                      title={`Inspect request ${e.id}`}
                      onClick={() =>
                        drillTo(
                          { page: "live", q: e.id, requestId: e.id, failedOnly: true },
                          go,
                        )
                      }
                    >
                      {e.id}
                    </button>
                  ) : (
                    <span className="mono" style={{ fontSize: 12 }}>—</span>
                  )}
                  <span className="ov2-err-detail">{e.detail}</span>
                  <span
                    className="activity-time mono"
                    title={e.ts ? `${absTimeSec(e.ts)} · ${relTime(e.ts)}` : undefined}
                  >
                    {e.ts ? shortDate(e.ts) : ""}
                  </span>
                </div>
              ))}
            </div>
          </Card>
        ) : (
          <Card title="Latest errors" sub="log tail">
            <Empty>No errors in the log tail. </Empty>
          </Card>
        )}

        <Card
          title="Recent activity"
          sub="dashboard audit trail · newest first"
          link={
            <button className="card-link" onClick={() => go("security")}>
              security →
            </button>
          }
        >
          {audit.length ? (
            <div className="activity">
              {audit.map((a, i) => (
                <div className="activity-row" key={`${a.ts}-${i}`}>
                  <span className="ov2-audit-event">{a.event}</span>
                  <span className="ov2-err-detail">
                    {[a.actor, a.detail].filter(Boolean).join(" · ")}
                  </span>
                  <span
                    className="activity-time mono"
                    title={`${absTimeSec(a.ts)} · ${relTime(a.ts)}`}
                  >
                    {relTime(a.ts)}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <Empty>No audit events recorded yet.</Empty>
          )}
        </Card>
      </div>
    </>
  );
}

/* Scoped to .ov2-* so nothing leaks into other pages. Black surfaces
   and the blue/purple accent come from the theme tokens (the chat
   vibe), so Appearance themes still recolour the chrome — provider
   logos above are the one thing that never recolours. */
const OVERVIEW_CSS = `
.ov2-hero{position:relative;border:1px solid var(--accent-line);border-radius:var(--r-3);
  background:linear-gradient(135deg,var(--accent-wash),transparent 55%),var(--surface);
  padding:var(--s-5);margin-bottom:var(--s-4);overflow:hidden}
.ov2-hero::before{content:"";position:absolute;inset:0 0 auto 0;height:2px;
  background:linear-gradient(90deg,var(--accent),#8b5cf6,transparent)}
.ov2-hero-main{display:flex;gap:var(--s-4);align-items:flex-start;flex-wrap:wrap}
.ov2-hero-text{flex:1;min-width:240px}
.ov2-hero-eyebrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap;
  font-size:var(--t-xs);font-weight:650;letter-spacing:.06em;text-transform:uppercase;color:var(--text-2)}
.ov2-dot{width:9px;height:9px;border-radius:50%;flex:none}
.ov2-hero-provider{font-size:28px;font-weight:700;letter-spacing:-.02em;line-height:1.15;margin-top:6px}
.ov2-hero-model{font-size:var(--t-sm);color:var(--accent-hover);overflow-wrap:anywhere;margin-top:2px}
.ov2-hero-meta{font-size:var(--t-xs);color:var(--text-3);margin-top:8px}
.ov2-hero-side{display:flex;flex-direction:column;gap:8px;align-items:flex-end;max-width:100%}
.ov2-hero-note{font-size:var(--t-2xs);color:var(--text-3);text-align:right;max-width:320px}
.ov2-logo{display:inline-flex;align-items:center;justify-content:center;flex:none;
  border:1px solid var(--border-soft);border-radius:var(--r-2);background:#05060a;color:var(--text-2)}
.ov2-logo-initial{font-weight:700;font-size:15px;color:var(--text-2)}
.ov2-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:var(--s-4);
  padding-top:var(--s-4);border-top:1px solid var(--border-soft)}
.ov2-action{display:inline-flex;align-items:center;gap:6px;padding:7px 14px;border-radius:var(--r-pill);
  border:1px solid var(--border);background:var(--surface-2);color:var(--text);
  font-size:var(--t-sm);font-weight:550;cursor:pointer;text-decoration:none;font-family:inherit;
  transition:border-color var(--dur-fast),background var(--dur-fast)}
.ov2-action:hover{border-color:var(--accent-line);background:var(--accent-wash)}
.ov2-action-primary{background:var(--accent);border-color:var(--accent);color:var(--on-accent)}
.ov2-action-primary:hover{background:var(--accent-hover)}
.ov2-sparks{display:grid;grid-template-columns:repeat(3,1fr);gap:var(--s-4)}
.ov2-spark-label{font-size:var(--t-2xs);font-weight:650;letter-spacing:.08em;
  text-transform:uppercase;color:var(--text-3);margin-bottom:6px}
.ov2-spark-label strong{color:var(--text);letter-spacing:0}
.ov2-subhead{font-size:var(--t-2xs);font-weight:650;letter-spacing:.08em;
  text-transform:uppercase;color:var(--text-3);margin-bottom:8px}
.ov2-model-row{display:flex;align-items:center;gap:10px;padding:4px 0}
.ov2-model-name{flex:0 1 46%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  text-align:left;font-size:12px}
.ov2-model-bar{flex:1;height:6px;border-radius:var(--r-pill);background:var(--surface-3);overflow:hidden}
.ov2-model-bar>span{display:block;height:100%;border-radius:var(--r-pill);
  background:linear-gradient(90deg,var(--accent),#8b5cf6)}
.ov2-model-num{font-size:var(--t-xs);color:var(--text-3);white-space:nowrap;font-variant-numeric:tabular-nums}
.ov2-req-model{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  text-align:left;font-size:12px}
.ov2-req-meta{font-size:var(--t-xs);color:var(--text-3);white-space:nowrap}
.ov2-tier{margin-bottom:var(--s-4)}
.ov2-tier:last-child{margin-bottom:0}
.ov2-tier-head{font-size:var(--t-2xs);font-weight:700;letter-spacing:.1em;
  text-transform:uppercase;color:var(--text-3);margin-bottom:8px}
.ov2-provider-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:8px}
.ov2-provider{display:flex;align-items:center;gap:10px;text-align:left;width:100%;
  padding:10px 12px;border:1px solid var(--border-soft);border-radius:var(--r-2);
  background:var(--surface-2);color:var(--text);cursor:pointer;font-family:inherit;
  transition:border-color var(--dur-fast),background var(--dur-fast)}
.ov2-provider:hover{border-color:var(--accent-line)}
.ov2-provider-active{border-color:var(--accent-line);background:var(--accent-wash)}
.ov2-provider-text{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
.ov2-provider-name{font-weight:650;font-size:var(--t-sm);display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.ov2-provider-sub{font-size:var(--t-2xs);color:var(--text-3);
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ov2-provider-status{flex:none}
.ov2-machine{display:grid;grid-template-columns:1fr 1fr;gap:var(--s-4)}
.ov2-machine-label{font-size:var(--t-2xs);font-weight:650;letter-spacing:.1em;
  text-transform:uppercase;color:var(--text-3)}
.ov2-machine-value{font-size:20px;font-weight:700;letter-spacing:-.01em;margin-top:3px}
.ov2-machine-gpu{font-size:var(--t-md);overflow-wrap:anywhere}
.ov2-machine-sub{font-size:var(--t-xs);color:var(--text-3);margin-top:2px;overflow-wrap:anywhere}
.ov2-meter{height:6px;border-radius:var(--r-pill);background:var(--surface-3);
  overflow:hidden;margin-top:8px}
.ov2-meter>span{display:block;height:100%;border-radius:var(--r-pill);
  background:linear-gradient(90deg,var(--accent),#8b5cf6)}
.ov2-svc-meta{margin-left:auto;font-size:var(--t-xs);color:var(--text-3);text-align:right}
.ov2-err-detail{color:var(--text-2);overflow:hidden;text-overflow:ellipsis;
  white-space:nowrap;flex:1;min-width:0}
.ov2-audit-event{font-weight:600;font-size:var(--t-sm);white-space:nowrap}
@media (max-width:760px){
  .ov2-sparks{grid-template-columns:1fr}
  .ov2-hero-side{align-items:flex-start}
  .ov2-hero-note{text-align:left}
  .ov2-machine{grid-template-columns:1fr}
  .ov2-provider-grid{grid-template-columns:1fr}
}
`;
