> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Agent Integrations — Claude Code / Codex / Hermes

Install/configure is **already solved** by `atlas/bin/harness/*`. This doc
covers _execution_: how one turn is invoked and how that CLI's native output
becomes the Atlas event model. Everything below was verified against the
installed CLIs on the dev box (claude 2.1.332, codex 0.172.0, hermes 0.23.4).

The contract lives in `dashboard/api/services/chat/providers.py`: each adapter
owns `argv(turn)` and `parse(line)`, and nothing else. Process supervision,
persistence, fan-out and cancellation are provider-agnostic and live in
`runtime.py`.

## Claude Code (`claude`)

A **persistent** stream-json conversation, not a fresh process per message:

```
claude -p --input-format stream-json --output-format stream-json --verbose \
       --include-partial-messages --replay-user-messages \
       [--session-id <uuid> | --resume <id>] [--model <m>]
```

- The prompt is written to stdin as one user record per turn; the process stays
  alive between turns, so the conversation is a real continuing session.
- `--session-id` at creation pins Atlas's own id, so the row id and the CLI
  session id agree from turn one.
- Native events consumed: `system/init`, `system/status`, `system/api_retry`,
  `stream_event` (`content_block_delta` → `text_delta`), `assistant`
  (`text` / `tool_use`), `user` (`tool_result`), `result` (terminal).
- `result` re-emits the reply text. Because partial deltas already delivered
  it, the runtime appends it only when nothing streamed — otherwise every
  reply would double.
- Resume: `--resume <id>`; `--fork-session` branches.
- Auth: `atlas setup claude` sets `ANTHROPIC_BASE_URL` +
  `ANTHROPIC_AUTH_TOKEN` in `~/.claude/settings.json`; the runtime strips both
  from the child env so an agent turn cannot read Atlas's own upstream keys.

## Codex (`codex`)

**One-shot per turn** — stdin is closed immediately, or the CLI waits for an
EOF that never comes:

```
codex exec resume <thread_id> "<prompt>" --json --skip-git-repo-check [-m <model>]
codex exec "<prompt>" --json --skip-git-repo-check [-m <model>]
```

- The thread id arrives in `thread.started.thread_id`; it is persisted as
  `agent_ref` and used for the next turn's `resume`. Without this, resume was
  dead code and `agent_ref` stayed empty forever.
- Native events consumed: `thread.started`, `turn.started`, `turn.completed`,
  `turn.failed`, `error`, `item.started` / `item.completed`
  (`agent_message` → text, `command_execution` → activity, plus file-change,
  patch, mcp and reasoning items).
- `--quiet` does **not** exist on `codex exec`; passing it is a hard error.

## Hermes (`hermes`)

**One-shot per turn**, with real structured output:

```
hermes chat -q "<prompt>" --format stream-json --quiet \
            [--resume <session_id>] [-m <model>] --in <cwd>
```

- `-z` emits no session id and no tool events, which is why resume and tool
  visibility were both unreachable. `--format stream-json` gives
  `system/init`, `text`, `tool_use`, `tool_result` and `result` with token
  accounting.
- The session id (`local-…`) is persisted as `agent_ref`; resume is
  `--resume <id>`.
- `--in <dir>` pins the workspace. `--no-restore-cwd` is rejected by the
  gateway build, so it must not be passed.

## Capability matrix

| Capability            | Claude Code    | Codex          | Hermes        |
| --------------------- | -------------- | -------------- | ------------- |
| Persistent process    | yes            | no (resume)    | no (resume)   |
| Token streaming       | yes            | message-level  | message-level |
| Tool calls visible    | yes            | yes            | yes           |
| Session id for resume | `--session-id` | `thread_id`    | `local-…`     |
| Permission requests   | host mode      | sandbox policy | hooks         |

Provider-specific limits are preserved rather than flattened: Atlas does not
pretend a one-shot CLI can be attached to mid-turn.
