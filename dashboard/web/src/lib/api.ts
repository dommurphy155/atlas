// Typed API client. credentials: include for cookie-based sessions.
// CSRF double-submit: reads atlas_csrf cookie, sends x-csrf-token on mutations.
//
// BASE resolves the mount point: same-origin root normally, or a reverse-proxy
// subpath (/atlas/) when served under one. Relative base in vite.config keeps
// asset URLs working in both placements.

/* Mount point: subpath /atlas/ under the same-host nginx, else "".
   Anchored match: the old indexOf("/atlas") also matched paths merely
   CONTAINING it (e.g. /foo/atlas, /atlasfoo), sending API calls to a
   base the server never mounted. (A former meta[name=atlas-base]
   branch was unreachable — nothing ever injected that meta tag — and
   was removed in the cleanup.) */
export function baseFromPathname(pathname: string): string {
  return /^\/atlas(\/|$)/.test(pathname) ? "/atlas" : "";
}
const BASE = baseFromPathname(window.location.pathname);

/* One 401 reload per page load: concurrent pollers all hitting 401 used
   to race location.reload() calls (and under /atlas/ the old "/login"
   comparison never matched the real login path, so it could loop). */
let authReloading = false;

const REQUEST_TIMEOUT = 30_000; // 30s
// Queuing a turn returns immediately; only a slow/queued backend hits this.
const SEND_TIMEOUT = 8_000;

