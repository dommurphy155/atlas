# Golden contract harness (Rust dashboard daemon, Phase 0)

Records the Python dashboard's observable contract against a seeded temp
data dir, replays it against any implementation, diffs status, contract
headers and body with volatile fields masked. This is the parity gate from
`../SPEC.md` ("Golden contract tests") and `../PLAN.md` Phase 0. No server
code lives here.

## Files

| File | What |
|---|---|
| `harness.py` | Seed, inventory, record, check. Stdlib plus the repo venv (FastAPI TestClient for in-process Python runs). |
| `cases.json` | Ordered, stateful cases (anon/auth cookie jars, captures for ids/csrf/etag). |
| `golden.json` | Recorded masked responses from Python. Regenerate only via `record`, review the diff like a contract change. |
| `routes.json` / `routes.md` | Full route inventory generated from the FastAPI route table. Do not hand-edit. |
| `test_contract_harness.py` | Unit tests for masking/diff plus inventory/case sanity. |

## Run

From repo root with the repo venv:

```sh
.venv/bin/python docs/rust-dashboard/contract/harness.py inventory
.venv/bin/python docs/rust-dashboard/contract/harness.py record
.venv/bin/python docs/rust-dashboard/contract/harness.py check
.venv/bin/python -m pytest docs/rust-dashboard/contract/test_contract_harness.py -q
```

`record`/`check` without `--base-url` run Python in-process (TestClient,
lifespan on) against a fresh temp seed. Expect roughly a minute: several
endpoints do discovery/filesystem work even when empty.

Against a running server (the Rust daemon later, or Python launched by
hand), seed first, launch with the printed env, then check:

```sh
.venv/bin/python docs/rust-dashboard/contract/harness.py seed --dir /tmp/atlas-golden-seed
# launch server with the printed exports, on some port
.venv/bin/python docs/rust-dashboard/contract/harness.py check \
    --base-url http://127.0.0.1:<port> --server-seed-dir /tmp/atlas-golden-seed
```

Cases are stateful (login, create session/room/memory, delete, logout), so
every run needs a fresh seed. The harness refuses a non-empty seed dir.
The seed writes `DASHBOARD_PORT=18099` into the seed `.env` (override with
`seed --port`): `dashboard/api/config.py` reads the env file, seed first
then repo `.env`, before the process environment, so an exported
`DASHBOARD_PORT` alone would lose to the repo `.env` and bind the live
8080. The Rust daemon should preserve or deliberately fix that precedence;
either way it is now pinned here.

## Isolation

Every path the dashboard can read is pinned inside the seed dir before any
dashboard import: `HOME`, XDG dirs, `ATLAS_DATA_DIR`,
`DASHBOARD_DATA_DIR`, `ATLAS_ENV_FILE`, `DASHBOARD_WEB_DIST`.
`ATLAS_PROXY_URL` points at a dead loopback port and `PATH` has no harness
binaries, so proxy/agent/harness detection is the deterministic
unreachable/not-installed shape. The frontend dist is synthetic
(`index.html` + one asset), pinning SPA fallback and asset ETag/304
without depending on the real build.

The only account is a synthetic admin in the temp DB; the password and
audit HMAC key are fixed test strings in `harness.py`. Nothing here reads
the live data dir, live `.env`, live keys or live sessions, and golden
output masks csrf/session/token values, ids, timestamps, etags, request
ids and seed/repo paths.

## Coverage and deferred routes

Cases pin: health/HEAD/405, security.txt, host allowlist, SPA + assets +
ETag/304, auth status/login (wrong, malformed, ok)/me/logout, 401 gates,
CSRF rejection, appearance read/write/422, chat settings, session
create/list/get/rename/usage/search, notifications, push key,
approval-rules, capabilities, agents, folders, terminals list,
native-models, operator memory CRUD/audit/undo/paid-consents, room
create/list/get/timeline/tasks/approvals/checkpoints/digest/changes,
analytics (empty), security overview + audit verify, keys (empty),
config/env (seeded), local models config/installed, harness list/install
state, system backups, git repos/status-error, chat WebSocket
unauthenticated close (1008) and ping/pong.

Deliberately not golden yet, because they read host or live state that a
seed dir cannot pin today. Add them when the relevant phase makes them
seedable, do not record live values:

- `/api/overview`, `/api/system/status|diagnostics|doctor|updates|update`,
  `/api/live`, `/api/live/errors`, `/api/logs`: host metrics, process and
  log state.
- `/api/config`, `/api/models/providers`, `/api/models/catalogue`,
  `/api/chat/atlas/brain|status`: provider selection is read from
  `data/proxy_data/runtime_provider.json` under the repo root
  (`dashboard/api/services/config_service.py`), ignoring `ATLAS_DATA_DIR`,
  so recording them would capture the live selection. Catalogue also
  depends on proxy reachability.
- `/api/chat/commands`: scans the repo skills tree; pin once a fixture
  skills dir can be injected.
- `/api/models/local/hardware|catalogue`: host hardware / large versioned
  catalogue; bench/shape tests belong with Phase 2.
- Mutating system/keys/config/harness-install/local-model/terminal/voice
  routes and agent message send: side effects beyond the seed dir or a
  real agent process. Phase 3/4/5 add frame-sequence and Playwright QA
  for those per `../PLAN.md`.

## Masking

`$MASKED` csrf/token/public-key/etag/request-id values (presence and
cookie attributes are still pinned), `$ID` generated ids, `$TIME` epoch
and ISO timestamps, `$SEED`/`$REPO`/`$TMP` paths, `$OS_USER` for the OS
username in folder/git payloads. Headers kept are the contract set
(content-type, cache-control, CSP and security headers, server, vary,
allow/location/retry-after, set-cookie names+attributes); transport noise
(date, content-length, content-encoding) is dropped. Requests send
`accept-encoding: identity` so gzip never enters the contract.
