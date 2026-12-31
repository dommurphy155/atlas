# Atlas Rust Dashboard Daemon: Specification

Status: spec first, no rewrite code yet. Branch: `feat/rust-dashboard-daemon`.
Base: main `a881e35` (live, verified 2026-12-31).

## Why

Dominic wants the full big bang rewrite of the dashboard backend in Rust,
built complete on this branch and swapped in only when parity passes.
Every millisecond counts and they add up.

Measured today:
- Dashboard Python: 38,924 lines, 166 HTTP/WebSocket routes.
- Frontend: 44,287 lines React/TypeScript, Chat chunk 218KB (60KB brotli).
- Rust already live: 12,539 lines (voice sidecar, proxy SSE, CLI helper, TUI),
  flags removed, Python fallback only on failure.
- Agent switching cold 400-960ms down to 25-57ms after cache/lazy/Rust scan.
- Expected daemon gain: 5-50ms per API call, switching shave 10-30ms,
  dashboard RAM roughly 170MB down to 30-60MB, steadier under load.

## Goals

1. One Rust daemon serving the whole dashboard: static PWA, API, WebSockets,
   terminal PTYs, agent process spawning, operator, voice endpoints, push.
2. Byte-level contract parity: same routes, JSON shapes, status codes,
   headers (ETag/SWR cache), cookies, CSRF behaviour, WebSocket frame types
   and sequencing, error strings the UI depends on.
3. Same SQLite database and schema. No migration that breaks rollback:
   Python dashboard must be able to take over again on the same data dir.
4. Same config/env surface (`DASHBOARD_*`, data dir, ports, allowed hosts,
   public TLS flag) so systemd units, tunnel and onboarding keep working.
5. Faster and lighter: p50 API latency and RAM measured against Python
   before cutover, published in the branch notes.
6. Python fallback stays available during cutover (service switch), then
   Python dashboard code is retired only after a dogfood period.

## Non-goals

- No React rewrite (see frontend section).
- No proxy rewrite in this branch. Proxy stays Python with Rust SSE shadow.
- No onboarding/analytics rewrite. Separate front door stays separate.
- No new features, no UI redesign, no provider changes.
- No paid services, signups, domain or paywall work.

## Scope inventory (parity checklist)

Routers to port, from `dashboard/api/routers/`:
analytics, appearance, auth, chat (sessions, folders, discovery, attachments,
terminals, ws, meta, atlas operator), config, git, harness, keys, models,
monitor, room, security, system. 166 routes total including static/assets,
health and SPA fallback.

Services to port, from `dashboard/api/services/`:
chat agents/spawning/approvals/approval rules/attachments/cache/discovery
(Claude, Codex, Hermes, OpenCode, Pi)/events/folders/Hermes ACP, atlas
operator brain/loop/store/tools/vault/voice/watcher, analytics, appearance,
security/audit chain, push notifications, local models, monitor/live/logs.

Hard parts, called out honestly:
- Agent process lifecycle: spawn, stdin/stdout framing per harness, resume,
  queue while busy, stop, orphan cleanup, approval relay. A parity miss here
  loses messages or wedges busy state. Highest risk.
- WebSocket sequencing: seq cursors, dedupe, gap resync, terminal status
  always clears busy, queued count reconciliation.
- Auth: session cookies, CSRF healing, lockout, host allowlist, step-up.
- Terminal PTYs and resize.
- Operator: brain routing, tool tiers, approval cards, delegation watcher,
  built-in memory, voice STT/TTS endpoints, wake/call support endpoints.
- Room: multi-agent orchestration, snapshot diff, checkpoints.
- Audit hash chain compatibility (legacy unkeyed segment plus sealed segment).

## Architecture

- New crate `rust/crates/atlas-dashboard` in the existing workspace.
- Async runtime and HTTP: evaluate stdlib-only (current Rust is zero
  dependency) against axum/tokio. Recommendation: axum + tokio + rusqlite
  + serde_json, vendored/pinned, because hand-rolling HTTP/WebSocket/TLS
  adjacent code is where parity and security bugs breed. Build must work
  offline after first fetch and self-heal like existing sidecars.
- SQLite: same file, WAL, same tables. Rust reads/writes existing schema;
  any new table is additive and Python ignores it.
- Static serving: same dist assets, brotli/gzip precompressed, ETag/304,
  service worker headers unchanged.
- Process model: single binary, systemd unit swap, same port 8080.
  Existing Rust sidecars (voice, CLI helper) keep their interfaces.
- Logging: same log tail format the dashboard Logs page parses.

## Frontend Rust evaluation

Dominic asked about frontend Rust too. Options:

1. Full React rewrite in Leptos/Yew/Dioxus WASM.
   - Cost: 44k lines UI rewritten, every screen, call, PiP, approvals,
     appearance system. Months of parity risk on iPad Safari.
   - Bundle: WASM framework plus app typically 500KB-1.5MB before brotli,
     against current Chat chunk 218KB / 60KB brotli. First load over the
     tunnel likely gets slower, not faster.
   - Runtime: DOM updates still cross the WASM/JS boundary. Chat rendering
     is DOM bound, not compute bound, so frame ms barely move.
   - Verdict: not worth it. High risk, negative bundle, no measured win.

2. WASM hot-path kernels inside the existing React app.
   Candidates, each measured before adoption:
   - Markdown/diff rendering for long transcripts.
   - Client search/filter over sessions and models.
   - Transcript/session list virtualisation maths (already content-visibility;
     measure first).
   - Voice VAD/FFT in browser (server sidecar already Rust; browser capture
     is the weak point on iOS, WASM does not fix mic contention).
   - JSON frame parsing for burst WebSocket frames.
   Rule: kernel ships only if it beats JS by 5ms+ on a realistic payload
   on iPad-class hardware and adds under 50KB brotli. Lazy load, JS fallback.

3. Keep React, keep squeezing: bundle split, prefetch, SWR, virtualisation.
   Already delivered large wins; continue opportunistically.

Recommendation: option 2 measured kernels plus option 3. No React rewrite.

## Parity and proof

- Golden contract tests: record Python responses for every route with seeded
  data, replay against Rust, diff status/headers/body (volatile fields masked).
- WebSocket frame sequence tests: busy, thinking, tool, reply, terminal,
  queue, approval, delegation watcher, room.
- Existing Python test suite expectations ported as Rust integration tests
  where they pin contracts; web tests (230) must pass unchanged against Rust.
- Playwright QA contact sheets: chat, call, PiP, approvals, models, overview,
  terminal, room, iPad and phone sizes.
- Load/latency bench: p50/p95 per route group, RAM idle and under stream,
  switching time, Chat tab open time. Publish numbers before cutover.
- Dogfood: Dominic on real iPad (caret, wake, call, ambient thinking).

## Cutover and rollback

1. Branch builds complete daemon, parity suite green, bench published.
2. Merge to main only on Dominic say-so. Python code remains in tree.
3. Service switch to Rust binary, health checks, public tunnel checks.
4. Rollback is one service switch back to Python on same data dir.
5. Retire Python dashboard only after dogfood period with no rollback.

## Risks

- Parity misses in agent lifecycle or WS sequencing (mitigated: golden tests,
  frame sequence tests, rollback).
- Dependency supply chain for crates (mitigated: pinned, vendored, minimal set).
- Build time on the VPS (mitigated: release build cached, self-healing script).
- Scope creep into proxy/onboarding/frontend rewrite (mitigated: non-goals).