function csrfToken(): string {
  const m = document.cookie.match(/(?:^|;\s*)atlas_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : "";
}

/* CSRF self-healing: the cookie can go stale mid-session (deploy /
   reboot / tunnel change flipping the Secure flag, iOS PWA storage
   eviction, a pre-migration session row, another Atlas origin on
   the same host overwriting the path=/ cookie). Every mutation then
   403s "Invalid CSRF token" — including voice STT/TTS mid-call,
   which dropped the call to device-voice fallback. Recovery: GET
   /auth/me re-issues the token bound to the live session and
   re-sets the cookie; callers retry the failed mutation ONCE.
   Deduped so a burst of concurrent 403s shares one refresh. */
let csrfRefresh: Promise<boolean> | null = null;
export function refreshCsrf(): Promise<boolean> {
  if (!csrfRefresh) {
    csrfRefresh = (async () => {
      try {
        const res = await fetch(`${BASE}/api/auth/me`, {
          credentials: "include",
        });
        if (!res.ok) return false;
        const j = await res.json().catch(() => null);
        const token = j && typeof j.csrf_token === "string"
          ? j.csrf_token : "";
        if (token && csrfToken() !== token) {
          // Cookie was not updated by the response (e.g. Secure-flag
          // mismatch): set it ourselves so the retry header matches.
          document.cookie =
            `atlas_csrf=${encodeURIComponent(token)}; path=/; samesite=strict`;
        }
        return Boolean(token);
      } catch {
        return false;
      } finally {
        csrfRefresh = null;
      }
    })();
  }
  return csrfRefresh;
}

function isCsrfError(status: number, detail: string): boolean {
  return status === 403 && /csrf/i.test(detail);
}

const CSRF_FINAL_MESSAGE =
  "Your session security token went stale and could not be refreshed. " +
  "Reload the page, or sign in again if it keeps happening.";

export class ApiError extends Error {
  status?: number;
  /** Seconds from a 429 Retry-After header, when the server sent one. */
  retryAfter?: number;
  constructor(message: string, status?: number, retryAfter?: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

export function errorMessage(e: unknown): string {
  const err = toApiError(e);
  // Never blank: an empty message (e.g. HTTP/2 has no statusText and a
  // proxy/older backend returned a body we could not read) used to render
  // toasts like "Could not close terminal: " with no reason at all.
  if (err.message.trim()) return err.message;
  return err.status ? `Request failed (${err.status})` : "Unexpected error";
}

export function asApiError(e: unknown): ApiError {
  return toApiError(e);
}

function toApiError(e: unknown): ApiError {
  if (e instanceof DOMException && e.name === "AbortError")
    return new ApiError("The request timed out. Please try again.");
  if (e instanceof ApiError) return e;
  if (e instanceof Error) return new ApiError(e.message);
  return new ApiError("Unexpected error");
}

interface RawResult<T> {
  data: T;
  etag: string | null;
  notModified: boolean;
}

async function reqWithCsrf<T>(path: string, opts: RequestInit = {},
                      timeoutMs = REQUEST_TIMEOUT): Promise<RawResult<T>> {
  try {
    return await reqOnce<T>(path, opts, timeoutMs);
  } catch (e) {
    const err = asApiError(e);
    const method = (opts.method || "GET").toUpperCase();
    if (method === "GET" || path.startsWith("/auth/")
        || !isCsrfError(err.status || 0, err.message)) throw e;
    // Stale CSRF cookie: refresh from the live session, retry once.
    if (!(await refreshCsrf())) {
      throw new ApiError(CSRF_FINAL_MESSAGE, err.status);
    }
    try {
      return await reqOnce<T>(path, opts, timeoutMs);
    } catch (e2) {
      const err2 = asApiError(e2);
      if (isCsrfError(err2.status || 0, err2.message)) {
        throw new ApiError(CSRF_FINAL_MESSAGE, err2.status);
      }
      throw e2;
    }
  }
}

async function reqOnce<T>(path: string, opts: RequestInit = {},
                      timeoutMs = REQUEST_TIMEOUT): Promise<RawResult<T>> {
  const method = (opts.method || "GET").toUpperCase();
  const headers: Record<string, string> = {};
  if (opts.headers instanceof Headers) {
    opts.headers.forEach((value, key) => { headers[key] = value; });
  } else if (Array.isArray(opts.headers)) {
    for (const [key, value] of opts.headers) headers[key] = value;
  } else if (opts.headers) {
    Object.assign(headers, opts.headers);
  }
  if (method !== "GET") headers["x-csrf-token"] = csrfToken();
  if (opts.body) headers["content-type"] = "application/json";

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);

  try {
    const res = await fetch(`${BASE}/api${path}`, {
      ...opts,
      headers,
      credentials: "include",
      signal: controller.signal,
    });

    // ETag revalidation hit: the caller's cached copy is current.
    if (res.status === 304)
      return { data: undefined as T, etag: res.headers.get("etag"),
               notModified: true };
    // A 204/empty success has no body and no content-type — it is not an error.
    if (res.ok && (res.status === 204 || res.status === 205))
      return { data: undefined as T, etag: null, notModified: false };
    const raw = await res.text();
    // Validate content-type is JSON (defense against unexpected HTML error pages)
    const ct = res.headers.get("content-type") || "";
    if (!ct.includes("application/json") && res.ok && raw) {
      throw new Error("Unexpected response format");
    }

    if (!res.ok) {
      // res.statusText is "" under HTTP/2 through a tunnel, so it can never
      // be the only fallback — that produced blank error toasts.
      let detail = res.statusText || `Request failed (${res.status})`;
      try {
        // The body was already consumed as text above — parse THAT, never
        // res.json() again (single-use stream; the old code threw here and
        // every server error degraded to a bare statusText).
        const j = raw ? JSON.parse(raw) : {};
        // Current wire format: {error:{code,title,detail}}. Also accept
        // FastAPI's bare {detail} / string error from an older backend or
        // a proxy in between, rather than dropping the real reason.
        detail =
          j.error?.detail ||
          (typeof j.detail === "string" ? j.detail : "") ||
          (typeof j.error === "string" ? j.error : "") ||
          j.error?.title ||
          detail;
      } catch {
        /* non-JSON error page (proxy HTML etc.) — keep the status fallback */
      }
      // An expired or revoked session must return the user to the login screen
      // rather than leaving every page showing a stale error.
      if (res.status === 401 && !path.startsWith("/auth/")) {
        if (window.location.pathname !== `${BASE}/login` && !authReloading) {
          authReloading = true;
          try { sessionStorage.setItem("atlas.sessionEnded", "1"); } catch { /* ignore */ }
          location.reload();
        }
      }
      const ra = Number(res.headers.get("retry-after"));
      throw new ApiError(detail, res.status,
        Number.isFinite(ra) && ra > 0 ? ra : undefined);
    }
    try {
      return { data: (raw ? JSON.parse(raw) : undefined) as T,
               etag: res.headers.get("etag"), notModified: false };
    } catch {
      throw new Error("The server returned an unreadable response.");
    }
  } catch (e: unknown) {
    throw toApiError(e);
  } finally {
    clearTimeout(timeout);
  }
}



/* ------------------------------------------------------------------ */
/* In-memory SWR cache for the hot read endpoints.                     */
/*                                                                     */
/* Overview/Logs poll, Models + the model pickers all ask for         */
/* /models/providers on mount, and every page remount re-asks for     */
/* payloads it just had. Cacheable GETs are deduped while in flight,  */
/* served fresh inside their TTL, then served stale while a           */
/* background revalidation (If-None-Match; a 304 costs no body)       */
/* refreshes the copy for the next reader — pollers and remounts      */
/* pick the update up on their next tick, so the UI never blocks on   */
/* a payload it already has. Auth + transcript reads are etag-only    */
/* (ttl 0): always revalidated in the foreground, never served        */
/* stale, but an unchanged answer is still a bodyless 304.            */
/* Mutations invalidate the reads they can affect (below); a 401      */
/* clears everything. Copies are cloned on the way out so a caller    */
/* mutating its result cannot poison the cache.                       */
/* ------------------------------------------------------------------ */
interface CacheRule { ttl: number; stale: number }
interface CacheEntry { data: unknown; etag: string | null; at: number }

function cacheRule(path: string): CacheRule | null {
  if (path === "/auth/status" || path === "/auth/me")
    return { ttl: 0, stale: 0 };
  if (path === "/overview") return { ttl: 2_000, stale: 60_000 };
  if (path === "/live" || path === "/live/errors")
    return { ttl: 1_500, stale: 1_500 };
  if (path === "/logs" || path.startsWith("/logs?"))
    return { ttl: 1_500, stale: 1_500 };
  if (path === "/models/providers") return { ttl: 15_000, stale: 60_000 };
  if (path.startsWith("/models/catalogue?"))
    return path.includes("refresh=true") ? null
      : { ttl: 60_000, stale: 600_000 };
  if (path.startsWith("/models/local/catalogue"))
    return { ttl: 60_000, stale: 600_000 };
  if (path.startsWith("/models/local/hardware"))
    return path.includes("refresh=true") ? null
      : { ttl: 60_000, stale: 600_000 };
  if (path === "/models/local/installed")
    return { ttl: 10_000, stale: 60_000 };
  if (path === "/models/local") return { ttl: 10_000, stale: 120_000 };
  if (path === "/chat/agents")
    return { ttl: 5_000, stale: 60_000 };
  // Harness detection shells out per agent; a remount must paint the
  // last result instantly and revalidate behind it. deep=true is an
  // explicit "Run tests" and always goes to the network.
  if (path === "/harness?deep=false")
    return { ttl: 15_000, stale: 120_000 };
  if (path === "/chat/commands")
    return { ttl: 60_000, stale: 300_000 };
  /* Session list + transcript paint stale-while-revalidate: first
     Chat open prefetches both at app entry, and the tap must paint
     that copy instantly while a 304/full refresh runs behind it.
     The old 2.5s stale window expired before the tap, and the
     transcript revalidated in the foreground — every open paid a
     full tunnel round trip per layer. Mutations invalidate
     /chat/sessions (below) and WS frames keep live turns current,
     so a <=60s-old paint never outlives a change made here. */
  if (/^\/chat\/sessions(\?|$)/.test(path))
    return { ttl: 2_500, stale: 60_000 };
  if (/^\/chat\/sessions\/[^/?]+(\?|$)/.test(path))
    return { ttl: 2_500, stale: 60_000 };
  return null;
}

const apiCache = new Map<string, CacheEntry>();
const apiInflight = new Map<string, Promise<CacheEntry>>();
/* Hard bound (lane I): per-session detail + per-query variants made
   this grow for the life of the PWA. 64 entries covers every hot
   endpoint plus a working set of sessions; oldest evicted first. */
export const API_CACHE_MAX_ENTRIES = 64;

function cacheSet(path: string, entry: CacheEntry): void {
  apiCache.delete(path);
  apiCache.set(path, entry);
  while (apiCache.size > API_CACHE_MAX_ENTRIES) {
    const oldest = apiCache.keys().next().value as string;
    apiCache.delete(oldest);
  }
}

function cacheGet(path: string): CacheEntry | undefined {
  const entry = apiCache.get(path);
  if (entry) {
    // Recency refresh: a hit makes this the newest entry.
    apiCache.delete(path);
    apiCache.set(path, entry);
  }
  return entry;
}

/** Test/diagnostic view of the bound. */
export function apiCacheSize(): number {
  return apiCache.size;
}

function cloneCached<T>(data: T): T {
  try {
    return globalThis.structuredClone(data);
  } catch {
    return data;
  }
}

/** Drop cached reads whose path starts with any prefix (all when
 *  omitted). Exported for explicit invalidation + tests. */
export function invalidateApiCache(prefixes?: string[]): void {
  if (!prefixes) {
    apiCache.clear();
    return;
  }
  for (const key of [...apiCache.keys()])
    if (prefixes.some((prefix) => key.startsWith(prefix)))
      apiCache.delete(key);
}

function invalidateForMutation(path: string): void {
  if (path.startsWith("/auth/")) {
    invalidateApiCache();
  } else if (
    path.startsWith("/models/") || path.startsWith("/config") ||
    path.startsWith("/keys") || path.startsWith("/harness")
  ) {
    invalidateApiCache(["/overview", "/models/", "/live", "/chat/agents"]);
  } else if (path.startsWith("/chat/") || path.startsWith("/room/")) {
    invalidateApiCache(["/chat/sessions"]);
  } else if (path.startsWith("/security/")) {
    invalidateApiCache(["/overview", "/auth/"]);
  } else {
    invalidateApiCache(["/overview", "/logs", "/live"]);
  }
}

function revalidate<T>(path: string, opts: RequestInit,
                       timeoutMs: number): Promise<CacheEntry> {
  const existing = apiInflight.get(path);
  if (existing) return existing;
  const entry = cacheGet(path);
  const headers: Record<string, string> = {};
  if (entry?.etag) headers["if-none-match"] = entry.etag;
  const promise = (async (): Promise<CacheEntry> => {
    try {
      const raw = await reqWithCsrf<T>(path, { ...opts, headers }, timeoutMs);
      if (raw.notModified && entry) {
        entry.at = Date.now();
        if (raw.etag) entry.etag = raw.etag;
        return entry;
      }
      const fresh: CacheEntry = {
        data: raw.data, etag: raw.etag, at: Date.now(),
      };
      cacheSet(path, fresh);
      return fresh;
    } catch (e) {
      if (asApiError(e).status === 401) invalidateApiCache();
      throw e;
    } finally {
      apiInflight.delete(path);
    }
  })();
  apiInflight.set(path, promise);
  return promise;
}

async function req<T>(path: string, opts: RequestInit = {},
                      timeoutMs = REQUEST_TIMEOUT): Promise<T> {
  const method = (opts.method || "GET").toUpperCase();
  const rule = method === "GET" && !opts.body ? cacheRule(path) : null;
  if (!rule) {
    const raw = await reqWithCsrf<T>(path, opts, timeoutMs);
    if (method !== "GET") invalidateForMutation(path);
    return raw.data;
  }
  const entry = cacheGet(path);
  const age = entry ? Date.now() - entry.at : Infinity;
  if (entry && age < rule.ttl) return cloneCached(entry.data) as T;
  if (entry && rule.ttl > 0 && age < rule.ttl + rule.stale) {
    // Stale-while-revalidate: answer now, refresh for the next reader.
    void revalidate<T>(path, opts, timeoutMs).catch(() => undefined);
    return cloneCached(entry.data) as T;
  }
  try {
    const fresh = await revalidate<T>(path, opts, timeoutMs);
    return cloneCached(fresh.data) as T;
  } catch (e) {
    // A transient failure must not blank a page that already has data;
    // auth failures still propagate (and cleared the cache above).
    // Bounded: past the grace window the error surfaces, so a real
    // outage is never masked by an ever-older copy.
    if (entry && rule.ttl > 0 && asApiError(e).status !== 401 &&
        age < rule.ttl + rule.stale + 120_000)
      return cloneCached(entry.data) as T;
    throw e;
  }
}

/* Binary variant (Atlas TTS audio). Same auth/CSRF/timeout discipline;
   non-2xx throws ApiError with status so callers can fall back on
   404/501 (endpoint not built yet) instead of breaking voice. */
async function reqBlob(path: string, body: unknown,
                       timeoutMs = 60_000): Promise<{ blob: Blob; contentType: string }> {
  try {
    return await reqBlobOnce(path, body, timeoutMs);
  } catch (e) {
    const err = asApiError(e);
    if (!isCsrfError(err.status || 0, err.message)) throw e;
    // TTS mid-call hit a stale CSRF cookie: refresh + retry once
    // instead of dropping to device-voice fallback.
    if (!(await refreshCsrf())) {
      throw new ApiError(CSRF_FINAL_MESSAGE, err.status);
    }
    try {
      return await reqBlobOnce(path, body, timeoutMs);
    } catch (e2) {
      const err2 = asApiError(e2);
      if (isCsrfError(err2.status || 0, err2.message)) {
        throw new ApiError(CSRF_FINAL_MESSAGE, err2.status);
      }
      throw e2;
    }
  }
}

async function reqBlobOnce(path: string, body: unknown,
                       timeoutMs = 60_000): Promise<{ blob: Blob; contentType: string }> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${BASE}/api${path}`, {
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-csrf-token": csrfToken(),
      },
      credentials: "include",
      signal: controller.signal,
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      let detail = res.statusText || `Request failed (${res.status})`;
      try {
        const j = JSON.parse(await res.text());
        detail = j.error?.detail || j.detail || detail;
      } catch { /* keep status fallback */ }
      throw new ApiError(detail, res.status);
    }
    return {
      blob: await res.blob(),
      contentType: res.headers.get("content-type") || "",
    };
  } catch (e: unknown) {
    throw toApiError(e);
  } finally {
    clearTimeout(timeout);
  }
}

async function reqBlobGet(path: string,
                          timeoutMs = 30_000): Promise<{ blob: Blob; contentType: string }> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${BASE}/api${path}`, {
      credentials: "include", signal: controller.signal,
    });
    if (!res.ok) throw new ApiError(`Request failed (${res.status})`, res.status);
    return { blob: await res.blob(),
             contentType: res.headers.get("content-type") || "" };
  } catch (e: unknown) {
    throw toApiError(e);
  } finally {
    clearTimeout(timeout);
  }
}

