# Phase 7: Bench, rollback drill, parity checklist (prep)

Status: prep only. No merge, no cutover, no service switch, live Python
untouched. Everything below ran against temp data on alternate port
18123 or read-only. Cutover still needs the full parity suite green,
a quiet-box bench, soak, screenshots, and Dominic's explicit say-so
(`PLAN.md` Phase 7, `SPEC.md` cutover section).

## bench.py

`docs/rust-dashboard/bench.py`, stdlib only, two subcommands.

Bench (read-only GETs, body discarded, never recorded):

```sh
.venv/bin/python docs/rust-dashboard/bench.py bench \
    --base-url http://127.0.0.1:18123 --pid <server-pid> \
    --n 100 --warmup 10 --concurrency 10 --concurrency-n 30
.venv/bin/python docs/rust-dashboard/bench.py bench \
    --base-url http://127.0.0.1:18123 --json \
    --route /api/health --route /api/auth/status --route /
```

- Per route: p50/p95/p99/mean/min/max ms, status counts, body byte sizes,
  error count. Persistent connection, `Accept-Encoding: br, gzip`.
- `--pid` samples RSS/PSS/threads from `/proc` before and after.
- `--concurrency N` adds the 10-client shape from `BASELINE.md`, each
  client its own connection, reporting req/s and per-client p50.
- Authenticated routes: `--cookie-env ATLAS_BENCH_COOKIE` reads the
  Cookie header from that env var. The value is never printed. Get it
  from a logged-in session against the instance under test, never paste
  it into docs or logs.
- Safety: benching port 8080 or 8788 refuses without
  `--i-know-this-is-live`. There is no write mode at all.

Rollback drill (temp only, see below):

```sh
.venv/bin/python docs/rust-dashboard/bench.py rollback-drill --dry-run
.venv/bin/python docs/rust-dashboard/bench.py rollback-drill \
    --root /tmp/atlas-rollback-drill --port 18123 \
    --rust-bin rust/target/release/atlas-dashboard
```

## Smoke bench run, 2026-12-31 (not cutover numbers)

