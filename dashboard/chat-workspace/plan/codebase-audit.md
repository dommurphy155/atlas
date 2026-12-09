> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Codebase Audit — What Exists, What We Reuse

Verified by reading the actual source on the dev box (Atlas 0.2.2 tree,
commit `d2b2e26`). Every path/name below is real.

## 1. Backend (FastAPI)

Entry: `dashboard/api/main.py` (320 lines)

- `FastAPI(...)` with `docs_url/redoc_url/openapi_url = None`.
- Middleware stack (`@app.middleware("http")`, outermost first):
  1. `security_headers` — Host allowlist + CSP + 12 security headers.
  2. `csrf_protection` — Origin check against `ALLOWED_HOSTS`.
  3. `body_size_limit` — `MAX_BODY_BYTES`.
  4. `request_id` — correlation header.
- Routers registered from `dashboard/api/routers/`: `auth, system, keys,
config, monitor, analytics, security, models, harness`.
- SPA served from `WEB_DIST` (`dashboard/web/dist`): `@app.get("/{full_path:path}")`.

Config: `dashboard/api/config.py` — `APP_HOST=127.0.0.1`, `APP_PORT=8080`,
`DATA_DIR` honours `ATLAS_DATA_DIR`, `DB_PATH`, `PROXY_BASE`, session policy,
`WEB_DIST`, `ALLOWED_HOSTS`.

Auth/security: `dashboard/api/deps.py`

- `require_session(request)` — cookie session → user dict.
- `require_csrf(request)` — double-submit `atlas_csrf` cookie vs
  `x-csrf-token` header.
- `require_reauth(request, password)` — password re-entry for destructive ops.
- `rate_limit(request, limit, window)` — in-memory limiter.
  Security core: `dashboard/api/security.py` (732 lines) — Argon2, TOTP,
  sessions, lockout, audit HMAC chain, recovery codes.

DB: `dashboard/api/db.py` — SQLite, WAL, `connect()` / `write_lock()`
context managers, `harden_permissions()` (0600/0700).

### Services (`dashboard/api/services/`) — REUSE THESE PATTERNS

- `proxy_client.py` — httpx client to the proxy.
- `runtime_service.py` — proxy lifecycle via `atlas/bin/runtime.py`.
- `system_service.py` — allow-listed systemctl actions, backups.
- `log_service.py` — log tail + secret redaction (`redact()`, `_SECRET_PATTERNS`).
- `harness_service.py` — **the key precedent**: wraps `atlas/bin/harness/core.py`
  verbatim. `list_harnesses()`, `status(harness, deep)`, `overview()`,
  `plan(harness)`, `apply(harness)`, `start_install()`, `install_state()`,
  `verify()`. Uses `redirect_stdout` + a worker thread to capture an install
  transcript as data. **The Chat backend must follow this exact pattern** for
  invoking agents.

### Harness adapter layer (`atlas/bin/harness/`) — REUSE

- `core.py`: `HarnessAdapter` base with `detect()`, `install()`,
  `inspect_and_plan()`, `verify()`, `status(deep)`, `config_path()`,
  `executables()`, `config_state()`, `verify_cmd`, `display`. Registry via
  `available_harnesses()` + `_load_adapter(name)`. Orchestrator `dispatch(args,
auto=)` with backup/atomic-write/rollback/signal handling.
- `claude.py`, `codex.py`, `hermes.py`: concrete adapters.
- `ATLAS_BASE_URL = http://127.0.0.1:8788`, `ATLAS_LOCAL_KEY` etc. live here.

**Conclusion:** agent _installation/configuration_ is a solved problem and is
fully reusable. Chat adds agent _execution_ on top — a different concern.

## 2. Frontend (React 18 + Vite + TS, no router lib)

- `dashboard/web/src/App.tsx`: hand-rolled page switch (`page: string` state,
  `NAV.some(...)` gate). No react-router. Pages imported directly; rendered by
  `{page === "overview" && <Overview go={go}/>}`.