export async function blobToBase64(blob: Blob): Promise<string> {
  const buf = new Uint8Array(await blob.arrayBuffer());
  let bin = "";
  for (let i = 0; i < buf.length; i += 0x8000)
    bin += String.fromCharCode(...buf.subarray(i, i + 0x8000));
  return btoa(bin);
}

/** True when an endpoint is simply not there yet (404/501): the
 *  operator UI degrades to its local/browser fallback, honestly. */
export function isUnavailable(e: unknown): boolean {
  const s = asApiError(e).status;
  return s === 404 || s === 501;
}

// ---------------------------------------------------------------------------
// Response types (mirror dashboard/api dicts; extend as pages adopt them)
// ---------------------------------------------------------------------------
export interface AuthStatus { configured: boolean; authenticated: boolean; login_retry_after?: number }
export interface Me { username: string; session: { created_at: number; expires_at: number; ip: string }; csrf_token: string }
export interface LoginResult { ok: boolean; csrf_token: string }
export interface MetricSample { ts?: number; active_reqs?: number; healthy_keys?: number; avg_latency_ms?: number | null; error_rate?: number; samples?: number }
export interface OverviewModel { model: string; requests: number; errors: number; error_rate?: number; provider?: string }
export interface AuditEvent { ts: number; event: string; actor?: string; ip?: string; detail?: string }
export interface OverviewError { id?: string; detail?: string; status?: number | string; kind?: string; ts?: number }
export interface Overview {
  live: NonNullable<LiveData["proxy"]> & { service?: string };
  keypool?: { total: number; enabled: number; disabled: number; keyless?: boolean };
  runtime: { running?: boolean; message?: string; mode?: string; session?: string };
  config: {
    provider?: string; tier?: string; category?: string; requires_key?: boolean; default_model?: string; listen?: string; context_window?: number;
    max_concurrent_per_key?: number; cooldown_base_seconds?: number; [k: string]: unknown;
  };
  runtime_provider: { provider?: string; model?: string; [k: string]: unknown };
  metrics: {
    active_requests?: number | null; total_requests?: number | null; avg_latency_ms?: number | null;
    error_rate_pct?: number | null; session_requests?: number; session_failed?: number;
  };
  series: MetricSample[];
  models: OverviewModel[];
  errors: OverviewError[];
  audit: AuditEvent[];
  has_latency_history?: boolean;
}
export interface UnitStatus {
  unit?: string; active?: string; sub?: string; pid?: number; since?: string;
  loaded?: boolean; supervisor?: string; mode?: string; [k: string]: unknown;
}
export interface HealthCheck { name: string; ok: boolean | null; state?: string; detail: string }
export interface SystemStatus {
  runtime: { running?: boolean; message?: string; mode?: string; session?: string };
  proxy: { status?: string; [k: string]: unknown };
  proxy_unit: UnitStatus;
  dashboard_unit: UnitStatus;
  process: { pid?: number; state?: string; vms?: string; threads?: string; cmdline?: string };
  version: { dashboard?: string; commit?: string; branch?: string; dirty?: boolean };
  health: { checks: HealthCheck[]; ok: boolean; unknown?: boolean };
  provider: { provider?: string; model?: string; [k: string]: unknown };
}
export interface Diagnostics {
  version: SystemStatus["version"]; proxy_unit: UnitStatus; dashboard_unit: UnitStatus;
  proxy: unknown; health: SystemStatus["health"]; env_file: string; env_present: boolean;
  log: string; disk_free_gb: number; port: number;
}
export interface LiveRequest {
  id: string; ts: number; provider?: string; format?: string; model?: string; stream?: boolean;
  key_index?: number | null; status?: number | null; ok?: boolean | null;
  duration_ms?: number | null; detail?: string; state?: string;
}
export interface LiveError { id?: string; ts?: number; status?: number | string; kind?: string; detail?: string }
export interface LiveData {
  requests: LiveRequest[];
  summary: { total?: number; failed?: number; avg_latency_ms?: number | null; window?: string };
  proxy?: { reachable: boolean; stale?: boolean; proxy_error?: string | null; checked_at?: number; keys?: { in_flight: number; healthy: number; total: number; cooling?: number; suspended?: number }; [k: string]: unknown };
}
export interface LogLine { ts: number; level: string; msg: string; count?: number; first_ts?: number }
export interface LogsResult { lines: LogLine[]; levels: string[] }
export interface KeyInfo { fingerprint: string; prefix?: string; state?: string; [k: string]: unknown }
export interface KeysResult { keys: KeyInfo[]; total?: number; [k: string]: unknown }
export interface ConfigResult {
  proxy?: { reachable: boolean };
  resolved: ResolvedConfig;
  runtime_provider: { provider?: string; model?: string; [k: string]: unknown };
  providers: string[];
}
export interface EnvItem { key: string; value: string | null; default: string; effective: string; overridden: boolean; kind: "int" | "float" | "bool" | "str" }
export interface EnvResult { file: string; exists: boolean; items: EnvItem[] }
export interface ResolvedConfig {
  provider?: string; tier?: string; category?: string; requires_key?: boolean; default_model?: string; listen?: string; key_file?: string;
  runtime_provider_file?: string; context_window?: number; force_default_model?: boolean;
  max_input_tokens?: number; max_retries?: number; max_concurrent_per_key?: number;
  cooldown_base_seconds?: number; suspend_seconds?: number; [k: string]: unknown;
}
export interface LocalSettings { base_url: string; model: string; has_api_key?: boolean }
export interface LocalEnvOverrides { active: boolean; vars: Record<string, string | boolean>; warning: string }
export interface LocalConfigSlot { base_url: string; model: string; has_api_key?: boolean; runtime_version?: string | null }
export interface LocalConfig extends LocalSettings {
  active_source: "custom" | "managed"; custom: LocalConfigSlot; managed: LocalConfigSlot;
  env_overrides: LocalEnvOverrides;
}
export interface LocalHardwareGpu {
  vendor?: string; name?: string; usable_for_compute?: boolean; notes?: string[];
  memory?: { kind?: string; total_bytes?: number; free_bytes?: number; usable_bytes?: number };
  cores?: { value?: number; unit?: string; source?: string } | number;
  compute_capability?: string; driver_version?: string;
  bandwidth_gbs?: { value?: number; source?: string; confidence?: string } | number;
  [k: string]: unknown;
}
export interface LocalHardware {
  detected_at?: string;
  host?: { os?: string; arch?: string; hostname?: string; container?: boolean };
  cpu?: { model?: { value?: string; source?: string; confidence?: string } | string;
          physical_cores?: number; logical_cores?: number; affinity_cores?: number;
          features?: string[]; perf_cores?: number | null; eff_cores?: number | null };
  ram?: { total_bytes?: number; available_bytes?: number };
  gpus?: LocalHardwareGpu[];
  disk?: { data_dir_free_bytes?: number };
  existing_runtimes?: Array<{ kind?: string; url?: string; reachable?: boolean }>;
  [k: string]: unknown;
}
export interface LocalHardwareResult {
  ok: boolean; available: boolean; error?: string;
  hardware: LocalHardware | null; summary?: string | string[] | Record<string, unknown> | null;
  env_overrides: LocalEnvOverrides;
}
export type LocalRating = "runs_well" | "limitations" | "runs_with_limitations" | "not_recommended" | "too_big";
export interface LocalEstimate { value?: number; kind?: string; [k: string]: unknown }
export interface LocalQuant {
  name: string; size_bytes?: number | null; bpw_effective?: number;
  rating?: LocalRating; agent_ready?: boolean; recommended_context?: number;
  est_decode_tok_s?: LocalEstimate | number; est_prefill_tok_s?: LocalEstimate | number;
  decode_tok_s?: LocalEstimate | number; prefill_tok_s?: LocalEstimate | number;
  ttft_seconds?: Record<string, number> | number; est_ttft_seconds?: Record<string, number> | number;
  warnings?: string[]; fit?: Record<string, unknown>; [k: string]: unknown;
}
export interface LocalCatalogueEntry {
  id: string; catalogue_id: string; name: string; family?: string;
  params_total?: number; params_active?: number;
  context_native?: number; context_recommended?: number; recommended_context?: number;
  licence: { name?: string; url?: string; gated?: boolean;
             commercial_threshold?: { metric?: string; limit?: number; warning_text?: string } | null };
  gated?: boolean; min_runtime?: { llama_cpp_build?: number } | number;
  tool_calling?: { level?: string; format?: string; notes?: string; verification?: string } | string;
  coding_tier?: string; coding?: string;
  rating?: LocalRating; agent_ready?: boolean; warnings?: string[];
  quants: LocalQuant[]; [k: string]: unknown;
}
export interface LocalCatalogueResult {
  ok: boolean; available: boolean; error?: string; estimator_error?: string;
  models: LocalCatalogueEntry[]; count: number; total?: number;
  context: number; kv_quant: string; show_all: boolean;
  catalogue_version?: string; generated_at?: string;
  env_overrides: LocalEnvOverrides;
}
export interface LocalInstalledModel {
  preset_name: string; catalogue_id?: string; quant?: string;
  size_bytes?: number; context?: number; kv_quant?: string;
  installed_at?: string; loaded?: boolean; state?: string;
  measured?: { decode_tok_s?: number | null; [k: string]: unknown };
  [k: string]: unknown;
}
export interface LocalRuntimeStatus {
  kind?: string; version?: string; backend?: string; port?: number;
  base_url?: string; running?: boolean; state?: string; message?: string;
  update_available?: boolean; [k: string]: unknown;
}
export interface LocalInstalledResult {
  ok: boolean; available: boolean; error?: string;
  models: LocalInstalledModel[]; count: number; disk_total_bytes: number;
  runtime: LocalRuntimeStatus; config: LocalConfig; env_overrides: LocalEnvOverrides;
}
export interface LocalJob {
  id: string; kind: string; label?: string; state: string;
  progress: number; message?: string; error?: string;
  result?: Record<string, unknown> | null; log_excerpt?: string;
  created_at?: number; updated_at?: number;
}
export interface LocalActionResult {
  ok: boolean; error?: string; warning?: string; log_excerpt?: string;
  runtime?: LocalRuntimeStatus; env_overrides?: LocalEnvOverrides;
  [k: string]: unknown;
}
export interface ProvidersResult {
  providers: Array<{ key: string; label: string; description?: string; category?: string; tier?: string; requires_key?: boolean; has_key?: boolean; behavior_profile?: string }>;
  active: { provider?: string; model?: string; selected_at?: number; timestamp?: number; [k: string]: unknown };
  resolved: ResolvedConfig;
  claude_classifier_available?: boolean;
}
export interface ApprovalRule {
  id: string; agent: string; tool: string; pattern: string[];
  detail: string; cwd: string; created_at: number; expires_at: number;
  last_used: number; use_count: number;
}
export interface CatalogueResult { models: Array<{ id: string; [k: string]: unknown }>; [k: string]: unknown }
export interface AnalyticsModel { model: string; requests: number; errors: number; error_rate: number; provider?: string }
export interface AnalyticsKey { index: number; masked: string; requests: number; errors: number; state: string; last_latency_ms?: number | null }
export interface AnalyticsResult {
  models: AnalyticsModel[];
  keys: AnalyticsKey[];
  series: MetricSample[];
  samples: number;
  interval_seconds: number;
}
export interface SeriesResult { series: MetricSample[] }
export interface SecuritySession { id: string; ip?: string; last_seen?: number; revoked?: number | boolean; [k: string]: unknown }
export interface SecurityResult {
  sessions: SecuritySession[]; audit: AuditEvent[]; current: string;
  audit_chain_ok: boolean; audit_chain_state: string; audit_chain_broken_at?: number | null;
  audit_chain_verified_from?: number | null; audit_chain_legacy_until?: number | null;
  audit_chain_unkeyed_count?: number;
}
export interface AuditVerifyResult { ok: boolean; rows?: number; [k: string]: unknown }
export interface HarnessInfo {
  name: string; display: string; verify_cmd: string; installed: boolean; configured: boolean;
  active: boolean; detected: string; config_path: string; detail: string; error: string;
  binary: string; runnable: boolean; routing?: { points_at_proxy: boolean; endpoint: string; expected: string; warnings: string[]; exists: boolean; [k: string]: unknown };
  verify_hint?: string; verify_detail?: string;
}
export interface HarnessesResult {
  harnesses: HarnessInfo[];
  proxy: { reachable: boolean; stale?: boolean; running?: boolean; status: string; listen: string };
  deep: boolean;
  stale?: boolean;
  checked_at?: number;
  summary: { total: number; installed: number; configured: number; active: number };
}
export interface ChatAgentsResult {
  proxy?: { reachable: boolean; running?: boolean };
  agents: Array<{
    name: string; display: string; installed: boolean; configured: boolean;
    auth_source?: string; binary?: string;
  }>;
}
export interface ChatNotification {
  id: string; kind: string; agent: string; session_id: string;
  title: string; body: string; ts: number; read: number;
}

