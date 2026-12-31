# Atlas Rust Dashboard Daemon: Plan

Branch: `feat/rust-dashboard-daemon`. Spec: `SPEC.md` in this folder.
Rule: big bang build on branch, main stays live, swap only on parity plus
Dominic say-so. Checkpoint commit per phase. No code before this plan lands.

## Phase 0: Groundwork
- Crate skeleton `rust/crates/atlas-dashboard`, dependency decision pinned
  (axum/tokio/rusqlite/serde_json recommended), offline build proof on VPS.
- Golden contract harness: seed data, record Python route responses,
  replay/diff tooling.
- Bench harness: per-route p50/p95, RAM, switching, Chat open. Baseline Python.

## Phase 1: Core server
- HTTP server, static dist serving, brotli/gzip, ETag/304, SPA fallback,
  health, security headers, host allowlist.
- Config/env parity, data dir, logging format.
- Auth: sessions, cookies, CSRF healing, lockout, step-up, auth/me/status.

## Phase 2: Read APIs
- Sessions list/detail/usage, agents, models/providers/catalogue/local,
  overview, monitor/live/logs, analytics, appearance, config read,
  harness, git, folders/search, keys read, security/audit read.
- Cache headers identical to Python SWR/ETag behaviour.
- Golden tests green for this group, bench vs Python.

## Phase 3: Chat runtime (highest risk)
- Session create/send/queue/stop/delete/rename, folder swaps, attachments.
- Agent spawning per harness: Claude, Codex, Hermes, OpenCode, Pi, Atlas.
  Framing, resume, discovery, native session stores.
- WebSocket hub: seq, dedupe, gap resync, busy/thinking/tool/reply/terminal,
  approvals and remembered rules, push on finish/fail/approval.
- Frame sequence tests plus Playwright chat QA.

## Phase 4: Operator and voice
- Brain routing, tool tiers, approval cards in chat and call, delegation
  watcher, memory store, appearance/config writes with undo/audit.
- Voice endpoints: STT/TTS routing to existing Rust voice sidecar,
  call/wake support, spoken normalisation stays frontend.
- QA: call, PiP, approvals, delegation details contact sheets.

## Phase 5: Room, terminal, system
- Multi-Chat room orchestration, checkpoints, snapshot diff, digest.
- Terminal PTYs, resize, native keys.
- System: backups, diagnostics, doctor, update, harness install,
  local model jobs, keys write paths, security writes.
- Full golden suite, web tests unchanged, Playwright all pages.

## Phase 6: Frontend WASM kernels (measured only)
- Bench candidates: markdown/diff, client search, frame JSON parse.
- Ship only kernels beating JS by 5ms+ realistic payload, under 50KB brotli,
  lazy loaded with JS fallback. Skip the rest, publish numbers either way.

## Phase 7: Cutover readiness
- Full bench report Rust vs Python: latency, RAM, switching, Chat open.
- Soak test: long stream, queue, approvals, room, call, terminal.
- Rollback drill on the VPS: Rust to Python to Rust, same data dir.
- Report to Dominic with numbers and screenshots. Merge and service switch
  only on his explicit say-so.

## Estimates

Rough, single agent lane with parallel sub-lanes per phase:
Phase 0-1: 1 session. Phase 2: 1-2. Phase 3: 2-3 (hardest).
Phase 4: 1-2. Phase 5: 1-2. Phase 6: 0-1. Phase 7: 1.
Total roughly 7-12 working sessions. Parity surprises live in Phase 3.

## Standing rules

- Main untouched until merge approval. Live dashboard keeps running Python.
- Every phase: tests, bench where relevant, checkpoint commit, push branch.
- No feature additions. Contract parity only.
- Secrets never in code, logs, tests or docs.
