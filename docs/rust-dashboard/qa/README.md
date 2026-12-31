# Lane E QA: Playwright soak + quiet bench (Rust dashboard)

Prep only. No merge, no cutover, live Python/main untouched. Everything
runs against a fresh seeded temp data dir on an alternate loopback port;
`soak.py` refuses ports 8080/8788.

## What soak.py does

1. Seeds via `../contract/harness.py` (synthetic admin, HOME/XDG/data
   pinned in the seed dir, `ATLAS_PROXY_URL` dead port, no harness
   binaries on PATH), then launches the Rust binary serving the exact
   built `dashboard/web/dist` from the commit under test.
2. Playwright + system Chrome, three contexts: iPad 1180x820,
   iPad portrait 820x1180, phone 390x844 (touch, mobile). UI login,
   page tour (Overview, Chat, Models, Appearance, Live Requests, Docs
   on iPad; Chat + Admin sheet to Overview/Models on phone),
   screenshot per page, checks: renders, no "Invalid Date", no
   horizontal overflow, no pageerrors, no 5xx (4xx recorded only).
3. Optional `--bench`: read-only `../bench.py` with an authenticated
   cookie passed by env (never printed/recorded) over health,
   auth/status, `/`, overview, chat sessions, models/providers,
   n=60 + 10 warmup, concurrency 10x20, server RSS sampled.
4. Soak loop for `--soak-seconds`: cycle iPad Chat/Overview/Models,
   reload phone, sample server RSS + load average each cycle, fail on
   wedge/death, final health check.
5. Writes `report.json`, `bench.json`, screenshots and
   `contact-sheet.html` to `--out`; kills the server, deletes the seed.

## Run

```sh
# build exact artefacts from the commit under test first
(cd dashboard/web && npm run build)
(cd rust && cargo build --release -p atlas-dashboard)

.venv/bin/python docs/rust-dashboard/qa/soak.py \
    --rust-bin rust/target/release/atlas-dashboard \
    --dist dashboard/web/dist \
    --out /tmp/atlas-qa-rust --soak-seconds 240 --bench
```

## Quiet bench methodology (cutover numbers)

Absolute latencies only count on a quiet box: load average under 1 on
this 6 vCPU VPS, no parallel cargo lanes, back-to-back Rust vs Python
on the same seed shape and same dist, `bench.py` same flags both sides,
authenticated routes included, three runs, report median run. Any run
taken under load is labelled contention-dominated in RESULTS.md and
proves harness/direction only, per `../PHASE7-BENCH-ROLLBACK.md`.

Not covered here (still cutover gates): real agent message send/stream,
approvals, room dispatch, operator voice call, terminal PTY, push,
real iPad Safari/PWA. Seeded proxy is dead by design, so provider/model
pages show the unreachable shape.
