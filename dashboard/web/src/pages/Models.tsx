import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, errorMessage, type ProvidersResult, type ModelCatalogue, type AnalyticsModel } from "../lib/api";
import ModelsLocalPanel from "./ModelsLocalPanel";
import {
  Badge,
  Empty,
  Modal,
  PasswordField,
  LoadError,
  fmt,
} from "../components/ui";
import { useToast } from "../components/Toast";

import {
  SCORE_EXPLAIN,
  recommendedId,
  scoreLabel,
  withActivePinned,
  type CatalogueModel,
} from "../lib/modelCatalogue";
export type { CatalogueModel };

// Catalogue prices are per-token; always show $/1M so rows compare.
const pricePerM = (v: number) =>
  !v ? "$0" : `$${(v * 1_000_000).toFixed(v * 1_000_000 < 0.1 ? 3 : 2)}`;
const clock = (ts: number) => new Date(ts).toLocaleTimeString([], { hour12: false });
// Runtime catalogue rows carry fields the shared type does not declare
// (context_length, modalities, and tool support if a provider sends it).
type RowExtra = {
  context_length?: number; modalities?: string[];
  supported_parameters?: string[]; tools?: boolean; tool_calling?: unknown;
};
const extra = (m: CatalogueModel) => m as CatalogueModel & RowExtra;
function toolLabel(m: CatalogueModel): string | null {
  const e = extra(m);
  if (e.tools === true || e.tool_calling === true) return "tools";
  if (Array.isArray(e.supported_parameters) && e.supported_parameters.includes("tools"))
    return "tools";
  // No tool flag is serialised today; "agentic" is a task hint, not proof.
  if ((m.tasks || []).includes("agentic")) return "agentic";
  return null;
}
type CatCacheEntry = { cat: ModelCatalogue; at: number };
type ProviderVisit = { ok: boolean; count?: number; error?: string; at: number };

/* Real provider logos, paths and fills verbatim from the published
   marks (same set as Overview.tsx / the onboarding front door).
   Never recoloured, never tinted to the theme: filter:none, plain
   dark tile. Dahl and Inferaft publish no mark we hold, and Local
   has no brand, so those get a neutral initial tile, not a fake logo. */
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

function ProviderLogo({ providerKey, label, size = 16 }: {
  providerKey: string; label: string; size?: number;
}) {
  const logo = PROVIDER_LOGOS[providerKey];
  return (
    <span className="mdl-logo" aria-hidden="true">
      {logo ? (
        <svg width={size} height={size} viewBox={logo.viewBox} focusable="false">
          {logo.paths.map((p, i) => (
            <path key={i} d={p.d} fill={p.fill} />
          ))}
        </svg>
      ) : (
        <span className="mdl-logo-initial">{(label || "?").slice(0, 1)}</span>
      )}
    </span>
  );
}

const TIERS = [
  ["free", "Free"],
  ["no_api_key", "No key"],
  ["paid", "Paid · billed"],
  ["local", "Local"],
] as const;