export interface OkResult { ok: boolean; [k: string]: unknown }
export interface ActionResult { ok: boolean; message?: string; code?: number; [k: string]: unknown }
export interface KeyProviderInfo {
  key: string; label: string; description?: string;
  tier: string; category?: string; requires_key: boolean;
  key_prefix?: string; active: boolean;
  total: number; enabled: number; disabled: number;
}
export interface KeyPage {
  provider?: string;
  active_provider?: string;
  providers?: KeyProviderInfo[];
  keys: import("../pages/Keypool").KeyPoolKey[];
  summary: { total?: number; healthy?: number; cooling?: number; suspended?: number; in_flight?: number };
  pool: { total: number; enabled: number; disabled: number };
  proxy_reachable?: boolean;
  page: { limit: number; offset: number; returned: number; matched?: number };
}
export interface KeyMutationResult { ok: boolean; added?: number; duplicates?: number; rejected?: number; file?: string; enabled?: boolean; changed?: number; [k: string]: unknown }
export interface ModelCatalogue {
  ok: boolean; error?: string; models: import("../pages/Models").CatalogueModel[];
  count?: number; source?: string; provider?: string; [k: string]: unknown;
}
export interface EnvPreview { errors: string[]; changes: Array<{ key: string; from: string; to: string }>; count: number }
export interface EnvWriteResult { ok: boolean; backup?: string | null; note?: string; [k: string]: unknown }
export interface PasswordChangeResult { ok: boolean; revoked_sessions: number }
export interface SessionRevokeResult { ok: boolean; revoked?: number }
export interface HarnessPlan {
  ok: boolean; installed: boolean; detected: string;
  changes: Array<{ path: string; action: string }>; summary: string[];
  verify_hint?: string; already?: boolean; error?: string;
}
export interface HarnessApplyResult { ok: boolean; started?: boolean; state?: import("../pages/Harnesses").InstallState; code?: number; log?: string; harness?: string; error?: string; [k: string]: unknown }
export interface HarnessVerifyResult { ok: boolean; message: string; harness: string }
export interface DoctorResult { ok: boolean; code: number; output: string; argv?: string[] }
export interface UpdateInfoResult { ok: boolean; method?: string; current?: string; available?: boolean; behind?: number; detail?: string; error?: string }
export interface UpdateResult { ok: boolean; code: number; output: string; argv?: string[] }
export interface PortChangeResult { ok: boolean; port: number; note?: string }
export interface BackupItem { name: string; ts: number; path: string }
export interface BackupResult { ok: boolean; backup: string; copied?: string[] }
export interface ChatSessionList {
  sessions: import("../pages/chat/types").Session[]; discovered: number; owned: number;
  total: number; has_more: boolean; offset: number; limit: number;
  discovery_error: string; stale: boolean; busy: string[];
}
export interface ChatSessionDetail {
  session: import("../pages/chat/types").Session;
  messages: import("../pages/chat/types").Message[];
  events: import("../pages/chat/types").ChatEvent[];
  queued?: number;
}
export interface TerminalInfo { id: string; shell?: string; cwd?: string; pid?: number; [k: string]: unknown }
export interface TerminalCreateResult { ok: boolean; id?: string; tid?: string; shell?: string; cwd?: string; error?: string; code?: string; [k: string]: unknown }
export interface SessionUsage {
  input_tokens: number; output_tokens: number;
  cache_read_tokens: number; cache_creation_tokens: number;
  cost_usd: number | null; turns: number; has_usage: boolean;
}
export interface ChatSettingsResult { settings: Record<string, string> }


