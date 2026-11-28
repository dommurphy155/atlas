# Detection: Is Codex CLI installed?

## CONFIRMED on this machine

```
$ which codex
/root/.local/bin/codex          # symlink
$ codex --version
codex-cli 0.172.0
$ ls -la /root/.local/bin/codex
-> /root/.codex/packages/standalone/current/bin/codex
$ ls ~/.codex/packages/
app-server-daemon  standalone
```

Install method: **standalone (unix)** — self-managed under `~/.codex/packages/standalone/`.
Doctor: `managed by npm: no · bun: no · pnpm: no · Vite+: no`.

## Detection ladder (cheap → expensive)

```bash
# 1. binary on PATH
command -v codex && codex --version

# 2. state dir
[ -d "$CODEX_HOME" ] || [ -d "$HOME/.codex" ] && echo "codex home present"

# 3. config
[ -f "$HOME/.codex/config.toml" ] && echo "config.toml present"

# 4. install method
codex doctor 2>&1 | grep -iE "install method|managed by|version"
```

## Install methods & where they land

| Method                      | Binary                                           | Notes                           |
| --------------------------- | ------------------------------------------------ | ------------------------------- |
| npm `@openai/codex`         | `node_modules/.bin/codex` / global npm bin       | `managed by npm: yes` in doctor |
| Homebrew                    | `brew --prefix`/bin/codex                        | macOS/Linux                     |
| GitHub releases binary      | wherever unpacked                                |                                 |
| standalone (self-installer) | `~/.codex/packages/standalone/current/bin/codex` | **this box**                    |

## Version floor

Tested/valid on **0.172.0**. `wire_api="chat"` removal means **older configs found
online will fail**. Treat <0.4x-era blog snippets as suspect; verify with
`codex doctor` after any change.

## Useful subcommands (CONFIRMED present)

`exec`, `login` (`status`, `--with-api-key`, `--with-access-token`), `logout`,
`mcp`, `plugin`, `doctor`, `debug`, `features`, `update`, `resume`, `sandbox`.

## Pre-flight checklist

- [ ] `codex --version` prints a version
- [ ] `~/.codex/config.toml` exists and parses (`codex doctor` → `config.toml parse ok`)
- [ ] Note current `model` + `model_provider` for rollback
- [ ] `OPENAI_API_KEY` presence: `codex doctor` → "auth env vars present"