- `dashboard/web/src/components/Sidebar.tsx`: exports `NAV` array
  (`{id,label,icon,section?}`) using `lucide-react` icons. **Adding "Chat" =
  one entry in `NAV` + one branch in `App.tsx`.**
- `components/ui.tsx`: `PageHead`, `Card`, `Strip`, etc.
- `components/Toast.tsx`: `ToastProvider` context.
- `components/TopBar.tsx`.
- `lib/api.ts`: typed fetch client; reads `atlas_csrf` cookie, sends
  `x-csrf-token` on non-GET; `BASE` resolves mount path; 30s timeout.
- `styles/tokens.css` (120 lines): the design system.
  - `--bg #0d0f11`, `--surface #14171a`, `--border #2c3238`,
    `--text #e8eaed`, `--accent #e8a33d` (orange), `--ok #6cab80`,
    `--warn #cbaa55`, `--bad #cc7770`, `--info #6b8ba8`.
  - `--font-sans Inter`, `--font-mono JetBrains Mono`.
  - `--sidebar-w 232px`, `--topbar-h 52px`, `--shadow-pop`.
- `styles/app.css` (970 lines): `.sidebar`, `.topbar`, `.page-head`, `.btn`,
  `.btn-primary`, `.card`, etc. **All new Chat CSS must use the tokens.**

**Conclusion:** the reference design (dark charcoal + orange accent,
charcoal panels, hairline borders) is _already_ the Atlas design language.
The Chat workspace must be built with existing tokens/primitives, not a new
theme.

## 3. Runtime & packaging

- Python venv at `<repo>/.venv`; requirements: fastapi, uvicorn[standard],
  httpx, h2, orjson, rich, argon2, pyotp, bcrypt, cryptography, uvloop.
- `websockets 17.1` and `uvicorn 0.54.0` are present — **WebSocket support is
  available** via uvicorn's built-in `websockets` handling.
- `pty` + `termios` import fine on POSIX.
- Dashboard built with `bun run build`/`npm run build`
  (`_ensure_frontend_built` in `setup/dashboard_setup.py`).
- npm distribution (`npm/`) bundles the repo tarball; `bin/atlas.js` forwards
  to the Python CLI. Chat is part of the dashboard, so it ships automatically.

## 4. Tests

`tests/` has 179 passing tests (setup, ports, updater, harness). **No dashboard
tests yet.** Pytest is the runner; `tests/` uses `sys.path.insert` to import
repo modules. New Chat tests follow this convention.

## 5. Reusable building blocks — summary

| Need                        | Reuse                                                         |
| --------------------------- | ------------------------------------------------------------- |
| Agent detect/install/config | `atlas/bin/harness/*` via `harness_service`                   |
| Auth on routes              | `deps.require_session/require_csrf/require_reauth/rate_limit` |
| DB persistence              | `db.connect()` / `db.write_lock()`                            |
| Process control precedent   | `harness_service.start_install()` (thread + state)            |
| Secret redaction            | `log_service.redact()`                                        |
| Design system               | `tokens.css` + `app.css` classes + `ui.tsx` primitives        |
| Nav registration            | `Sidebar.NAV` + `App.tsx` switch                              |
| API client                  | `lib/api.ts` (extend with chat methods)                       |
| Realtime transport          | uvicorn + `websockets` (already installed)                    |
| PTY                         | stdlib `pty`/`termios` (POSIX); `pywinpty`/ConPTY on Windows  |

## 6. Existing bugs / notes (DOCUMENT ONLY — not fixing)

- `atlas/bin/harness/core.py` `status()` calls `config_state()`; ensure not
  invoked on the request thread for deep checks (shells out) — already gated by
  `deep`.
- `harness_service._INSTALL_STATE` is process-global and single-flight; the
  Chat manager must keep its own per-session state, not reuse this.
