// Typed API client. credentials: include for cookie-based sessions.
// CSRF double-submit: reads atlas_csrf cookie, sends x-csrf-token on mutations.
//
// BASE resolves the mount point: same-origin root normally, or a reverse-proxy
// subpath (/atlas/) when served under one. Relative base in vite.config keeps
// asset URLs working in both placements.

const BASE = (() => {
  // Mount point: subpath /atlas/ under the same-host nginx, else "".
  // (A former meta[name=atlas-base] branch was unreachable — nothing ever
  // injected that meta tag — and was removed in the cleanup.)
  const p = window.location.pathname;
  const i = p.indexOf("/atlas");
  return i >= 0 ? "/atlas" : "";
})();

const REQUEST_TIMEOUT = 30_000; // 30s
// Queuing a turn returns immediately; only a slow/queued backend hits this.
const SEND_TIMEOUT = 8_000;

function csrfToken(): string {
  const m = document.cookie.match(/(?:^|;\s*)atlas_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : "";
}

export class ApiError extends Error {
  status?: number;
  constructor(message: string, status?: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

function toApiError(e: unknown): ApiError {
  if (e instanceof DOMException && e.name === "AbortError")
    return new ApiError("The request timed out. Please try again.");
  if (e instanceof ApiError) return e;
  if (e instanceof Error) return new ApiError(e.message);
  return new ApiError("Unexpected error");
}

async function req<T>(path: string, opts: RequestInit = {},
                      timeoutMs = REQUEST_TIMEOUT): Promise<T> {
  const method = (opts.method || "GET").toUpperCase();
  const headers: Record<string, string> = { ...(opts.headers as any) };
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

    // A 204/empty success has no body and no content-type — it is not an error.
    if (res.ok && (res.status === 204 || res.status === 205)) return undefined as T;
    const raw = await res.text();
    // Validate content-type is JSON (defense against unexpected HTML error pages)
    const ct = res.headers.get("content-type") || "";
    if (!ct.includes("application/json") && res.ok && raw) {
      throw new Error("Unexpected response format");
    }

    if (!res.ok) {
      let detail = res.statusText;
      try {
        // The body was already consumed as text above — parse THAT, never
        // res.json() again (single-use stream; the old code threw here and
        // every server error degraded to a bare statusText).
        const j = raw ? JSON.parse(raw) : {};
        // One wire format: {error:{code,title,detail}} (Stage 5.1 — the
        // backend now envelops every HTTPException, so no dual-parse).
        detail = j.error?.detail || detail;
      } catch {
        /* ignore parse errors */
      }
      // An expired or revoked session must return the user to the login screen
      // rather than leaving every page showing a stale error.
      if (res.status === 401 && !path.startsWith("/auth/")) {
        if (window.location.pathname !== "/login") location.reload();
      }
      throw new ApiError(detail, res.status);
    }
    try {
      return (raw ? JSON.parse(raw) : undefined) as T;
    } catch {
      throw new Error("The server returned an unreadable response.");
    }
  } catch (e: unknown) {
    throw toApiError(e);
  } finally {
    clearTimeout(timeout);
  }
}


// ---------------------------------------------------------------------------
// Response types (mirror dashboard/api dicts; extend as pages adopt them)
// ---------------------------------------------------------------------------
export interface AuthStatus { configured: boolean; authenticated: boolean }
export interface Me { username: string; session: { created_at: number; expires_at: number; ip: string }; csrf_token: string }
export interface LoginResult { ok: boolean; csrf_token: string }
export interface Overview {
  proxy: { reachable: boolean; keys?: { total: number; healthy: number; cooling: number; suspended: number; in_flight: number } };
  keys?: { total: number; healthy: number; cooling: number; suspended: number; in_flight: number };
  [k: string]: unknown;
}
export interface SystemStatus { [k: string]: unknown }
export interface Diagnostics { [k: string]: unknown }
export interface LiveData {
  requests: Array<Record<string, unknown> & { id?: string; model?: string; state?: string }>;
  summary: { total?: number; failed?: number; avg_latency_ms?: number; [k: string]: unknown };
  proxy: { reachable: boolean; keys?: { in_flight: number; healthy: number; total: number }; [k: string]: unknown };
}
export interface LogLine { ts?: number; level?: string; msg?: string; text?: string; [k: string]: unknown }
export interface LogsResult { lines: LogLine[]; levels: string[] }
export interface KeyInfo { fingerprint: string; prefix?: string; state?: string; [k: string]: unknown }
export interface KeysResult { keys: KeyInfo[]; total?: number; [k: string]: unknown }
export interface ConfigResult {
  resolved: Record<string, unknown>;
  runtime_provider: { provider?: string; model?: string; [k: string]: unknown };
  providers: string[];
}
export interface EnvItem { key: string; value: string | null; default?: string; [k: string]: unknown }
export interface EnvResult { items: EnvItem[]; [k: string]: unknown }
export interface ProvidersResult {
  providers: Array<{ key: string; label: string; description?: string }>;
  active: { provider?: string; model?: string; [k: string]: unknown };
  resolved: Record<string, unknown>;
}
export interface CatalogueResult { models: Array<{ id: string; [k: string]: unknown }>; [k: string]: unknown }
export interface AnalyticsResult {
  models: Array<{ model?: string; [k: string]: unknown }>;
  keys: unknown;
  series: unknown;
  samples: number;
  interval_seconds: number;
}
export interface SeriesResult { points?: Array<Record<string, unknown>>; [k: string]: unknown }
export interface SecurityResult { [k: string]: unknown }
export interface AuditVerifyResult { ok: boolean; rows?: number; [k: string]: unknown }
export interface HarnessInfo { name: string; display?: string; installed?: boolean; configured?: boolean; [k: string]: unknown }
export interface ChatAgentsResult {
  agents: Array<{
    name: string; display: string; installed: boolean; configured: boolean;
    auth_source?: string; binary?: string;
  }>;
}
export interface ChatNotification {
  id: string; kind: string; agent: string; session_id: string;
  title: string; body: string; ts: number; read: number;
}

export const api = {
  status: () => req<AuthStatus>("/auth/status"),
  me: () => req<Me>("/auth/me"),
  login: (b: { password: string; code?: string; recovery_code?: string }) =>
    req<LoginResult>("/auth/login", { method: "POST", body: JSON.stringify(b) }),
  logout: () => req<{ ok: boolean }>("/auth/logout", { method: "POST" }),

  overview: () => req<Overview>("/overview"),
  systemStatus: () => req<SystemStatus>("/system/status"),
  diagnostics: () => req<Diagnostics>("/system/diagnostics"),
  updates: () => req<any>("/system/updates"),
  backups: () => req<any>("/system/backups"),
  unitAction: (unit: string, action: string, password: string) =>
    req<any>(`/system/${unit}/${action}`, {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  backup: (password: string, label = "") =>
    req<any>("/system/backup", {
      method: "POST",
      body: JSON.stringify({ password, label }),
    }),

  keys: (limit = 400, offset = 0) =>
    req<KeysResult>(`/keys?limit=${limit}&offset=${offset}`),
  keysPage: (offset: number, limit: number) =>
    req<KeysResult>(`/keys?limit=${limit}&offset=${offset}`),
  importKeys: (keys: string[], password: string) =>
    req<any>("/keys/import", {
      method: "POST",
      body: JSON.stringify({ keys, password }),
    }),
  removeKey: (fingerprint: string, password: string) =>
    req<any>("/keys/remove", {
      method: "POST",
      body: JSON.stringify({ fingerprint, password }),
    }),
  toggleKey: (fingerprint: string, enabled: boolean, password: string) =>
    req<any>("/keys/toggle", {
      method: "POST",
      body: JSON.stringify({ fingerprint, enabled, password }),
    }),
  bulkToggle: (fingerprints: string[], enabled: boolean, password: string) =>
    req<any>("/keys/bulk-toggle", {
      method: "POST",
      body: JSON.stringify({ fingerprints, enabled, password }),
    }),

  config: () => req<ConfigResult>("/config"),
  env: () => req<EnvResult>("/config/env"),

  modelProviders: () => req<any>("/models/providers"),
  catalogue: (provider: string, refresh = false, freeOnly = true) =>
    req<any>(
      `/models/catalogue?provider=${encodeURIComponent(provider)}&refresh=${refresh}&free_only=${freeOnly}`,
    ),
  switchModel: (provider: string, model: string, password: string) =>
    req<any>("/models/switch", {
      method: "POST",
      body: JSON.stringify({ provider, model, password }),
    }),
  setProvider: (provider: string, model: string, password: string) =>
    req<any>("/config/provider", {
      method: "POST",
      body: JSON.stringify({ provider, model, password }),
    }),
  previewEnv: (values: Record<string, string>, password: string) =>
    req<any>("/config/env/preview", {
      method: "POST",
      body: JSON.stringify({ values, password }),
    }),
  writeEnv: (values: Record<string, string>, password: string) =>
    req<any>("/config/env", {
      method: "POST",
      body: JSON.stringify({ values, password }),
    }),

  live: () => req<LiveData>("/live"),
  liveErrors: () => req<{ errors: LiveData["requests"] }>("/live/errors"),
  logs: (level = "", q = "", limit = 200) =>
    req<LogsResult>(
      `/logs?level=${encodeURIComponent(level)}&q=${encodeURIComponent(q)}&limit=${limit}`,
    ),

  analytics: () => req<AnalyticsResult>("/analytics"),
  series: (hours = 6) => req<SeriesResult>(`/analytics/series?hours=${hours}`),

  security: () => req<SecurityResult>("/security"),
  changePassword: (current: string, next: string) =>
    req<any>("/security/password", {
      method: "POST",
      body: JSON.stringify({ current, new: next }),
    }),
  revokeSessions: (session_id = "") =>
    req<any>("/security/sessions/revoke", {
      method: "POST",
      body: JSON.stringify({ session_id }),
    }),

  // Audit chain verification
  auditVerify: () => req<AuditVerifyResult>("/security/audit/verify"),

  // Harness integrations (Claude Code / Codex / Hermes / …)
  harnesses: (deep = false) => req<{ harnesses: HarnessInfo[]; [k: string]: unknown }>(`/harness?deep=${deep}`),
  harnessPlan: (name: string) => req<any>(`/harness/${name}/plan`),
  harnessApply: (name: string, password: string, installMissing = true) =>
    req<any>(`/harness/${name}/apply`, {
      method: "POST",
      body: JSON.stringify({ password, install_missing: installMissing }),
    }),
  harnessVerify: (name: string) =>
    req<any>(`/harness/${name}/verify`, { method: "POST" }),
  installState: () => req<any>("/harness/install/state"),

  // CLI surfaces
  doctor: () => req<any>("/system/doctor"),
  updateInfo: () => req<any>("/system/update"),
  applyUpdate: (password: string) =>
    req<any>("/system/update", {
      method: "POST",
      body: JSON.stringify({ password }),
    }),
  changePort: (port: number, password: string) =>
    req<any>("/system/port", {
      method: "POST",
      body: JSON.stringify({ port, password }),
    }),
  importKeyFile: (path: string, password: string) =>
    req<any>("/keys/import-file", {
      method: "POST",
      body: JSON.stringify({ path, password }),
    }),

  // Chat workspace
  chatAgents: () => req<ChatAgentsResult>("/chat/agents"),
  chatSessions: (agent = "", limit = 20, offset = 0) =>
    req<any>(
      `/chat/sessions?agent=${encodeURIComponent(agent)}&limit=${limit}&offset=${offset}`,
    ),
  chatSession: (sid: string, agent = "") =>
    req<any>(
      `/chat/sessions/${sid}${agent ? `?agent=${encodeURIComponent(agent)}` : ""}`,
    ),
  chatNewSession: (agent: string, model = "", cwd = "", title = "") =>
    req<any>("/chat/sessions", {
      method: "POST",
      body: JSON.stringify({ agent, model, cwd, title }),
    }),
  chatSend: (sid: string, content: string) =>
    req<any>(`/chat/sessions/${sid}/message`, {
      method: "POST",
      body: JSON.stringify({ content }),
    }, SEND_TIMEOUT),
  chatRename: (sid: string, title: string) =>
    req<any>(`/chat/sessions/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    }),
  chatDelete: (sid: string, password: string) =>
    req<any>(`/chat/sessions/${sid}`, {
      method: "DELETE",
      body: JSON.stringify({ password }),
    }),
  chatCancel: (sid: string) =>
    req<any>(`/chat/sessions/${sid}/cancel`, { method: "POST" }),
  chatNewTerminal: (cwd = "", shell = "", password = "") =>
    req<any>("/chat/terminals", {
      method: "POST",
      body: JSON.stringify({ cwd, shell, password }),
    }),
  chatTerminals: () => req<any>("/chat/terminals"),
  chatDeleteTerminal: (tid: string, password: string) =>
    req<any>(`/chat/terminals/${tid}`, {
      method: "DELETE",
      body: JSON.stringify({ password }),
    }),
  chatNotifications: () => req<{ notifications: ChatNotification[]; unread: number }>("/chat/notifications"),
  // What "/" can offer: installed agents, skills and plugins. Read live from
  // disk, so a skill dropped in a second ago is already listed.
  chatCommands: () =>
    req<{
      agents: { name: string; display: string }[];
      skills: string[];
      plugins: string[];
    }>("/chat/commands"),
  chatReadNotifications: (ids: string[] | null = null) =>
    req<any>("/chat/notifications/read", {
      method: "POST",
      body: JSON.stringify({ ids }),
    }),
  chatSettings: () => req<any>("/chat/settings"),
  chatSetSettings: (values: Record<string, string>) =>
    req<any>("/chat/settings", {
      method: "POST",
      body: JSON.stringify({ values }),
    }),
};

export { csrfToken, BASE };