Same temp data dir, same synthetic dist, alternate port 18123, Rust
binary `rust/target/release/atlas-dashboard` built 12:25 UTC (before the
phase 2-5 lanes' in-progress edits, so not the final daemon), then Python
from the branch tree. n=50 per route after 10 warmup, concurrency
10 clients x 20. **Load average was 12-13 on 6 vCPUs** (parallel lanes
compiling), so absolute latencies are contention-dominated for both
sides. This run proves the harness and the direction, nothing more.
The cutover bench must rerun back-to-back on a quiet box (load under 1)
or isolated instances, per `BASELINE.md`.

| Route | Rust p50 | Rust p95 | Python p50 | Python p95 |
| --- | ---: | ---: | ---: | ---: |
| `GET /api/health` | 0.28ms | 0.51ms | 6.58ms | 68.1ms |
| `GET /api/auth/status` | 5.44ms | 32.4ms | 20.8ms | 117.9ms |
| `GET /` (synthetic index) | 0.47ms | 4.90ms | 16.4ms | 154.4ms |

Concurrency 10x20 req/s: health Rust 86.8 vs Python 31.8, auth status
71.8 vs 31.3, index 490 vs 14.1. Zero errors both sides, all 200s.
RSS before to after: Rust 5,776 to 8,956 KiB (PSS 3,685 to 6,594),
Python 76,952 to 84,108 KiB (PSS 59,875 to 67,105). That matches the
drill RSS below and the `BASELINE.md` live Python figure of about
95-103MiB warmed with real data.

Parity flag from this run: wire body sizes differ (health 43B Rust vs
68B Python, auth status 64B vs 81B, index 64B vs 85B with
`Accept-Encoding: br, gzip`). Some of that is compression choice, some
may be body shape. The contract harness, not this bench, is the judge:
it pins status, contract headers and masked body with identity encoding.
Do not hand-wave size diffs at cutover; explain each one.

## Rollback drill: Rust to Python to Rust, same data dir

The drill in `bench.py` is the executable version. It refuses live ports
(8080/8788), refuses any root outside `/tmp`, refuses a non-empty root,
pins every path inside the root exactly like `contract/harness.py`
`seed_env` (HOME, XDG, `ATLAS_DATA_DIR`, `DASHBOARD_DATA_DIR`,
`ATLAS_ENV_FILE`, `DASHBOARD_WEB_DIST`), points `ATLAS_PROXY_URL` at a
dead port, and puts `DASHBOARD_PORT` in the seed `.env` because
`dashboard/api/config.py` reads the env file before the process env.
Sequence: start Rust, health check, write a marker file in the data dir,
stop; start Python on the same dir/port, health check, stop; start Rust
again, health check, stop. After each leg: marker still present, SQLite
`integrity_check` ok, table list recorded, RSS sampled.

Run 2026-12-31, root `/tmp/atlas-rollback-drill-p67`, port 18123: PASS.

| Leg | Health | RSS KiB | DB bytes | Tables | Integrity |
| --- | --- | ---: | ---: | ---: | --- |
| Rust 1 | 200 | 6,252 | 114,688 | 15 | ok |
| Python | 200 | 77,092 | 401,408 | 37 | ok |
| Rust 2 | 200 | 6,456 | 401,408 | 37 | ok |

Findings, honestly scoped:

- Same-dir handover works at health/DB level in both directions. Python
  opens the Rust-created DB, Rust reopens the Python-expanded DB.
- Rust-first creates only 15 tables; Python adds the rest (operator,
  room, push, chat meta and more) and grows the DB to 401,408 bytes.
  Until phases 2-5 land their schema, a Rust-first boot is not schema
  parity, and rollback safety currently leans on Python creating what
  Rust has not. Additive-only schema remains the rule from `SPEC.md`:
  no migration may break Python taking over the same dir.
- This drill does not prove auth/session continuity, chat data
  round-trip, audit chain validity, or WebSocket behaviour across a
  swap. Those need seeded cases from the contract harness run against
  each leg, plus a real session created under one implementation and
  read under the other. Add that before cutover; do not claim it now.

### Real cutover/rollback procedure (for later, Dominic-gated)

Not executed here, not authorised by this document. Shape only:

1. Preconditions: parity checklist below green, quiet-box bench
   published, soak done, screenshots reviewed, Dominic says go.
2. Back up the live data dir and `.env` (timestamped copy), record the
   running Python pid, RSS, and health response.
3. Stop the Python dashboard service only (proxy stays up), start the
   Rust binary with the same env/data dir/port 8080, health check
   loopback, then public tunnel check, then Dominic on iPad.
4. Rollback is the reverse service switch on the same data dir, no DB
   restore, unless integrity or contract checks fail, in which case
   restore the backup and say so plainly. Sessions created under Rust
   must remain valid under Python or users get logged out; verify in
   the drill extension above before relying on this.
5. Python code stays in tree through a dogfood period. Retire only
   after no rollback, per `SPEC.md`.

## Parity checklist vs contract harness

Gate source: `docs/rust-dashboard/contract/` (`harness.py`, `cases.json`,
`golden.json`, `routes.json` with 166 routes, `routes.md`). Nothing is
parity-proven by this document; this is the checklist to clear.

- [ ] `harness.py check --base-url http://127.0.0.1:<alt-port>
      --server-seed-dir <fresh-seed>` green against Rust, every case,
      no diffs beyond documented volatile masking.
- [ ] Route inventory diff: Rust route table vs `routes.json` 166
      routes, method by method, including HEAD/405 and SPA fallback.
- [ ] Deferred routes from contract README covered once seedable:
      overview, system status/diagnostics/doctor/updates, live/logs,
      config/models providers/catalogue, brain/status, commands, local
      hardware/catalogue. No live values recorded as golden.
- [ ] Auth: login/logout/me/status/setup, lockout timing, session IP
      pin, CSRF rejection and healing, cookie attributes, step-up.
- [ ] Headers: ETag/304, SWR cache-control, security headers, host
      allowlist, compression choice per route (explain bench size diffs).
- [ ] Chat runtime: session CRUD, queue while busy, stop, rename,
      folders, attachments, agent spawn/resume per harness, approvals
      and remembered rules, push on finish/fail/approval.
- [ ] WebSocket frames: seq, dedupe, gap resync, busy/thinking/tool/
      reply/terminal, queued count, unauthenticated close 1008,
      ping/pong. Frame-sequence tests, not just golden HTTP.
- [ ] Operator/voice: brain routing, tool tiers, approval cards in
      chat and call, delegation watcher exactly-once, memory CRUD,
      STT/TTS endpoints, wake/call support.
- [ ] Room/terminal/system: room orchestration and checkpoints, PTY
      resize, backups, diagnostics, doctor, update, harness install,
      local model jobs, keys and security write paths, audit hash chain
      (legacy unkeyed plus sealed segment verify under both).
- [ ] Web tests unchanged against Rust; Playwright contact sheets
      chat/call/PiP/approvals/models/overview/terminal/room at iPad and
      phone sizes, exact current build.
- [ ] Bench: quiet-box back-to-back Rust vs Python with `bench.py`,
      same dist and data, authenticated read APIs included, switching
      and Chat-open timings, RAM idle and under long stream.
- [ ] Soak: long stream, queue, approvals, room, call, terminal, no
      busy-state wedge, no RSS growth trend.
- [ ] Rollback drill extended: seeded session/data created under Rust
      read under Python and vice versa, audit verify both ways.
- [ ] Dominic dogfood on real iPad: caret, wake, call, ambient
      thinking, PWA push closed-app.
- [ ] Explicit Dominic go for merge and for service switch, separately.

## Open blockers at prep time

- Phases 2-5 still in progress in parallel lanes; the benched Rust
  binary predates their edits. Re-bench the final binary.
- Box contention (load 12+) invalidates absolute latency claims.
- Schema gap: Rust-first DB has 15 of 37 tables.
- No authenticated-route bench yet (needs a seeded session cookie via
  `--cookie-env` against the temp instance).
- No soak, no Playwright, no iPad confirmation in this phase prep.
