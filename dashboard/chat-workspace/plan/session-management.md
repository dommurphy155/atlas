# Session Management

## Model

A _chat session_ = one conversation with one agent. Backed by:

- A SQLite row (`chat_session`) — durable, survives dashboard restart.
- An in-memory `AgentSession` — the live process + ring buffer.

## Lifecycle

```
create ─► active ─┬─► awaiting_input ─► active …   (each turn)
                  ├─► done        (turn finished, process exited 0)
                  ├─► failed      (non-zero exit / parse error)
                  └─► disconnected(process died / dashboard restarted)
```

### Create

1. REST `POST /api/chat/sessions {agent, model?, cwd?}`.
2. `chat_service.create()` inserts the row, pre-resolves the agent binary via
   the harness adapter (`detect()`), stores `title` default `"<Display> session"`.
3. Session is idle until the first message (no process spawned yet) — agents
   are invoked per-turn in headless mode, so there is no long-lived daemon to
   start. (Terminals ARE long-lived; see terminal-management.md.)

### Send message

1. REST `POST /api/chat/sessions/{id}/message {content}`.
2. `chat_service.send()` appends the user `chat_message`, spawns the agent
   headless for this turn:
   - Claude: `claude -p <content> --output-format stream-json --verbose
[--resume <ref>]`
   - Codex: `codex exec <content> --json --skip-git-repo-check [resume <ref>]`
   - Hermes: `hermes -z <content> [--resume <ref>]`
3. Streams stdout lines → `event_hub` → client. On terminal event/exit,
   status → done/failed, assistant message stored, notification emitted.
4. Captures resume handle (`session_id` from Claude/Codex output) into
   `agent_ref` for the next turn.

### Resume

- Supported: Claude (`--resume <id>`), Codex (`exec resume <id>`),
  Hermes (`--resume SESSION`).
- If `agent_ref` is absent (older run / unsupported), a new turn starts fresh
  and we note it in the session detail. **Documented limitation.**

### Rename / Delete

- `PATCH` updates `title`.
- `DELETE` removes the row + messages; no live process to kill for per-turn
  agents (terminals handled separately).

## Persistence & restart

- Rows in SQLite; messages persisted as they complete.
- On dashboard restart, in-memory sessions are gone. `chat_service.load()`
  reconstructs session _metadata_ from the DB and marks them
  `disconnected` until the next turn (which resumes via `agent_ref`).
- Ring buffers (recent transcript) are persisted opportunistically: the last
  assistant message is in `chat_message`, so reconnecting clients see history
  from the DB, not just memory.

## Concurrency

- Independent `AgentSession` per id; no shared mutable state except the DB
  (guarded by `db.write_lock()`).
- A global concurrency cap (`chat_max_active`, default e.g. 8) prevents
  resource exhaustion; creating beyond it is rejected with a clear error.

## Status ↔ notification mapping

| Transition       | Notification                  |
| ---------------- | ----------------------------- |
| → done           | "Session completed"           |
| → failed         | "Session error"               |
| → awaiting_input | "Session ready / needs input" |
| terminal exit    | "Terminal exited"             |
| disconnected     | "Session disconnected"        |

## Data (reuses db.py)

Uses the tables in `architecture.md`. All created via `IF NOT EXISTS` in a
`_ensure_chat_tables()` helper called from `db.init_db()` — does not alter
existing schema or break current installs.
