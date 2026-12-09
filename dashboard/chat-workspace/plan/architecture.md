> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Architecture

## Overview

```
┌──────────────────────────── Browser (React) ────────────────────────────┐
│  Chat workspace:  AgentPicker · SessionSidebar · TabBar · Conversation    │
│                   · TerminalPane · NotificationCentre                     │
│  Transport:       REST (/api/chat/*)  +  WebSocket (/api/chat/ws)          │
└───────────────▲───────────────────────────────────────▲──────────────────┘
                │ REST (session/agent CRUD)             │ WS (live output/events)
┌───────────────┴───────────────────────────────────────┴──────────────────┐
│                        dashboard/api  (FastAPI, single uvicorn proc)        │
│  routers/chat.py ──┬── services/chat_service.py   (agent sessions)         │
│                    ├── services/terminal_service.py (PTY terminals)        │
│                    └── services/event_hub.py       (WS fan-out + notifs)   │
│  Reuses: deps.require_session/csrf/reauth, db.connect, harness_service      │
└───────────────▲───────────────────────────────────────▲──────────────────┘
                │ subprocess (headless agent)           │ pty.fork (shell)
        ┌───────┴────────┐                     ┌────────┴─────────┐
        │ claude / codex │                     │ user shell (bash/ │
        │ / hermes       │                     │ zsh/pwsh)         │
        └────────────────┘                     └───────────────────┘
```

## Components

### 1. `routers/chat.py`

REST + WS endpoints. All REST go through `require_session` +
`require_csrf`; destructive (delete session, kill terminal) also call
`require_reauth`. WS handshake validates the session cookie manually (browsers
send cookies on WS upgrade; we re-check `require_session` using the request).

Endpoints:

- `GET  /api/chat/agents` — agent list + installed/configured (from
  `harness_service.overview()`).
- `GET  /api/chat/sessions?agent=` — sessions.
- `POST /api/chat/sessions` — create (+spawn agent) `{agent, model?, cwd?}`.
- `POST /api/chat/sessions/{id}/message` — send prompt.
- `PATCH /api/chat/sessions/{id}` — rename.
- `DELETE /api/chat/sessions/{id}` — delete (kill process).
- `POST /api/chat/terminals` — new PTY terminal `{cwd?, shell?}`.
- `DELETE /api/chat/terminals/{id}` — kill.
- `GET  /api/chat/notifications` · `POST /api/chat/notifications/read`.
- `WS   /api/chat/ws` — multiplexed event stream (see realtime-events.md).

### 2. `services/chat_service.py` — agent session manager

- Registry of `AgentSession` objects keyed by id.
- Each session spawns the agent in **headless/stream mode** (see
  agent-integrations.md) via `asyncio.create_subprocess_exec`, pumps stdout
  line-by-line into the event hub, tracks status.
- Persistence: session rows in SQLite (`chat_session` table); process state is
  in-memory and reconstructed on dashboard restart (see session-management.md).
- **Pattern reuse:** mirrors `harness_service` (thread/subprocess + captured
  output as data) but async and streaming.

### 3. `services/terminal_service.py` — PTY manager

- `Terminal` object wraps a real PTY (POSIX `pty.openpty`; Windows ConPTY via
  a small helper). Spawns `$SHELL`/`bash`/`pwsh` with the selected cwd.
- Async reader task → ring buffer + event hub broadcast.
- Write path queues input to the PTY fd.
- Resize via `TIOCSWINSZ` (POSIX) / ConPTY resize (Windows) through the
  `Platform` abstraction.
- Isolation: one fd pair per terminal; cleanup on delete/disconnect-reap.

### 4. `services/event_hub.py` — realtime fan-out

- In-process pub/sub. Every event is `{type, session_id|terminal_id, payload,
ts}`.
- WS clients subscribe; hub broadcasts. Backpressure: per-client bounded queue;
  slow client → dropped frames with a `resync` marker (client can re-fetch a
  buffer snapshot over REST).
- Ring buffer per session/terminal (last N KB) so a reconnecting client gets
  recent output, not just new.

### 5. Notifications

- Derived in `event_hub` from session status transitions
  (`active→done|failed|awaiting_input`) and terminal exit.
- Persisted to a `notification` table; push as `{type:"notification"}`.
- Actionable payload includes `agent` + `session_id` for deep-linking.

## Data model (SQLite, additive tables only)

```sql
chat_session(id TEXT PK, agent TEXT, title TEXT, model TEXT, cwd TEXT,
             status TEXT, created_at INT, updated_at INT,
             agent_ref TEXT)          -- resume handle if the agent supports it
chat_message(id TEXT PK, session_id TEXT, role TEXT, content TEXT, ts INT)
notification(id TEXT PK, kind TEXT, agent TEXT, session_id TEXT,
             title TEXT, body TEXT, ts INT, read INT DEFAULT 0)
```

Tables created lazily in `db.init_db()` guarded by `IF NOT EXISTS` — does not
touch existing tables.

## Why this architecture

- **One process, no new service.** Runs in the existing `dashboard.api.main`
  uvicorn app. WS + async subprocesses fit FastAPI/uvicorn directly.
- **Streaming over WS, CRUD over REST.** Keeps auth/CSRF on REST (easy,
  idiomatic) and streaming on WS (efficient).
- **Reuses harness adapters for install/config**, adds execution only —
  matches the codebase's established layering.
- **Platform abstraction** isolates ConPTY vs pty.fork.

## Alternatives considered & rejected

| Option                                          | Verdict                                                                                                |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| SSE instead of WS                               | SSE is one-way; terminals need bidirectional input → WS.                                               |
| Separate microservice for terminals             | New deploy/service = complexity; single process is enough for a local admin dashboard.                 |
| Reuse `harness_service.start_install` threading | It's single-flight and print-capturing; unsuitable for many concurrent streaming sessions.             |
| xterm.js in a `<pre>` fake                      | Rejected — requirement mandates real PTY. Real PTY + xterm.js front-end emulator (client render only). |