export default function Models() {
  const [base, setBase] = useState<ProvidersResult | null>(null);
  const [usage, setUsage] = useState<AnalyticsModel[]>([]);
  const [err, setErr] = useState("");
  const [provider, setProvider] = useState("");
  const [undo, setUndo] = useState<{ provider: string; model: string } | null>(null);
  const [cat, setCat] = useState<ModelCatalogue | null>(null);
  const [catAt, setCatAt] = useState(0); // when shown catalogue was fetched
  const [catError, setCatError] = useState<{ msg: string; at: number } | null>(null);
  const catCache = useRef(new Map<string, CatCacheEntry>()); // last-good per provider+filter
  const [visits, setVisits] = useState<Record<string, ProviderVisit>>({});
  // Key pool is provider-scoped server-side: counts below are the ACTIVE
  // provider's only. providers() reports no per-provider key presence.
  const [keyPool, setKeyPool] = useState<{ total: number; enabled: number;
    healthy?: number; cooling?: number; suspended?: number } | null>(null);
  const [localInfo, setLocalInfo] = useState<{ count: number; loaded: number;
    running: boolean } | null>(null);
  const [sort, setSort] = useState("recommended");
  const catSeq = useRef(0);
  const [loading, setLoading] = useState(false);
  const [q, setQ] = useState("");
  const [freeOnly, setFreeOnly] = useState(true);
  const [pick, setPick] = useState<CatalogueModel | null>(null);
  const [localUrl, setLocalUrl] = useState("");
  const [localModel, setLocalModel] = useState("");
  const [localKey, setLocalKey] = useState("");
  const [localPw, setLocalPw] = useState("");
  const [localStatus, setLocalStatus] = useState("");
  const [pw, setPw] = useState("");
  const [busy, setBusy] = useState(false);
  const [shownCount, setShownCount] = useState(25);
  const toast = useToast();

  const loadBase = useCallback(async () => {
    try {
      const [b, a, keys, local] = await Promise.allSettled([
        api.modelProviders(), api.analytics(), api.keys(1), api.localInstalled(),
      ]);
      if (b.status === "rejected") throw b.reason;
      setBase(b.value);
      // Land on the ACTIVE provider's catalogue so the running model
      // is in the list you first see (critic: active missing entirely).
      setProvider((cur) => cur || b.value.active?.provider || b.value.resolved?.provider || "openrouter");
      if (a.status === "fulfilled") setUsage(a.value.models || []);
      if (keys.status === "fulfilled")
        setKeyPool({ total: keys.value.pool?.total ?? 0,
          enabled: keys.value.pool?.enabled ?? 0,
          healthy: keys.value.summary?.healthy,
          cooling: keys.value.summary?.cooling,
          suspended: keys.value.summary?.suspended });
      if (local.status === "fulfilled")
        setLocalInfo({ count: local.value.count ?? local.value.models.length,
          loaded: local.value.models.filter((m) => m.loaded).length,
          running: !!(local.value.runtime?.running
            ?? local.value.runtime?.state === "running") });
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
    const cacheKey = `${p}|${free}`;
    // Show last-good instantly (with a refreshing chip) instead of a
    // blank box; a provider with no cache gets skeleton rows.
    const cached = catCache.current.get(cacheKey);
    if (cached) { setCat(cached.cat); setCatAt(cached.at); }
    else { setCat(null); setCatAt(0); }
    setCatError(null);
    setLoading(true);
    const fail = (msg: string) => {
      if (seq !== catSeq.current) return;
      setCatError({ msg, at: Date.now() });
      setVisits((v) => ({ ...v, [p]: { ok: false, error: msg, at: Date.now() } }));
      // Keep last-good on screen; only blank when there is none.
      if (!cached) setCat(null);
    };
    try {
      const r = await api.catalogue(p, refresh, free);
      if (seq !== catSeq.current) return;
      if (r.ok === false) { fail(r.error || "Catalogue fetch failed"); return; }
      const at = Date.now();
      catCache.current.set(cacheKey, { cat: r, at });
      setCat(r); setCatAt(at); setCatError(null);
      setVisits((v) => ({ ...v, [p]: { ok: true, count: r.count ?? r.models.length, at } }));
    } catch (e: unknown) {
      fail(errorMessage(e));
    } finally {
      if (seq === catSeq.current) setLoading(false);
    }
  }, [provider, freeOnly]);

  useEffect(() => { setShownCount(25); }, [q, provider, freeOnly, sort]);
  useEffect(() => {
    void loadBase();
  }, [loadBase]);
  useEffect(() => {
    if (provider) void loadCat(provider, false, freeOnly);
  }, [loadCat, provider, freeOnly]);
  useEffect(() => {
    if (provider !== "local") return;
    api.localSettings().then((r) => {
      setLocalUrl((cur) => cur || r.local.base_url || "http://127.0.0.1:8000");
      setLocalModel((cur) => cur || r.local.model || "");
    }).catch(() => {});
  }, [provider]);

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
    if (sort !== "recommended") {
      const pinned = ms.filter((m) => m.pinnedActive);
      const rest = ms.filter((m) => !m.pinnedActive);
      if (sort === "cheapest")
        rest.sort((a, b) => (a.prompt_price + a.completion_price)
          - (b.prompt_price + b.completion_price));
      else if (sort === "context")
        rest.sort((a, b) => (extra(b).context_length || 0)
          - (extra(a).context_length || 0));
      else if (sort === "errors") {
        const rate = (id: string) =>
          usage.find((u) => u.model === id)?.error_rate ?? -1;
        rest.sort((a, b) => rate(a.id) - rate(b.id));
      }
      ms = [...pinned, ...rest];
    }
    return ms;
  }, [cat, q, activeIdEarly, activeProviderEarly, provider, sort, usage]);
  const usageById = useMemo(
    () => new Map(usage.map((u) => [u.model, u])), [usage]);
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

  const selectedMeta = (base.providers || []).find((p) => p.key === provider);
  const selectedPaid = selectedMeta?.tier === "paid";
  const activeId = base.active?.model || base.resolved?.default_model;
  const activeProvider = base.active?.provider || base.resolved?.provider;
  const activeLabel =
    (base.providers || []).find((p) => p.key === activeProvider)?.label || activeProvider;

  // Dot + sublabel per provider, from real signals only: the active
  // provider's key pool, catalogue results this session, local installs.
  // Non-active key presence is not reported by the API, so it says so.
  const providerState = (p: { key: string; tier?: string; category?: string;
    requires_key?: boolean }) => {
    const visit = visits[p.key];
    const authError = !!visit && !visit.ok
      && /api.?key|auth|401|403|unauthor|forbidden/i.test(visit.error || "");
    if (p.key === "local")
      return localInfo
        ? { dot: localInfo.loaded || localInfo.running ? "var(--ok)" : "var(--text-3)",
            sub: `${localInfo.count} installed${localInfo.loaded ? ` · ${localInfo.loaded} loaded` : ""}`,
            grey: localInfo.count === 0 }
        : { dot: "var(--text-3)", sub: "local", grey: false };
    if (p.key === activeProvider && p.requires_key && keyPool) {
      if (keyPool.total === 0)
        return { dot: "var(--bad)", sub: "active · no key — add key →", grey: true };
      const sick = (keyPool.cooling || 0) + (keyPool.suspended || 0);
      return { dot: sick ? "var(--warn)" : "var(--ok)",
        sub: `active · ${keyPool.enabled}/${keyPool.total} keys${keyPool.healthy !== undefined ? ` · ${keyPool.healthy} healthy` : ""}${sick ? ` · ${sick} cooling/suspended` : ""}`,
        grey: false };
    }
    if (authError)
      return { dot: "var(--bad)", sub: "no key — add key →", grey: true };
    if (visit && !visit.ok)
      return { dot: "var(--bad)", sub: "catalogue error", grey: false };
    if (!p.requires_key)
      return { dot: p.key === activeProvider || visit?.ok ? "var(--ok)" : "var(--text-3)",
        sub: `${p.key === activeProvider ? "active · " : ""}no key needed`, grey: false };
    if (visit?.ok)
      return { dot: "var(--ok)", sub: `${fmt(visit.count ?? 0)} models · key not reported`, grey: false };
    return { dot: "transparent", sub: p.key === activeProvider ? "active · needs key" : "needs key",
      grey: p.tier === "paid" };
  };

  return (
    <div className="mdl">
      <style>{MODELS_CSS}</style>

      {/* Compact header: title, what's actually running, refresh. */}
      <div className="mdl-head">
        <h1 className="mdl-title">Models</h1>
        <div className="mdl-active" title={activeId ? `${activeLabel} · ${activeId}` : undefined}>
          {activeProvider && (
            <ProviderLogo providerKey={activeProvider} label={activeLabel || "?"} size={15} />
          )}
          <span className="mdl-active-provider">{activeLabel}</span>
          <span className="mdl-active-model mono">{activeId || "—"}</span>
          <Badge tone="ok">active</Badge>
        </div>
        <button
          className="btn btn-sm mdl-refresh"
          disabled={loading}
          onClick={() => loadCat(provider, true, freeOnly)}
        >
          {loading ? "Fetching…" : "Refresh catalogue"}
        </button>
      </div>

      {undo && (
        <div className="model-picker-undo mdl-undo" role="status">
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

      {/* Provider selector: grouped pills, browse-only until Switch. */}
      <div className="mdl-providers">
        {TIERS.map(([tier, heading]) => {
          const ps = (base.providers || []).filter((p) => (p.tier || p.category) === tier);
          if (!ps.length) return null;
          return (
            <div className="mdl-tier" key={tier}>
              <span className={`mdl-tier-label${tier === "paid" ? " paid" : ""}`}>{heading}</span>
              <div className="mdl-pills" role="group"
                aria-label={`${heading} catalogue providers (browse only, does not switch)`}>
                {ps.map((p) => {
                  const st = providerState(p);
                  const selected = provider === p.key;
                  return (
                    <button
                      key={p.key}
                      type="button"
                      className={`mdl-pill${selected ? " on" : ""}${st.grey && !selected ? " grey" : ""}`}
                      aria-pressed={selected}
                      title={`${p.label}: ${st.sub}${p.description ? ` — ${p.description}` : ""}`}
                      onClick={() => { setProvider(p.key); if (tier === "paid") setFreeOnly(false); }}
                    >
                      <ProviderLogo providerKey={p.key} label={p.label} />
                      <span className="mdl-pill-label">{p.label}</span>
                      <span aria-hidden className="mdl-dot"
                        style={{ background: st.dot,
                          border: st.dot === "transparent" ? "1px solid var(--text-3)" : "none" }} />
                      {p.key === activeProvider && <Badge tone="ok">active</Badge>}
                    </button>
                  );
                })}
              </div>
            </div>
          );
        })}
      </div>

      {/* Search / sort / free-all, one inline toolbar. */}
      <div className="mdl-toolbar">
        <input
          className="input mdl-search"
          placeholder={`Search ${selectedMeta?.label || provider} models`}
          aria-label="Search models"
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        <select className="input mdl-sort" aria-label="Sort models" value={sort}
          onChange={(e) => setSort(e.target.value)}>
          <option value="recommended">Recommended</option>
          <option value="cheapest">Cheapest</option>
          <option value="context">Biggest context</option>
          <option value="errors">Lowest observed error</option>
        </select>
        {!selectedPaid && (
          <div className="seg" role="group" aria-label="Price filter">
            <button className={freeOnly ? "on hot" : ""} aria-pressed={freeOnly}
              onClick={() => setFreeOnly(true)}>free</button>
            <button className={!freeOnly ? "on" : ""} aria-pressed={!freeOnly}
              onClick={() => setFreeOnly(false)}>all</button>
          </div>
        )}
        <span className="mdl-count">
          {cat
            ? `${fmt(cat.count ?? 0)} ${selectedPaid ? "paid " : freeOnly ? "free " : ""}models · ${cat.source === "live" ? "live" : "cache"}${catAt ? ` ${clock(catAt)}` : ""}${loading ? " · refreshing…" : ""}`
            : loading ? "fetching…" : ""}
        </span>
      </div>

      {selectedPaid && (
        <div className="mdl-paid-note" role="note">
          Paid tier — switching bills usage to your {selectedMeta?.label} account.
        </div>
      )}

      {provider === "local" && (
        <ModelsLocalPanel onSwitched={loadBase} customForm={<>
          <div className="row" style={{ flexWrap: "wrap", gap: 8 }}>
            <input className="input" style={{ width: 280, maxWidth: "100%" }} placeholder="http://127.0.0.1:8000"
              aria-label="Local model URL" value={localUrl}
              onChange={(e) => setLocalUrl(e.target.value)} />
            <input className="input" style={{ width: 220, maxWidth: "100%" }} placeholder="model name"
              aria-label="Local model name" value={localModel}
              onChange={(e) => setLocalModel(e.target.value)} />
            <input className="input" style={{ width: 180, maxWidth: "100%" }} placeholder="API key (optional)"
              aria-label="Local API key (optional)" type="password" value={localKey}
              onChange={(e) => setLocalKey(e.target.value)} />
            <button className="btn" disabled={busy} onClick={async () => {
              setBusy(true); setLocalStatus("");
              try {
                const r = await api.testLocal(localUrl, localKey || undefined, localPw || undefined);
                if (r.ok) {
                  setLocalStatus(`Connected — ${r.count ?? r.models.length} model(s) found.`);
                  if (!localModel && r.models[0]) setLocalModel(r.models[0].id);
                  void loadCat("local", true, freeOnly);
                } else setLocalStatus(r.error || "Could not connect.");
              } catch (e: unknown) { setLocalStatus(errorMessage(e)); }
              finally { setBusy(false); }
            }}>Test connection</button>
          </div>
          <div className="row" style={{ flexWrap: "wrap", gap: 8, marginTop: 8 }}>
            <PasswordField value={localPw} onChange={setLocalPw} />
            <button className="btn" disabled={busy || !localUrl || !localModel} onClick={async () => {
              setBusy(true);
              try {
                await api.saveLocal(localUrl, localModel, localKey, localPw);
                toast(`Local model saved — ${localModel} via ${localUrl}`);
                setLocalPw(""); await loadBase();
              } catch (e: unknown) { toast(errorMessage(e), "bad"); }
              finally { setBusy(false); }
            }}>Save &amp; switch to local</button>
            {localStatus && <span className="card-sub">{localStatus}</span>}
          </div>
        </>} />
      )}

      <div className="mdl-footnote" title={SCORE_EXPLAIN}>
        Prices $/1M tokens in / out · Score: ranked fit, not a benchmark winner
        {!freeOnly && cat && (cat.count ?? 0) <= 12
          ? " · full cached catalogue — Refresh to refetch paid models too"
          : ""}
      </div>

      {catError && (
        <div className="form-error mdl-error" role="alert">
          <span>
            Catalogue failed for {provider}: {catError.msg}
            {cat ? ` — showing last good${catAt ? ` from ${clock(catAt)}` : ""}.` : ""}
          </span>
          <button className="btn btn-sm" disabled={loading}
            onClick={() => void loadCat(provider, true, freeOnly)}>
            Retry
          </button>
        </div>
      )}

      {loading && !cat ? (
        <div aria-busy="true" aria-label={`Fetching ${provider} catalogue`}>
          <div className="card-sub" style={{ marginBottom: 8 }}>
            Fetching {provider} catalogue…
          </div>
          {[92, 78, 85, 70, 88, 64].map((w, i) => (
            <div key={i} className="skeleton"
              style={{ height: 34, marginBottom: 6, width: `${w}%` }} />
          ))}
        </div>
      ) : !cat ? (
        <Empty>
          No catalogue loaded for {provider}
          {catError ? " — retry above." : "."}
        </Empty>
      ) : models.length ? (
        <>
          <table className="mdl-table">
            <thead>
              <tr>
                <th>Model</th>
                <th className="num mdl-col-hide">Context</th>
                <th className="num mdl-col-hide">Price</th>
                <th className="mdl-col-hide">Tools</th>
                <th aria-label="Switch" />
              </tr>
            </thead>
            <tbody>
              {models.slice(0, shownCount).map((m) => {
                const active = m.id === activeId && provider === activeProvider;
                const seen = usageById.get(m.id);
                const tools = toolLabel(m);
                const vision = (extra(m).modalities || []).includes("image");
                const price = m.is_free && !selectedPaid
                  ? "free"
                  : `${pricePerM(m.prompt_price)} / ${pricePerM(m.completion_price)}${selectedPaid ? " · PAID" : ""}`;
                return (
                  <tr key={m.id} className={active ? "mdl-row active" : "mdl-row"}>
                    <td className="mdl-cell-model">
                      <div className="mdl-model-name">
                        <span className="mdl-model-title">{m.name || m.id}</span>
                        {active && <Badge tone="ok">active</Badge>}
                        {!active && m.id === recommended && <Badge tone="info">recommended</Badge>}
                      </div>
                      <div className="mdl-model-id mono">{m.id}</div>
                      <div className="model-meta-sm">
                        {m.context} context · {price}
                        {tools && ` · ${tools}`}
                        {vision && " · vision"}
                        {seen && ` · ${seen.error_rate}% err (${fmt(seen.requests)} req)`}
                        {scoreLabel(m.score_hint) !== "—" && ` · score ${scoreLabel(m.score_hint)}`}
                      </div>
                      {(vision || seen || scoreLabel(m.score_hint) !== "—") && (
                        <div className="mdl-model-meta">
                          {vision && <span>vision</span>}
                          {seen && (
                            <span title={`${fmt(seen.requests)} requests · ${fmt(seen.errors)} errors in your proxy log this session`}
                              style={{ color: seen.error_rate > 20 ? "var(--bad)"
                                : seen.error_rate > 5 ? "var(--warn)" : undefined }}>
                              {seen.error_rate}% err · {fmt(seen.requests)} req
                            </span>
                          )}
                          {scoreLabel(m.score_hint) !== "—" && (
                            <span title={SCORE_EXPLAIN}>score {scoreLabel(m.score_hint)}</span>
                          )}
                        </div>
                      )}
                    </td>
                    <td className="num mdl-col-hide"
                      title={extra(m).context_length ? `${fmt(extra(m).context_length!)} tokens` : undefined}>
                      {m.context}
                    </td>
                    <td className="num mdl-col-hide">
                      {m.is_free && !selectedPaid ? (
                        <Badge tone="ok">free</Badge>
                      ) : (
                        <span className="mdl-price">
                          {pricePerM(m.prompt_price)} / {pricePerM(m.completion_price)}
                          {selectedPaid && <> <Badge tone="bad">PAID</Badge></>}
                        </span>
                      )}
                    </td>
                    <td className="mdl-col-hide">
                      {tools
                        ? <Badge tone={tools === "tools" ? "ok" : "muted"}>{tools}</Badge>
                        : <span className="mdl-dash" title="Provider catalogue does not report tool support">—</span>}
                    </td>
                    <td className="mdl-cell-switch">
                      {!active && (
                        <button className="btn btn-sm"
                          onClick={() => { setPick(m); setPw(""); }}>
                          Switch
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <div className="pager mdl-pager">
            <span className="pager-info">
              {Math.min(shownCount, models.length)} of {fmt(models.length)} matching
              {models.some((m) => m.pinnedActive) ? " (incl. pinned active)" : ""}
              {q.trim() ? ` · search “${q.trim()}”` : ""}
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
        <Empty>{q.trim() ? <>No models match “{q}”</> : <>Catalogue returned no models for {provider}</>}</Empty>
      )}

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
          <p className="mdl-modal-note">
            <strong>{pick.provider || provider}</strong> · <strong>{pick.id}</strong> —
            writes the routing file and restarts the proxy; in-flight requests drop.
          </p>
          <PasswordField value={pw} onChange={setPw} />
        </Modal>
      )}
    </div>
  );
}

/* Models-page-only styles (mdl- prefix; shared shell.css untouched so
   concurrent page work cannot collide). Tokens only — black/blue-purple
   Atlas theme, logos never recoloured. */
const MODELS_CSS = `
.mdl{min-width:0;max-width:100%}
.mdl-head{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px;min-width:0}
.mdl-title{font-size:var(--t-xl);font-weight:700;margin:0;flex:none}
.mdl-active{display:flex;align-items:center;gap:8px;min-width:0;flex:1 1 auto;
  padding:5px 10px 5px 6px;border:1px solid var(--accent-line,var(--border));
  border-radius:var(--r-pill);background:var(--accent-wash)}
.mdl-active-provider{font-weight:650;font-size:var(--t-sm);flex:none}
.mdl-active-model{font-size:12px;color:var(--text-2);min-width:0;
  overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mdl-refresh{flex:none;margin-left:auto}
.mdl-undo{margin-bottom:12px}
.mdl-logo{display:inline-flex;align-items:center;justify-content:center;flex:none;
  width:26px;height:26px;border-radius:7px;background:var(--surface-2);
  border:1px solid var(--border-soft)}
.mdl-logo svg,.mdl-logo img{filter:none!important;display:block}
.mdl-logo-initial{font-weight:700;font-size:12px;color:var(--text-2)}
.mdl-providers{display:flex;flex-direction:column;gap:7px;margin-bottom:14px;min-width:0}
.mdl-tier{display:flex;align-items:center;gap:10px;min-width:0}
.mdl-tier-label{flex:0 0 92px;font-size:var(--t-2xs);font-weight:700;
  letter-spacing:.06em;text-transform:uppercase;color:var(--text-3)}
.mdl-tier-label.paid{color:var(--bad)}
.mdl-pills{display:flex;flex-wrap:wrap;gap:6px;min-width:0}
.mdl-pill{display:inline-flex;align-items:center;gap:7px;padding:4px 10px 4px 5px;
  border:1px solid var(--border-soft);border-radius:var(--r-pill);
  background:var(--surface);color:var(--text-2);font:inherit;font-size:var(--t-sm);
  cursor:pointer;min-height:36px;max-width:100%}
.mdl-pill:hover{border-color:var(--border);color:var(--text)}
.mdl-pill.on{border-color:var(--accent-line,var(--accent));background:var(--accent-wash);color:var(--text)}
.mdl-pill.grey{opacity:.55}
.mdl-pill-label{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mdl-dot{width:7px;height:7px;border-radius:50%;flex:none}
.mdl-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:10px;min-width:0}
.mdl-search{flex:1 1 180px;min-width:0}
.mdl-sort{flex:0 1 auto;min-width:0}
.mdl-count{margin-left:auto;font-size:var(--t-xs);color:var(--text-3);white-space:nowrap}
.mdl-paid-note{margin-bottom:10px;padding:7px 10px;border:1px solid var(--bad-wash);
  border-radius:var(--r-2);background:var(--bad-wash);color:var(--bad);font-size:var(--t-sm)}
.mdl-footnote{font-size:var(--t-xs);color:var(--text-3);margin-bottom:8px}
.mdl-error{margin-bottom:10px;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mdl-table{width:100%;max-width:100%;border-collapse:collapse;table-layout:fixed;
  border:1px solid var(--border-soft);border-radius:var(--r-3);overflow:hidden;
  background:var(--surface)}
.mdl-table th{font-size:var(--t-2xs);font-weight:700;letter-spacing:.06em;
  text-transform:uppercase;color:var(--text-3);text-align:left;
  padding:8px 12px;border-bottom:1px solid var(--border-soft)}
.mdl-table td{padding:9px 12px;border-bottom:1px solid var(--border-soft);
  vertical-align:middle;min-width:0}
.mdl-table tbody tr:last-child td{border-bottom:none}
.mdl-table th.num,.mdl-table td.num{text-align:right}
.mdl-table th:nth-child(2){width:84px}
.mdl-table th:nth-child(3){width:132px}
.mdl-table th:nth-child(4){width:76px}
.mdl-table th:nth-child(5){width:88px}
.mdl-row:hover{background:var(--surface-2)}
.mdl-row.active{background:var(--accent-wash)}
.mdl-model-name{display:flex;align-items:center;gap:7px;min-width:0;flex-wrap:wrap}
.mdl-model-title{font-weight:600;font-size:var(--t-sm);overflow-wrap:anywhere}
.mdl-model-id{font-size:11.5px;color:var(--text-3);overflow-wrap:anywhere;margin-top:1px}
.mdl-model-meta{display:flex;gap:10px;flex-wrap:wrap;font-size:11.5px;
  color:var(--text-3);margin-top:2px}
.mdl-price{font-size:var(--t-sm);white-space:nowrap}
.mdl-dash{color:var(--text-3)}
.mdl-cell-switch{text-align:right}
.mdl-pager{margin-top:10px}
.mdl-modal-note{font-size:12px;color:var(--text-2);margin-bottom:12px;overflow-wrap:anywhere}
/* iPad portrait / narrow: context+price+tools fold into .model-meta-sm
   (shell.css shows it <=640px; widen that here so nothing overflows). */
@media (max-width:900px){
  .mdl .model-meta-sm{display:block}
  .mdl-model-meta{display:none}
  .mdl-col-hide{display:none}
  .mdl-table th:nth-child(5){width:84px}
}
@media (max-width:700px){
  .mdl-tier{align-items:flex-start;flex-direction:column;gap:5px}
  .mdl-tier-label{flex:none}
  .mdl-count{margin-left:0}
  .mdl-active{order:3;flex-basis:100%}
  .mdl-refresh{margin-left:auto}
}
`;
