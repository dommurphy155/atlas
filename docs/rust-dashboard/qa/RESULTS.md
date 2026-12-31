# Lane E QA results, 2026-12-31 (39c2200)

Worktree `/root/atlas-rust-lane-qa`, branch `lane/rust-qa`, based on
`39c2200` (feat/rust-dashboard-daemon). Main/live untouched: Rust daemon
on alternate loopback port 18131, fresh seeded temp data dir, synthetic
admin, dead proxy port, exact artefacts built in the worktree:

- `dashboard/web/dist` via `npm run build`, index sha256 `bf62508d…`
- `rust/target/release/atlas-dashboard` via
  `cargo build --release -p atlas-dashboard`, sha256 `c02deae2…`
  (identical hash to the feat checkout's binary: reproducible)

## Playwright soak: 44 passed, 0 failed

`soak.py --soak-seconds 180 --bench`, system Chrome, iPad 1180x820,
iPad portrait 820x1180, phone 390x844. UI login all three; iPad tour
Overview/Chat/Models/Appearance/Live Requests/Docs; phone Chat,
Status/Overview, Admin sheet to Models; portrait Overview/Chat.
Every page: renders, no "Invalid Date", no horizontal overflow.
No pageerrors, no 5xx, healthy after soak. 18 screenshots + contact
sheet captured (workspace `atlas-qa/rust-lane-e-39c2200/`).

Soak loop: 12 cycles of iPad Chat/Overview/Models + phone reload over
180s, zero errors, no wedge. Earlier 240s run: 38/40 with the 2 fails
being harness nav selectors (collapsed sidebar groups), since fixed;
same zero pageerrors/5xx.

Failed requests, explained: 401 appearance/auth-me pre-login (expected,
6), 429 models/providers + models/local/installed (13). The 429 is
parity-correct: Python rate-limits models routes per IP
(`dashboard/api/routers/models.py`, 60/min) and three devices plus the
bench share one loopback IP. Bench saw the same: 10/60 429 on
`/api/models/providers`, all other routes 60/60 200.

## Bench: contention-dominated, not cutover numbers

Load average never went quiet: 6.1 at start, 8.2 during bench, 5.4 at
end on 6 vCPUs (parallel lanes compiling; peak load 33 earlier).
Per `../PHASE7-BENCH-ROLLBACK.md` these prove harness/direction only.
Quiet rerun (load < 1, back-to-back vs Python, same dist/seed) still
required before cutover. n=60 + 10 warmup, concurrency 10x20:

| Route | p50 | p95 | conc req/s |
| --- | ---: | ---: | ---: |
| `GET /api/health` | 0.48ms | 4.28ms | 628 |
| `GET /api/auth/status` | 4.66ms | 54.9ms | 231 |
| `GET /` (exact dist index) | 1.05ms | 52.7ms | 681 |
| `GET /api/overview` (auth) | 11.2ms | 99.6ms | 40 |
| `GET /api/chat/sessions` (auth) | 10.2ms | 33.8ms | 111 |
| `GET /api/models/providers` (auth) | 4.16ms | 10.2ms | 236 |

## Findings

1. **Warmed RSS is not the 6-9MB headline.** 8.4MB at boot, 50MB after
   the page tour + bench, 65.8MB at soak end, stepping up at cycle 4
   (56.9MB) and cycle 8 (65.8MB) then flat. The 240s run reached
   80MB, also plateauing. That is Python-baseline territory
   (~77-95MB warmed), so the RAM win needs explaining before cutover:
   likely overview/models catalogue caches. Plateau suggests cache
   fill, not a leak, but a longer soak must confirm no trend.
2. **Seeded isolation leak (known, contract-deferred):** Overview and
   Models display the live provider/model selection even with the
   seeded dead proxy, because selection is read from the repo runtime
   file. Read-only, already listed in `../contract/README.md`
   deferred routes; screenshots therefore show the live model name.
3. Nav timings under load (click to settled, includes fixed waits):
   2.2-4.9s, Live Requests slowest. Not a latency claim.

## Not covered

Real agent send/stream, approvals, room dispatch, operator voice/call,
terminal PTY, push, real iPad Safari/PWA, quiet-box bench, long soak
(30min+) for RSS trend. Cutover still gated on those plus Dominic.