// ---------------------------------------------------------------------------
// Git panel + per-harness usage (Overview)
// ---------------------------------------------------------------------------
export interface GitBranch {
  head: string | null; oid: string | null; upstream: string | null;
  ahead: number | null; behind: number | null;
  detached: boolean; unborn: boolean;
}
export interface GitCounts {
  staged: number; unstaged: number; untracked: number;
  conflicts: number; total: number; dirty: boolean;
}
export interface GitFile {
  path: string; index: string; worktree: string;
  orig_path: string | null; conflict: boolean; untracked: boolean;
}
export interface GitRepoInfo {
  path: string; name: string; display: string; is_repo: boolean;
  root?: string; root_name?: string; root_display?: string;
  branch: GitBranch | null; counts: GitCounts | null;
  operation?: string | null;
}
export interface GitReposResult {
  username: string; home: string;
  default: GitRepoInfo; default_source: "chat-folder" | "recent-repo";
  recents: GitRepoInfo[];
}
export interface GitStatus extends GitRepoInfo {
  files: GitFile[]; files_truncated?: boolean;
  remotes: string[]; operation: string | null; truncated: boolean;
}
export interface GitCommit {
  hash: string; short: string; subject: string; author: string; date: string;
}
export interface GitLogResult { commits: GitCommit[]; unborn: boolean; truncated: boolean }
export interface GitDiffResult {
  path: string; staged: boolean; tracked: boolean; diff: string;
  binary: boolean; truncated: boolean; note?: string;
}
export interface GitActionResult { ok: boolean; output?: string; hash?: string | null; [k: string]: unknown }
export interface HarnessUsage {
  agent: string; display: string; sessions: number;
  owned_sessions: number; discovered_sessions: number; requests: number;
  input_tokens: number; output_tokens: number;
  cache_read_tokens: number; cache_creation_tokens: number;
  total_tokens: number | null; cost_usd: number | null;
  has_usage: boolean; last_activity: number | null;
}
export interface HarnessUsageResult { harnesses: HarnessUsage[]; source: string }

