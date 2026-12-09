> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Session Management

## Model

A _chat session_ = one conversation with one agent. Backed by:

- A SQLite row (`chat_session`) — durable, survives a dashboard restart.
- An in-memory `Session` (`runtime.py`) — the live process, if the provider
  keeps one alive across turns.

## Lifecycle

```
create ─► idle ─► active ─┬─► done      (turn reported a terminal event)
                          ├─► failed    (non-zero exit, error, or no completion)
                          └─► active    (orphaned by a dead process → reconciled)
```

`reconcile_active()` runs at boot: any row still `active` from a previous
process is flipped to `failed`, because nothing is driving it any more. Without
this, a crashed turn left the row `active` forever and the composer stayed
permanently disabled.

## Turn admission

One turn at a time per session. `POST …/message` returns **409** if a turn is
already running for that session, so two sends can never interleave into one
stream and corrupt `agent_ref`.

## Create

1. `POST /api/chat/sessions {agent, model?, cwd?}`.
2. The row is inserted; status is `idle`. No process starts until the first
   message.
3. The cap (`chat_max_active`) counts **live turns**, not rows ever created —
   counting rows meant the limit was reached permanently once enough history
   accumulated.

## Send message

1. `POST /api/chat/sessions/{id}/message {content}`.
2. The user's message is persisted **verbatim** as the only user bubble, before
   the process starts, so the transcript and the UI cannot diverge on an early
   exit.
3. The turn runs as a tracked background task; output arrives over the
   WebSocket. The provider process is spawned per the adapter's `argv()`.
4. Each provider event is persisted to `chat_event` with a sequence number and
   published to the hub with the hub's own `seq`.
5. `finally` always writes a terminal status, persists any assistant text, and
   emits a notification. A turn cannot exit without one.

## Resume

- Claude Code: a **persistent** stream-json process; the same process serves
  the next turn. `--resume <id>` reattaches after a restart.
- Codex: `codex exec resume <thread_id>`; the id comes from
  `thread.started.thread_id`.
- Hermes: `hermes chat --resume <session_id>`; the id comes from the
  `result`/plain `Session:` line.

If `agent_ref` is absent, a new conversation starts and the session detail says
so. **Documented limitation.**

## Read-only history

Sessions discovered from the CLIs' own on-disk transcripts are readable but not
writable. `POST …/message` on one **adopts** it (creates the Atlas row carrying
the discovered ref) instead of returning 409 — adoption shipped; the 409
read-only behaviour described here is superseded.
accepting a message that would go nowhere. Continuing one means creating a new
session; the UI disables the composer and labels the pane "read-only history".
