> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Testing Strategy

Follow the repo's existing convention: pytest, files in `tests/`, importing
repo modules via `sys.path.insert`. 179 tests currently pass; Chat adds more
without touching them.

## Unit (backend)

- `chat_service`: session create/send/status transitions with a **fake agent
  subprocess** (feed canned stdout lines, assert parsed events + status).
- `event_hub`: publish/subscribe fan-out, bounded queue overflow → `resync`,
  ring-buffer snapshot on subscribe.
- `terminal_service`: spawn/read/write/resize/kill against a **real POSIX
  PTY** (Linux CI) using `/bin/sh -c 'echo hi'`; assert bytes round-trip and
  exit propagates.
- `platform`: `get_platform()` selection; `PosixPty` interface; `WindowsPty`
  with a mocked ConPTY object (guard: skip if pywinpty absent).
- Parsers: Claude `stream-json` sample lines → normalised events; Codex JSONL;
  Hermes plain text.
- Notification generation from status transitions.

## Integration (backend)

- Use FastAPI `TestClient` (already a dependency path) to exercise
  `/api/chat/*` with an authenticated session: create session, post message
  (fake agent), assert 200 + DB rows + events.
- Auth: unauthenticated → 401; missing CSRF → 403; terminal without re-auth →
  rejected when `terminal_require_reauth`.
- WS: `TestClient.websocket_connect` → send subscribe → receive snapshot.

## Frontend

- No test runner today; add `vitest` + minimal RTL only if it doesn't bloat the
  bundle (dev-only). At minimum: component render smoke tests for AgentPicker,
  TabBar, SessionSidebar, Conversation (mock fetch). If adding a test runner is
  too heavy, document manual QA checklist instead — **do not fake coverage.**

## End-to-end (manual/scripted, Linux)

1. Start dashboard, log in, open Chat.
2. Start Claude session, send prompt, see streamed reply (real agent, routed
   via Atlas). Repeat Codex, Hermes.
3. Open 3 agent tabs + 2 terminals; interleave input; verify isolation.
4. Restart dashboard; verify sessions list persists, statuses show
   disconnected, terminals gone.
5. Trigger a completion notification; click → deep-links.

## Cross-platform

- Linux: full suite (native).
- macOS: PosixPty shared with Linux → unit-tested; document manual launchd/PTY
  verification.
- Windows: `WindowsPty` unit-tested with mocks; **mark as requires-hardware**
  in open-questions. Do not claim verified without a Windows box.

## Definition of "tested"

- All new backend units pass on Linux.
- Integration tests pass via TestClient.
- The 179 existing tests still pass (no regressions).
- Frontend builds (`bun run build`) with no TS errors.
- Manual e2e on Linux recorded in the roadmap acceptance checklist.
