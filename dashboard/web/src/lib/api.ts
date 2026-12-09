// Typed API client. credentials: include for cookie-based sessions.
// CSRF double-submit: reads atlas_csrf cookie, sends x-csrf-token on mutations.
//
// BASE resolves the mount point: same-origin root normally, or a reverse-proxy
// subpath (/atlas/) when served under one. Relative base in vite.config keeps
// asset URLs working in both placements.

const BASE = (() => {
  const m = document.querySelector("meta[name='atlas-base']");
  if (m?.getAttribute("content"))
    return m.getAttribute("content")!.replace(/\/$/, "");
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
        // Support both old format (detail) and new format (error.detail)
        detail = j.detail || j.error?.detail || detail;
      } catch {
        /* ignore parse errors */
      }
      // An expired or revoked session must return the user to the login screen
      // rather than leaving every page showing a stale error.
      if (res.status === 401 && !path.startsWith("/auth/")) {
        if (window.location.pathname !== "/login") location.reload();
      }
      const err = new Error(detail) as Error & { status?: number };
      err.status = res.status;
      throw err;
    }
    try {
      return (raw ? JSON.parse(raw) : undefined) as T;
    } catch {
      throw new Error("The server returned an unreadable response.");
    }
  } catch (e: any) {
    if (e && e.name === "AbortError") {
      const err = new Error("The request timed out. Please try again.") as Error & { status?: number };
      throw err;
    }
    throw e;
  } finally {
    clearTimeout(timeout);
  }
}

export const api = {
  status: () => req<any>("/auth/status"),
  me: () => req<any>("/auth/me"),
  setupComplete: (b: any) =>
    req<any>("/setup/complete", { method: "POST", body: JSON.stringify(b) }),
  login: (b: any) =>
    req<any>("/auth/login", { method: "POST", body: JSON.stringify(b) }),
  logout: () => req<any>("/auth/logout", { method: "POST" }),

  overview: () => req<any>("/overview"),
  systemStatus: () => req<any>("/system/status"),
  diagnostics: () => req<any>("/system/diagnostics"),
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
    req<any>(`/keys?limit=${limit}&offset=${offset}`),
  keysPage: (offset: number, limit: number) =>
    req<any>(`/keys?limit=${limit}&offset=${offset}`),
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

  config: () => req<any>("/config"),
  env: () => req<any>("/config/env"),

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

  live: () => req<any>("/live"),
  liveErrors: () => req<any>("/live/errors"),
  logs: (level = "", q = "", limit = 200) =>
    req<any>(
      `/logs?level=${encodeURIComponent(level)}&q=${encodeURIComponent(q)}&limit=${limit}`,
    ),

  analytics: () => req<any>("/analytics"),
  series: (hours = 6) => req<any>(`/analytics/series?hours=${hours}`),

  security: () => req<any>("/security"),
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
  auditVerify: () => req<any>("/security/audit/verify"),

  // Harness integrations (Claude Code / Codex / Hermes / …)
  harnesses: (deep = false) => req<any>(`/harness?deep=${deep}`),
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
  chatAgents: () => req<any>("/chat/agents"),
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
  chatNotifications: () => req<any>("/chat/notifications"),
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
