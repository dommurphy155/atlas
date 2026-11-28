# Config Paths & Precedence

## CONFIRMED locations

| Path                                 | Purpose                                        | Notes                                                       |
| ------------------------------------ | ---------------------------------------------- | ----------------------------------------------------------- |
| `$CODEX_HOME/config.toml`            | user config                                    | `CODEX_HOME` defaults to `~/.codex`                         |
| `~/.codex/config.toml`               | user config (default)                          | 0600 perms observed locally                                 |
| `$CODEX_HOME/auth.json`              | file credential store                          | absent locally (env key in use)                             |
| `~/.codex/<profile>.config.toml`     | profile overlay                                | `--profile <name>`; `[A-Za-z0-9_-]` only                    |
| `<repo>/.codex/config.toml`          | project config                                 | **trusted projects only**; provider keys IGNORED            |
| `/etc/codex/config.toml`             | system layer (Unix)                            | lowest above built-ins                                      |
| `requirements.toml`                  | managed/org enforced policy                    | `allow_managed_hooks_only` valid only here                  |
| `~/.codex/config.json`               | legacy/other-tool file                         | present locally, NOT read by codex 0.172.0 for provider cfg |
| `$CODEX_HOME/skills/<name>/SKILL.md` | skills                                         | needs YAML frontmatter                                      |
| `$CODEX_HOME/log/`                   | log dir                                        | missing locally                                             |
| `$CODEX_HOME/sessions/YYYY/...jsonl` | rollouts                                       |                                                             |
| `$CODEX_HOME/*.sqlite`               | state/logs/goals/memories/queue/thread history |                                                             |

## Precedence (highest → lowest) — CONFIRMED

1. CLI flags, `-c key=value`, `--config`
2. Project `.codex/config.toml` (nearest cwd wins, trusted only)
3. Profile `~/.codex/<profile>.config.toml`
4. User `~/.codex/config.toml`
5. Cloud-managed defaults
6. System `/etc/codex/config.toml`
7. Built-in defaults

## Per-OS

**Linux** — `~/.codex/`, system `/etc/codex/config.toml`. (Verified here.)
**macOS** — `~/.codex/` same; system layer path is `/etc/codex/config.toml`;
keyring credential store available (`cli_auth_credentials_store = keyring`).
**Windows** — `%USERPROFILE%\.codex\` i.e. `C:\Users\<u>\.codex\config.toml`;
`CODEX_HOME` honoured. No `/etc` system layer. **ASSUMED / NEEDS TESTING** —
not verifiable from this Linux box; confirm on a Windows host.

## Relevant env vars

- `CODEX_HOME` — state/config root (CONFIRMED)
- `OPENAI_API_KEY` — provider bearer via `env_key` (CONFIRMED)
- `CODEX_ACCESS_TOKEN` — `codex login --with-access-token` (CONFIRMED)
- `RUST_LOG` — logging (works; `RUST_LOG=debug codex doctor`)
- Proxy vars: doctor reports "no proxy env vars" / "respect system proxy disabled".
  Not needed — `base_url` points straight at the local proxy.

## Target file for this task

**`~/.codex/config.toml`** — user layer only. Project layer cannot carry provider config.
