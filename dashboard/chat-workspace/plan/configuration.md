> **Status:** historical design record (pre-implementation planning).
> Shipped behaviour is defined by the code; where this document disagrees
> with `dashboard/api/services/chat/*` + `dashboard/web/src/pages/chat/*`,
> the code wins. `realtime-events.md` wire/delivery sections remain the
> transport contract used by the WebSocket migration.

# Configuration

Chat settings live in the dashboard DB (`chat_setting` key/value table), not
`.env` — so they don't disturb the proxy or `.env`-driven deploy. All have safe
defaults; the UI only exposes the purposeful ones.

## Global

| Key                           | Default  | Purpose                                  |
| ----------------------------- | -------- | ---------------------------------------- |
| `chat_default_agent`          | `claude` | Agent preselected when opening Chat.     |
| `chat_max_active`             | `8`      | Max concurrent agent sessions.           |
| `terminal_max`                | `6`      | Max concurrent terminals.                |
| `chat_session_retention_days` | `30`     | Auto-prune old sessions (0 = keep).      |
| `terminal_shell`              | (auto)   | Preferred shell; auto = `$SHELL`/`pwsh`. |
| `terminal_require_reauth`     | `true`   | Require password to open a terminal.     |
| `notifications_enabled`       | `true`   | Master notification toggle.              |
| `notification_sound`          | `false`  | (future)                                 |

## Per-agent (optional overrides)

| Key                       | Default         | Purpose                              |
| ------------------------- | --------------- | ------------------------------------ |
| `chat_agent_claude_model` | (agent default) | `--model` for Claude.                |
| `chat_agent_codex_model`  | (agent default) | `-m` for Codex.                      |
| `chat_agent_hermes_model` | (agent default) | override via config.                 |
| `chat_agent_cwd`          | `$HOME`         | Default working directory per agent. |

## Storage & API

- Table `chat_setting(key TEXT PRIMARY KEY, value TEXT)`.
- `GET/POST /api/chat/settings` (session + CSRF; POST also re-auth for the
  security-sensitive `terminal_require_reauth`).
- Validation: numbers clamped to sane ranges; shell validated against
  `platform.shell_defaults()`.

## Per-session ephemeral (not persisted as settings)

- The active tab set, scroll positions — client-only (React state). Not
  server settings; keeps the DB clean.

## What stays in `.env` (unchanged)

- Proxy ports, listeners, `ATLAS_DATA_DIR` — Chat does **not** touch these.
- Chat reads `ATLAS_DATA_DIR` via `dashboard/api/config.py` for its own DB path
  (same DB as the rest of the dashboard).

## Deliberately NOT offered

- Arbitrary per-agent CLI flag injection (security).
- Raw env editor (secrets risk).
  Options exist only where they have a clear, safe purpose.
