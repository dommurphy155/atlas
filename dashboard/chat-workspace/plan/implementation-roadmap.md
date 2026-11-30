# Implementation Roadmap

Phases follow real dependencies. Each phase lists work, files touched,
dependencies, risks and definition-of-done. Highest-risk items first.

## Phase 0 — Scaffolding (low risk)

- Create `dashboard/api/services/chat/` package, `routers/chat.py`, register
  router in `main.py`, add `_ensure_chat_tables()` to `db.init_db()`.
- **Files:** `main.py` (router import only), `db.py` (additive), new files.
- **Done:** dashboard boots unchanged; empty `/api/chat/agents` returns agent
  list from `harness_service`. Existing tests pass.

## Phase 1 — Event hub + WS (medium risk)

- `event_hub.py`, `WS /api/chat/ws` with session+origin auth, subscribe,
  ping, bounded queues, ring buffers.
- **Done:** unit tests for fan-out/overflow/resync; TestClient WS echo.

## Phase 2 — Agent sessions (HIGH risk)

- `chat_service.py`: create/send/rename/delete, subprocess launch per turn,
  streaming parse (Claude/Codex/Hermes parsers + plain-text fallback),
  status transitions, resume handles, persistence.
- **Files:** new service + parsers; `db` tables.
- **Done:** fake-agent unit tests; one real end-to-end per agent on Linux.

## Phase 3 — Terminals (HIGH risk: PTY cross-platform)

- `platform.py` (PosixPty + WindowsPty), `terminal_service.py`, WS terminal
  frames, resize, kill, reap.
- **Done:** POSIX PTY unit round-trip; Windows mock; terminals survive tab
  switch.

## Phase 4 — Notifications (low risk)

- Generate on transitions, persist, push via WS, read/mark-all.
- **Done:** unit + integration; deep-link payload present.

## Phase 5 — Frontend workspace (medium risk)

- `pages/chat/*` components, `useChatSocket`, add NAV entry + App branch, CSS
  from tokens. xterm.js for terminals.
- **Done:** builds clean; manual QA of layout/responsive/a11y.

## Phase 6 — Configuration + security hardening (medium)

- Settings table + API; re-auth gate on terminals/delete; env allow-list for
  children.
- **Done:** auth/CSRF/re-auth tests; settings clamp tests.

## Phase 7 — Cross-platform validation (medium)

- CI Linux; document macOS/Windows; platform unit tests.
- **Done:** documented findings; honest Windows status.

## Phase 8 — Polish & release (low)

- Empty/error/loading states, keyboard shortcuts, a11y pass, docs update,
  version bump.

## Dependencies

1→0; 2→0,1; 3→0,1; 4→2; 5→1,2,3; 6→2,3; 7→3,5; 8→all.

## Breaking-change policy

Additive only. Router registered alongside existing ones; DB tables created
`IF NOT EXISTS`; new NAV entry; no changes to existing endpoints/pages.

## Acceptance checklist

- [ ] Claude/Codex/Hermes sessions stream real replies via Atlas (Linux).
- [ ] 3 agent tabs + 2 terminals concurrent, isolated, surv tab switch.
- [ ] Dashboard restart: sessions persist; terminals reaped.
- [ ] Notifications fire + deep-link.
- [ ] Auth/CSRF/re-auth enforced on every endpoint.
- [ ] 179 existing tests pass + new Chat tests pass.
- [ ] Frontend builds with no TS errors.
- [ ] Windows/macOS status documented honestly (no false claims).
