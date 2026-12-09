> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Requirements

## Functional

### F1 — Agent selection

- Chat page offers Claude Code, Codex, Hermes (discovered from
  `atlas/bin/harness/core.py:available_harnesses()` — not hardcoded), plus
  "Add Agent" affordance for future harnesses.
- Selecting an agent opens its workspace (session sidebar + conversation).

### F2 — Session management

- Create, list, switch, rename, delete sessions per agent.
- Status: `active`, `awaiting_input`, `done`, `failed`, `disconnected`.
- Resume where the underlying agent supports it (`claude --resume`,
  `codex resume`, `hermes` profile/session), otherwise start a fresh run and
  document the limitation.
- Persist sessions in SQLite (`db.py`) so they survive dashboard restarts.

### F3 — Workspace tabs (multi-agent, multi-terminal)

- Multiple open tabs across agents AND raw terminals simultaneously.
- Switching tabs preserves live process output (backend keeps PTYs alive
  independent of which tab the client views).
- New Tab creates a terminal; agent tabs created via session creation.

### F4 — Real terminals

- Genuine PTY per terminal tab (not simulated).
- Streaming stdin/stdout, resize (cols/rows), cwd selection, shell selection.
- Multiple concurrent terminals, each isolated.
- Persistence: reconnecting a client re-attaches to the live PTY buffer.

### F5 — Conversation interface

- Message list with user/agent turns, streaming output while the agent works,
  timestamps, status indicator ("Thinking…", "Active").
- Composer with agent selector, "open terminal", "switch agent", "view
  sessions", "check status" actions (per the reference image).

### F6 — Notifications

- Event types: session completed, needs input, errored, still-working,
  terminal exited, disconnected.
- Actionable: clicking navigates to the relevant agent + session.
- Unread badge count; "mark all read"; persisted.

### F7 — Configuration

- Default agent, per-agent defaults (model/cwd), terminal shell + cwd,
  notification prefs, concurrency limits, session retention.
- Stored in the dashboard settings store (DB), not `.env`.

## Non-functional

- **N1 Cross-platform:** Windows, macOS, Linux. PTY via platform abstraction.
- **N2 Security:** every chat/terminal endpoint requires session + CSRF;
  destructive ops require re-auth; terminals are RCE — heavily gated.
- **N3 Reliability:** a crashed session/terminal must not take down the
  dashboard; events reconnect automatically; orphaned processes reaped.
- **N4 Performance:** PTY output streamed with backpressure; no unbounded
  memory growth (ring buffers per session).
- **N5 Accessibility:** keyboard operable, focus management, ARIA for tabs and
  live regions for streaming output, respects `prefers-reduced-motion`.
- **N6 Backwards compatibility:** proxy and all existing dashboard pages
  unchanged.

## Acceptance criteria (top-level)

1. From the dashboard, open Chat → pick Claude Code → start a session → send a
   prompt → see streamed reply, routed through Atlas.
2. Same for Codex and Hermes (headless modes confirmed below).
3. Open 3 agent tabs + 2 terminal tabs simultaneously; each keeps state.
4. Kill the dashboard; restart; sessions/terminals restore or cleanly report
   "disconnected".
5. Notification fires on completion and deep-links to the session.
6. Works on Linux (verified here) and passes platform-abstraction unit tests
   for Windows/macOS code paths.
