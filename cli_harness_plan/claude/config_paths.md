# Config file & location reference — Claude Code

All rows **CONFIRMED** against https://code.claude.com/docs/en/claude-directory, https://code.claude.com/docs/en/settings, https://code.claude.com/docs/en/managed-settings unless marked otherwise.

## Settings files (the only ones that matter for Atlas)

| Scope          | Linux                                    | macOS                                                           | Windows                                             | Precedence  |
| -------------- | ---------------------------------------- | --------------------------------------------------------------- | --------------------------------------------------- | ----------- |
| Managed        | `/etc/claude-code/managed-settings.json` | `/Library/Application Support/ClaudeCode/managed-settings.json` | `C:\Program Files\ClaudeCode\managed-settings.json` | 1 (highest) |
| Command line   | `--settings <file-or-json>`              | same                                                            | same                                                | 2           |
| Project local  | `<cwd>/.claude/settings.local.json`      | same                                                            | same                                                | 3           |
| Shared project | `<cwd>/.claude/settings.json`            | same                                                            | same                                                | 4           |
| User           | `~/.claude/settings.json`                | `~/.claude/settings.json`                                       | `%USERPROFILE%\.claude\settings.json`               | 5 (lowest)  |

Notes:

- Managed drop-ins: `managed-settings.d/*.json` in the same system dir, merged after `managed-settings.json` in **alphabetical order** (use numeric prefixes). `managed-mcp.json` also lives there.
- Claude Code does **not** read the legacy Windows path `C:\ProgramData\ClaudeCode\managed-settings.json`.
- Windows managed registry: `HKLM\SOFTWARE\Policies\ClaudeCode` → `Settings` (`REG_SZ`/`REG_EXPAND_SZ`, JSON). User-writable fallback: `HKCU\SOFTWARE\Policies\ClaudeCode`.
- macOS managed: `com.anthropic.claudecode` managed preferences domain (MDM profile).
- Installing Claude Code creates **no** settings file.
- `~/.claude` on Windows means `%USERPROFILE%\.claude`.

## `CLAUDE_CONFIG_DIR`

**CONFIRMED** (env-vars): "Override the configuration directory (default: `~/.claude`). All settings, session history, and plugins are stored under this path." It relocates `~/.claude.json` too. Ignored in **project and local** settings — set it in the shell, user settings, or managed settings. In a settings `env` block it must be an absolute path (no `~`, no `$HOME`; no shell expansion happens).

This is the cleanest way to give Atlas an isolated Claude Code identity:
`CLAUDE_CONFIG_DIR=/root/atlas/cli_harness_plan/claude/config claude`

## State file (not a settings file)

| File             | Linux/macOS      | Windows                      | Contents                                                                                          |
| ---------------- | ---------------- | ---------------------------- | ------------------------------------------------------------------------------------------------- |
| `~/.claude.json` | `~/.claude.json` | `%USERPROFILE%\.claude.json` | account details, personal MCP servers, per-project trust, global config keys written by `/config` |

**CONFIRMED warning** (debug-your-config): `permissions`, `hooks`, and `env` in `~/.claude.json` are **ignored**. They belong in `~/.claude/settings.json`. "These are two different files."

Corrupt `~/.claude.json` is fatal for `claude -p`; Claude Code copies it to `~/.claude/backups/.claude.json.corrupted.<timestamp>` and keeps the 5 newest backups.

## Credentials

| OS      | Location                                                                                                                    |
| ------- | --------------------------------------------------------------------------------------------------------------------------- |
| Linux   | `~/.claude/.credentials.json`, mode `0600`                                                                                  |
| macOS   | encrypted Keychain; falls back to `~/.claude/.credentials.json` `0600` when Keychain rejects the write (e.g. locked in SSH) |
| Windows | `%USERPROFILE%\.claude\.credentials.json`                                                                                   |

`CLAUDE_CONFIG_DIR` moves this file and keys the macOS Keychain entry to that directory.

**Live check on this box:** `/root/.claude/.credentials.json` exists but holds only `mcpOAuth` and `designOauth` — **no claude.ai subscription login**. So nothing competes with `ANTHROPIC_AUTH_TOKEN`.

## Instruction / memory files (leave alone)

| File                                                                | Scope                        |
| ------------------------------------------------------------------- | ---------------------------- |
| `CLAUDE.md` (project root), `CLAUDE.local.md` (private, gitignored) | project                      |
| `~/.claude/CLAUDE.md`                                               | user, every project          |
| `.claude/rules/*.md`, `~/.claude/rules/*.md`                        | project / user               |
| `AGENTS.md` (project root, `.claude/`, or any dir)                  | read in place of `CLAUDE.md` |
| `~/.claude/projects/<project>/memory/MEMORY.md`                     | auto memory                  |

## Everything else under `~/.claude/` (do not touch)

`agents/`, `skills/`, `commands/`, `output-styles/`, `workflows/`, `agent-memory/`, `plugins/`, `keybindings.json`, `themes/`, `projects/` (transcripts), `file-history/`, `history.jsonl`, `stats-cache.json`, `backups/`, `shell-snapshots/`, `session-env/`, `sessions/`, `tasks/`, `debug/`, `plans/`, `security/`, `telemetry/`.

Project-scoped MCP config is `.mcp.json` at the **repo root** (not inside `.claude/`), servers under the `mcpServers` key. `settings.json` does **not** read an `mcpServers` key — CONFIRMED.

## Current state of this machine (CONFIRMED, live)

```
/root/.claude/settings.json          present, 7636 bytes, ~70 keys,
                                     env = {ANTHROPIC_BASE_URL: http://127.0.0.1:8788,
                                            ANTHROPIC_AUTH_TOKEN: atlas_sk-or}
/root/.claude/settings.local.json    present (permissions, hooks, outputStyle,
                                     spinnerTipsEnabled, description)
/root/.claude.json                   present, 238965 bytes, installMethod=native
/root/.claude/.credentials.json      present, no claude.ai login
/root/.claude/backups/               5 × .claude.json.backup.<epoch-ms>
/root/atlas/.claude/settings.local.json   present, permissions only
/etc/claude-code/                    ABSENT (no managed policy)
~/.config/claude/                    ABSENT
```

Precedence hazard, CONFIRMED: `/root/atlas/.claude/settings.local.json` is **precedence 3** and would override `~/.claude/settings.json` if it ever set `env.ANTHROPIC_BASE_URL`. Today it does not.