export const api = {
  status: () => req<AuthStatus>("/auth/status"),
  me: () => req<Me>("/auth/me"),
  login: (b: { identifier: string; password: string }) =>
    req<LoginResult>("/auth/login", { method: "POST", body: JSON.stringify(b) }),
  logout: () => req<{ ok: boolean }>("/auth/logout", { method: "POST" }),

  overview: () => req<Overview>("/overview"),
  systemStatus: () => req<SystemStatus>("/system/status"),
  diagnostics: () => req<Diagnostics>("/system/diagnostics"),
  updates: () => req<UpdateInfoResult>("/system/updates"),
  backups: () => req<{ backups: BackupItem[] }>("/system/backups"),
  unitAction: (unit: string, action: string, password: string) =>
    req<ActionResult>(`/system/${unit}/${action}`, {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  backup: (password: string, label = "") =>
    req<BackupResult>("/system/backup", {
      method: "POST",
      body: JSON.stringify({ password, label }),
    }),

  keys: (limit = 400, offset = 0) =>
    req<KeyPage>(`/keys?limit=${limit}&offset=${offset}`),
  keysPage: (offset: number, limit: number, q = "", state = "", provider = "") =>
    req<KeyPage>(
      `/keys?limit=${limit}&offset=${offset}` +
        `&q=${encodeURIComponent(q)}&state=${encodeURIComponent(state)}` +
        `&provider=${encodeURIComponent(provider)}`,
    ),
  importKeys: (keys: string[], password: string, provider = "") =>
    req<KeyMutationResult>("/keys/import", {
      method: "POST",
      body: JSON.stringify({ keys, password, provider }),
    }),
  removeKey: (fingerprint: string, password: string, provider = "") =>
    req<OkResult>("/keys/remove", {
      method: "POST",
      body: JSON.stringify({ fingerprint, password, provider }),
    }),
  toggleKey: (fingerprint: string, enabled: boolean, password: string, provider = "") =>
    req<KeyMutationResult>("/keys/toggle", {
      method: "POST",
      body: JSON.stringify({ fingerprint, enabled, password, provider }),
    }),
  bulkToggle: (fingerprints: string[], enabled: boolean, password: string, provider = "") =>
    req<KeyMutationResult>("/keys/bulk-toggle", {
      method: "POST",
      body: JSON.stringify({ fingerprints, enabled, password, provider }),
    }),

  config: () => req<ConfigResult>("/config"),
  env: () => req<EnvResult>("/config/env"),

  modelProviders: () => req<ProvidersResult>("/models/providers"),
  catalogue: (provider: string, refresh = false, freeOnly = true) =>
    req<ModelCatalogue>(
      `/models/catalogue?provider=${encodeURIComponent(provider)}&refresh=${refresh}&free_only=${freeOnly}`,
    ),
  localSettings: () => req<{ local: LocalConfig }>("/models/local"),
  testLocal: (base_url: string, api_key?: string, password?: string) =>
    req<{ ok: boolean; error?: string; count?: number; models: Array<{ id: string }> }>("/models/local/test", {
      method: "POST",
      // No password reauth once logged in; password arg ignored server-side.
      // window from login decides.
      body: JSON.stringify({ base_url, api_key: api_key || null, password: password || "" }),
    }),
  saveLocal: (base_url: string, model: string, api_key: string, password: string) =>
    req<OkResult & { local?: LocalSettings }>("/models/local", {
      method: "POST",
      body: JSON.stringify({ base_url, model, api_key: api_key || null, password }),
    }),
  switchModel: (provider: string, model: string, password: string) =>
    req<OkResult>("/models/switch", {
      method: "POST",
      body: JSON.stringify({ provider, model, password }),
    }),

  // Local model discovery (managed llama.cpp; plan §6)
  localHardware: (refresh = false) =>
    req<LocalHardwareResult>(`/models/local/hardware?refresh=${refresh}`),
  localCatalogue: (showAll = false, context = 32768, kvQuant = "q8_0") =>
    req<LocalCatalogueResult>(
      `/models/local/catalogue?show_all=${showAll}&context=${context}` +
        `&kv_quant=${encodeURIComponent(kvQuant)}`),
  localInstalled: () => req<LocalInstalledResult>("/models/local/installed"),
  localInstallRuntime: (password: string) =>
    req<LocalJob>("/models/local/runtime/install", {
      method: "POST", body: JSON.stringify({ password }),
    }),
  localInstall: (catalogue_id: string, quant: string, context: number,
                 kv_quant: string, password: string) =>
    req<LocalJob>("/models/local/install", {
      method: "POST",
      body: JSON.stringify({ catalogue_id, quant, context, kv_quant, password }),
    }),
  localJob: (id: string) =>
    req<{ job: LocalJob }>(`/models/local/jobs/${encodeURIComponent(id)}`),
  localJobCancel: (id: string) =>
    req<{ job: LocalJob }>(`/models/local/jobs/${encodeURIComponent(id)}/cancel`,
      { method: "POST" }),
  localLoad: (preset_name: string) =>
    req<LocalActionResult>("/models/local/load", {
      method: "POST", body: JSON.stringify({ preset_name }),
    }),
  localUnload: (preset_name: string) =>
    req<LocalActionResult>("/models/local/unload", {
      method: "POST", body: JSON.stringify({ preset_name }),
    }),
  localSelect: (preset_name: string, password: string) =>
    req<LocalActionResult>("/models/local/select", {
      method: "POST", body: JSON.stringify({ preset_name, password }),
    }),
  localDelete: (preset_name: string, password: string) =>
    req<LocalActionResult>(
      `/models/local/installed/${encodeURIComponent(preset_name)}`, {
        method: "DELETE", body: JSON.stringify({ password }),
      }),
  localRuntimeAction: (action: "start" | "stop" | "restart") =>
    req<LocalActionResult>(`/models/local/runtime/${action}`,
      { method: "POST" }),
  localBenchmark: (preset_name: string) =>
    req<LocalJob>("/models/local/benchmark", {
      method: "POST", body: JSON.stringify({ preset_name }),
    }),
  localProbe: (preset_name: string) =>
    req<LocalActionResult & { passed?: boolean; checks?: unknown[] }>(
      "/models/local/probe", {
        method: "POST", body: JSON.stringify({ preset_name }),
      }),
  setProvider: (provider: string, model: string, password: string) =>
    req<OkResult & { runtime_provider?: unknown; note?: string }>("/config/provider", {
      method: "POST",
      body: JSON.stringify({ provider, model, password }),
    }),
  previewEnv: (values: Record<string, string>) =>
    req<EnvPreview>("/config/env/preview", {
      method: "POST",
      body: JSON.stringify({ values }),
    }),
  writeEnv: (values: Record<string, string>, password: string) =>
    req<EnvWriteResult>("/config/env", {
      method: "POST",
      body: JSON.stringify({ values, password }),
    }),

  live: () => req<LiveData>("/live"),
  liveErrors: () => req<{ errors: LiveError[] }>("/live/errors"),
  logs: (level = "", q = "", limit = 200) =>
    req<LogsResult>(
      `/logs?level=${encodeURIComponent(level)}&q=${encodeURIComponent(q)}&limit=${limit}`,
    ),

  analytics: () => req<AnalyticsResult>("/analytics"),
  series: (hours = 6) => req<SeriesResult>(`/analytics/series?hours=${hours}`),

  security: () => req<SecurityResult>("/security"),
  changePassword: (current: string, next: string) =>
    req<PasswordChangeResult>("/security/password", {
      method: "POST",
      body: JSON.stringify({ current, new: next }),
    }),
  revokeSessions: (session_id = "") =>
    req<SessionRevokeResult>("/security/sessions/revoke", {
      method: "POST",
      body: JSON.stringify({ session_id }),
    }),

  // Audit chain verification
  auditVerify: () => req<AuditVerifyResult>("/security/audit/verify"),

  // Harness integrations (Claude Code / Codex / Hermes / …)
  harnesses: (deep = false) => req<HarnessesResult>(`/harness?deep=${deep}`),
  harnessPlan: (name: string) => req<HarnessPlan>(`/harness/${name}/plan`),
  // Agent setup/configure needs no password reauth (session + CSRF only).
  harnessApply: (name: string, installMissing = true) =>
    req<HarnessApplyResult>(`/harness/${name}/apply`, {
      method: "POST",
      body: JSON.stringify({ install_missing: installMissing }),
    }),
  harnessVerify: (name: string) =>
    req<HarnessVerifyResult>(`/harness/${name}/verify`, { method: "POST" }),
  installState: () => req<import("../pages/Harnesses").InstallState>("/harness/install/state"),
  // CLI surfaces
  doctor: () => req<DoctorResult>("/system/doctor"),
  updateInfo: () => req<UpdateInfoResult>("/system/update"),
  applyUpdate: (password: string) =>
    req<UpdateResult>("/system/update", {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  changePort: (port: number, password: string) =>
    req<PortChangeResult>("/system/port", {
      method: "POST",
      body: JSON.stringify({ port, password }),
    }),
  importKeyFile: (path: string, password: string, provider = "") =>
    req<KeyMutationResult>("/keys/import-file", {
      method: "POST",
      body: JSON.stringify({ path, password, provider }),
    }),

  // Chat workspace
  chatAgents: () => req<ChatAgentsResult>("/chat/agents"),
  chatSessions: (agent = "", limit = 15, offset = 0) =>
    req<ChatSessionList>(
      `/chat/sessions?agent=${encodeURIComponent(agent)}&limit=${limit}&offset=${offset}`,
    ),
  chatSession: (sid: string, agent = "") =>
    req<ChatSessionDetail>(
      `/chat/sessions/${sid}${agent ? `?agent=${encodeURIComponent(agent)}` : ""}`,
    ),
  chatNewSession: (agent: string, model = "", cwd = "", title = "",
                   permissionMode = "", effort = "") =>
    req<{ session: import("../pages/chat/types").Session }>("/chat/sessions", {
      method: "POST",
      body: JSON.stringify({ agent, model, cwd, title,
                             permission_mode: permissionMode, effort }),
    }),
  chatSend: (sid: string, content: string, permissionMode = "", cwd = "",
             attachmentIds: string[] = [], effort = "", model = "",
             lane = "") =>
    req<{ ok: boolean; queued?: boolean; state?: string; position?: number; session_id?: string; adopted?: boolean }>(`/chat/sessions/${sid}/message`, {
      method: "POST",
      body: JSON.stringify({ content, permission_mode: permissionMode, cwd,
                             attachment_ids: attachmentIds, effort, model,
                             lane }),
    }, SEND_TIMEOUT),
  // Composer attachment upload: JSON base64 (CSRF middleware requires
  // application/json mutations; no multipart dependency). Generous
  // timeout — a 25MB video plus server-side frame extraction.
  chatUploadAttachment: (filename: string, dataBase64: string) =>
    req<{ attachment: import("../pages/chat/attachments").Attachment }>(
      "/chat/attachments", {
        method: "POST",
        body: JSON.stringify({ filename, data_base64: dataBase64 }),
      }, 180_000),
  chatCapabilities: () =>
    req<{
      voice: { browser_speech: boolean; server_transcription: boolean;
               reason: string };
      image: Record<string, string>;
      video: Record<string, string | boolean>;
      limits: { max_image_bytes: number; max_video_bytes: number;
                max_per_message: number };
    }>("/chat/capabilities"),
  chatFolders: () =>
    req<{ username: string; home: string; default: string;
          recents: { path: string; name: string; display: string }[] }>(
      "/chat/folders"),
  chatFolderSearch: (q: string) =>
    req<{ results: { path: string; name: string; display: string }[] }>(
      `/chat/folders/search?q=${encodeURIComponent(q)}`),
  chatPickFolder: (path: string) =>
    req<{ username: string; home: string; default: string;
          recents: { path: string; name: string; display: string }[] }>(
      "/chat/folders/recent", {
        method: "POST",
        body: JSON.stringify({ path }),
      }),
  chatSetCwd: (sid: string, cwd: string) =>
    req<OkResult>(`/chat/sessions/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ cwd }),
    }),
  chatSetPermissionMode: (sid: string, permissionMode: string) =>
    req<OkResult>(`/chat/sessions/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ permission_mode: permissionMode }),
    }),
  chatNativeModels: (agent: string) =>
    req<{ agent: string; lane: string; source: string; connected: boolean;
          connect_hint: string;
          models: { id: string; lane: string; name: string; note: string;
                    badges: string[]; context: string }[] }>(
      `/chat/native-models?agent=${encodeURIComponent(agent)}`),
  chatSetModel: (sid: string, model: string) =>
    req<OkResult>(`/chat/sessions/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ model }),
    }),
  chatSetEffort: (sid: string, effort: string) =>
    req<OkResult>(`/chat/sessions/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ effort }),
    }),
  approvalRules: () => req<{ rules: ApprovalRule[] }>("/chat/approval-rules"),
  approvalRuleRevoke: (id: string) =>
    req<OkResult>(`/chat/approval-rules/${id}`, { method: "DELETE" }),
  approvalRulesClear: () =>
    req<{ ok: boolean; cleared: number }>("/chat/approval-rules/clear",
      { method: "POST" }),
  chatApprovalDecision: (sid: string, approvalId: string,
                         decision: "allow" | "always" | "deny") =>
    req<OkResult>(`/chat/sessions/${sid}/approvals/${approvalId}`, {
      method: "POST",
      body: JSON.stringify({ decision }),
    }),
  chatRename: (sid: string, title: string) =>
    req<OkResult>(`/chat/sessions/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    }),
  chatDelete: (sid: string, password: string) =>
    req<OkResult>(`/chat/sessions/${sid}`, {
      method: "DELETE",
      body: JSON.stringify({ password }),
    }),
  chatCancel: (sid: string) =>
    req<{ ok: boolean }>(`/chat/sessions/${sid}/cancel`, { method: "POST" }),
  // Edit-and-resend / retry: backend stops the current run, truncates
  // the stored conversation to the target user message, rewinds the
  // harness (Codex thread/fork when exact, else fresh seeded session)
  // and queues the resend. Mechanism/detail say honestly which.
  chatEditMessage: (sid: string, mid: string, content: string) =>
    req<{ ok: boolean; queued?: boolean; mechanism: string; detail: string;
          removed_messages: number; target_message_id: string }>(
      `/chat/sessions/${sid}/messages/${mid}/edit`, {
        method: "POST",
        body: JSON.stringify({ content }),
      }, 60_000),
  chatRetryMessage: (sid: string, mid: string) =>
    req<{ ok: boolean; queued?: boolean; mechanism: string; detail: string;
          removed_messages: number; target_message_id: string }>(
      `/chat/sessions/${sid}/messages/${mid}/retry`, {
        method: "POST",
      }, 60_000),
  chatNewTerminal: (cwd = "", shell = "", password = "") =>
    req<TerminalCreateResult>("/chat/terminals", {
      method: "POST",
      body: JSON.stringify({ cwd, shell, password }),
    }),
  chatTerminals: () => req<{ terminals: TerminalInfo[] }>("/chat/terminals"),
  chatDeleteTerminal: (tid: string, password: string) =>
    req<{ ok: boolean }>(`/chat/terminals/${tid}`, {
      method: "DELETE",
      body: JSON.stringify({ password }),
    }),
  chatSearch: (q: string, agent = "", limit = 30) =>
    req<{ results: import("../pages/chat/types").Session[]; query: string }>(
      `/chat/search?q=${encodeURIComponent(q)}&agent=${encodeURIComponent(agent)}&limit=${limit}`,
    ),
  chatUsage: (sid: string) =>
    req<{ usage: SessionUsage }>(`/chat/sessions/${sid}/usage`),
  chatNotifications: () => req<{ notifications: ChatNotification[]; unread: number }>("/chat/notifications?limit=200"),
  // What "/" can offer: installed agents, skills and plugins. Read live from
  // disk, so a skill dropped in a second ago is already listed.
  chatCommands: () =>
    req<{
      agents: { name: string; display: string }[];
      skills: string[];
      plugins: string[];
    }>("/chat/commands"),
  chatReadNotifications: (ids: string[] | null = null) =>
    req<OkResult>("/chat/notifications/read", {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  // Web Push (PWA notifications while the app is closed)
  chatPushKey: () =>
    req<{ public_key: string; subscriptions: number }>("/chat/push/key"),
  chatPushSubscribe: (sub: PushSubscriptionJSON) =>
    req<{ ok: boolean; subscriptions: number }>("/chat/push/subscribe", {
      method: "POST",
      body: JSON.stringify(sub),
    }),
  chatPushUnsubscribe: (endpoint: string) =>
    req<{ ok: boolean; subscriptions: number }>("/chat/push/unsubscribe", {
      method: "POST",
      body: JSON.stringify({ endpoint }),
    }),
  chatSettings: () => req<ChatSettingsResult>("/chat/settings"),
  chatSetSettings: (values: Record<string, string>) =>
    req<ChatSettingsResult>("/chat/settings", {
      method: "POST",
      body: JSON.stringify({ values }),
    }),
  // Atlas Operator (agent="atlas"): brain routing, voice, memory,
  // delegation board, Auto-Best caps, kill switch, undo. Every caller
  // treats 404/501 as "backend lane not landed yet" and degrades
  // honestly (browser speech / local settings / live-session board).
  atlasBrain: (lane: "voice" | "planner" = "voice", pin = "") =>
    req<Record<string, unknown>>(
      `/chat/atlas/brain?lane=${lane}${pin ? `&model=${encodeURIComponent(pin)}` : ""}`),
  // JSON base64 like attachments: CSRF middleware requires
  // application/json mutations, so no multipart here either.
  // partial: cumulative audio-so-far -> local-only greedy preview
  // ({text, partial:true} or {busy:true} = keep previous preview).
  // format:"pcm16" = raw PCM16LE 16kHz mono, the call-capture path.
  atlasTranscribe: (
    audioBase64: string, mimeType: string, filename: string,
    opts?: { partial?: boolean; format?: string },
  ) =>
    req<Record<string, unknown>>(
      `/chat/atlas/voice/transcribe${opts?.partial ? "/partial" : ""}`, {
        method: "POST",
        body: JSON.stringify({
          audio_base64: audioBase64, mime_type: mimeType, filename,
          ...(opts?.format ? { format: opts.format } : {}),
        }),
      }, opts?.partial ? 20_000 : 120_000),
  atlasTts: (text: string, overrides?: Record<string, string>) =>
    reqBlob("/chat/atlas/voice/tts",
      overrides ? { text, overrides } : { text }),
  atlasVoiceWarm: () =>
    req<Record<string, unknown>>("/chat/atlas/voice/warm", {
      method: "POST", body: JSON.stringify({ force: false }),
    }),
  atlasFiller: (index: number) =>
    reqBlobGet(`/chat/atlas/voice/filler/${index}`),
  atlasMemory: (q = "") =>
    req<Record<string, unknown>>(
      `/chat/atlas/memory${q ? `?q=${encodeURIComponent(q)}` : ""}`),
  atlasMemoryAdd: (body: Record<string, unknown>) =>
    req<Record<string, unknown>>("/chat/atlas/memory", {
      method: "POST", body: JSON.stringify(body),
    }),
  atlasMemoryPatch: (id: string, body: Record<string, unknown>) =>
    req<Record<string, unknown>>(`/chat/atlas/memory/${encodeURIComponent(id)}`, {
      method: "PATCH", body: JSON.stringify(body),
    }),
  atlasMemoryForget: (id: string) =>
    req<Record<string, unknown>>(`/chat/atlas/memory/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  atlasDelegations: () =>
    req<Record<string, unknown>>("/chat/atlas/delegations"),
  // Backend contract: GET /status carries settings; POST /settings
  // takes {values: {atlas_*: string}}.
  atlasSettings: () =>
    req<Record<string, unknown>>("/chat/atlas/status"),
  atlasSaveSettings: (values: Record<string, string>) =>
    req<Record<string, unknown>>("/chat/atlas/settings", {
      method: "POST", body: JSON.stringify({ values }),
    }),
  atlasKillSwitch: (engaged: boolean) =>
    req<Record<string, unknown>>("/chat/atlas/kill-switch", {
      method: "POST", body: JSON.stringify({ engaged }),
    }),
  atlasUndoState: () =>
    req<Record<string, unknown>>("/chat/atlas/undo"),
  atlasUndo: () =>
    req<Record<string, unknown>>("/chat/atlas/undo", { method: "POST" }),

  // Git panel (Monitoring > Git)
  gitRepos: () => req<GitReposResult>("/git/repos"),
  gitRepoSearch: (q: string) =>
    req<{ results: GitRepoInfo[] }>(`/git/repos/search?q=${encodeURIComponent(q)}`),
  gitPickRepo: (path: string) =>
    req<GitReposResult>("/git/repos/recent", {
      method: "POST",
      body: JSON.stringify({ path }),
    }),
  gitStatus: (path: string) =>
    req<GitStatus>(`/git/status?path=${encodeURIComponent(path)}`),
  gitLog: (path: string, limit = 30) =>
    req<GitLogResult>(`/git/log?path=${encodeURIComponent(path)}&limit=${limit}`),
  gitDiff: (path: string, file: string, staged: boolean) =>
    req<GitDiffResult>(
      `/git/diff?path=${encodeURIComponent(path)}&file=${encodeURIComponent(file)}&staged=${staged}`),
  gitStage: (path: string, files: string[], all = false) =>
    req<GitActionResult>("/git/stage", {
      method: "POST",
      body: JSON.stringify({ path, files, all }),
    }),
  gitUnstage: (path: string, files: string[], all = false) =>
    req<GitActionResult>("/git/unstage", {
      method: "POST",
      body: JSON.stringify({ path, files, all }),
    }),
  gitCommit: (path: string, message: string) =>
    req<GitActionResult>("/git/commit", {
      method: "POST",
      body: JSON.stringify({ path, message }),
    }),
  gitPush: (path: string, setUpstream = false) =>
    req<GitActionResult>("/git/push", {
      method: "POST",
      // confirm is set only here, and this is only called from the
      // push-confirmation dialog — never from a bare button click.
      body: JSON.stringify({ path, confirm: true, set_upstream: setUpstream }),
    }),
  gitPull: (path: string) =>
    req<GitActionResult>("/git/pull", {
      method: "POST",
      body: JSON.stringify({ path }),
    }),

  // Multi-Agent Room (spec §2.11): rooms, timeline, board, approvals.
  roomList: (q = "", archived = false, limit = 50, offset = 0) =>
    req<{ rooms: import("../pages/chat/room/roomTypes").Room[]; total: number }>(
      `/room/rooms?q=${encodeURIComponent(q)}&archived=${archived}&limit=${limit}&offset=${offset}`),
  roomSearch: (q: string, limit = 30) =>
    req<{ rooms: import("../pages/chat/room/roomTypes").Room[]; total?: number }>(
      `/room/search?q=${encodeURIComponent(q)}&limit=${limit}`),
  roomCreate: (title: string, cwd: string,
               permissionModes: Record<string, string> = {}) =>
    req<import("../pages/chat/room/roomTypes").RoomDetail>("/room/rooms", {
      method: "POST",
      body: JSON.stringify({ title, cwd, permission_modes: permissionModes }),
    }),
  roomGet: (roomId: string) =>
    req<import("../pages/chat/room/roomTypes").RoomDetail>(
      `/room/rooms/${roomId}`),
  roomPatch: (roomId: string, patch: Record<string, unknown>) =>
    req<{ room: import("../pages/chat/room/roomTypes").Room }>(
      `/room/rooms/${roomId}`, { method: "PATCH", body: JSON.stringify(patch) }),
  roomArchive: (roomId: string) =>
    req<{ room: import("../pages/chat/room/roomTypes").Room }>(
      `/room/rooms/${roomId}/archive`, { method: "POST" }),
  roomRestore: (roomId: string) =>
    req<{ room: import("../pages/chat/room/roomTypes").Room }>(
      `/room/rooms/${roomId}/restore`, { method: "POST" }),
  roomPostMessage: (roomId: string, content: string,
                    replyTo = "", replyToAgent = "") =>
    req<{ message: import("../pages/chat/room/roomTypes").TimelineItem;
          mentions: string[]; unknown_mentions: string[];
          routed_to: string[]; dispatch?: string }>(
      `/room/rooms/${roomId}/messages`, {
        method: "POST",
        body: JSON.stringify({ content, reply_to: replyTo || null,
                               reply_to_agent: replyToAgent || null }),
      }, 60_000),
  roomTimeline: (roomId: string, afterSeq = 0, limit = 200) =>
    req<{ items: import("../pages/chat/room/roomTypes").TimelineItem[];
          max_seq?: number }>(
      `/room/rooms/${roomId}/timeline?after_seq=${afterSeq}&limit=${limit}`),
  roomTasks: (roomId: string) =>
    req<{ tasks: import("../pages/chat/room/roomTypes").RoomTask[];
          board: Record<string, import("../pages/chat/room/roomTypes").RoomTask[]>;
          columns: string[] }>(`/room/rooms/${roomId}/tasks`),
  roomTask: (roomId: string, taskId: string) =>
    req<{ task: import("../pages/chat/room/roomTypes").RoomTask;
          handover?: Record<string, unknown> }>(
      `/room/rooms/${roomId}/tasks/${taskId}`),
  roomApprovals: (roomId: string, status = "pending") =>
    req<{ approvals: import("../pages/chat/room/roomTypes").RoomApproval[];
          available?: boolean }>(
      `/room/rooms/${roomId}/approvals?status=${status}`),
  roomResolveApproval: (roomId: string, approvalId: string,
                        decision: "allow_once" | "always" | "deny") =>
    req<{ ok: boolean }>(`/room/rooms/${roomId}/approvals/${approvalId}`, {
      method: "POST", body: JSON.stringify({ decision }),
    }),
  roomStop: (roomId: string, agent: string) =>
    req<{ ok: boolean }>(`/room/rooms/${roomId}/stop`, {
      method: "POST", body: JSON.stringify({ agent }),
    }),
  roomStopAll: (roomId: string) =>
    req<{ ok: boolean }>(`/room/rooms/${roomId}/stop-all`, { method: "POST" }),
  roomResume: (roomId: string, agent = "", taskId = "", budgetRaise?: number) =>
    req<{ ok: boolean }>(`/room/rooms/${roomId}/resume`, {
      method: "POST",
      body: JSON.stringify({ agent: agent || null, task_id: taskId || null,
                             budget_raise: budgetRaise ?? null }),
    }),
  roomRedirect: (roomId: string, content: string, agent = "") =>
    req<{ ok: boolean; routed_to: string[] }>(
      `/room/rooms/${roomId}/redirect`, {
        method: "POST",
        body: JSON.stringify({ content, agent: agent || null }),
      }),
  roomSetMemberPermission: (roomId: string, agent: string, mode: string) =>
    req<{ member: import("../pages/chat/room/roomTypes").RoomMember }>(
      `/room/rooms/${roomId}/members/${agent}`, {
        method: "PATCH", body: JSON.stringify({ permission_mode: mode }),
      }),
  roomCheckpoints: (roomId: string) =>
    req<{ checkpoints: import("../pages/chat/room/roomTypes").RoomCheckpoint[] }>(
      `/room/rooms/${roomId}/checkpoints`),
  roomCompareCheckpoints: (roomId: string, a: string, b: string) =>
    req<{ files: { path: string; additions?: number; deletions?: number }[];
          available?: boolean; a?: unknown; b?: unknown }>(
      `/room/rooms/${roomId}/checkpoints/compare?a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`),
  roomRollbackRequest: (roomId: string, checkpointId: string) =>
    req<{ approval?: import("../pages/chat/room/roomTypes").RoomApproval }>(
      `/room/rooms/${roomId}/checkpoints/${checkpointId}/rollback-request`,
      { method: "POST" }),
  roomDigest: (roomId: string) =>
    req<{ digest: { content: string; data?: Record<string, unknown>;
                    version?: number; source_seq?: number } }>(
      `/room/rooms/${roomId}/digest`),
  roomChanges: (roomId: string) =>
    req<{ files: { path: string; additions?: number; deletions?: number }[];
          available?: boolean;
          checkpoint?: import("../pages/chat/room/roomTypes").RoomCheckpoint | null;
          diff_stats?: Record<string, unknown> }>(
      `/room/rooms/${roomId}/changes`),

  // Overview: per-harness usage from stored chat data
  harnessUsage: () => req<HarnessUsageResult>("/analytics/harness-usage"),
};

export { csrfToken, BASE };
