# Detection: is Hermes installed, and where is its config?

## TL;DR

```bash
command -v hermes && hermes --version
hermes config path          # → config.yaml
hermes config env-path      # → .env
```

## CONFIRMED on this box

```
$ command -v hermes
/root/.local/bin/hermes

$ hermes --version
Hermes Agent v0.23.4 (2026.9.24) · stable · local 8fc037444731
Install directory: /usr/local/lib/hermes-agent
Install method: git
Python: 3.14.9
OpenAI SDK: 2.54.0

$ hermes config path
/root/.hermes/config.yaml

$ hermes config env-path
/root/.hermes/.env

$ ls -d /root/.hermes
drwx------ 52 root root 4096 Nov 28 21:15 /root/.hermes
```

Launcher chain (**CONFIRMED local**):

```
/root/.local/bin/hermes  (sh script)
  └─ exec /usr/local/lib/hermes-agent/.hermes/bin/hermes "$@"
```

## Detection ladder (cheap → expensive)

```bash
# 1. binary on PATH — cheapest, sufficient in most cases
command -v hermes && hermes --version

# 2. data home (works even when the binary is not on PATH)
[ -d "${HERMES_HOME:-$HOME/.hermes}" ] && echo "hermes home present"

# 3. the two files that actually matter
hermes config path 2>/dev/null && hermes config env-path 2>/dev/null

# 4. is it live? (gateway / dashboard / cron)
hermes status            # "Gateway: ✓ running", platform + job counts

# 5. full health, incl. config warnings
hermes doctor

# 6. last resort — no binary, but a home dir exists
ls "${HERMES_HOME:-$HOME/.hermes}"/{config.yaml,.env} 2>/dev/null
```

Step 6 matters: `HERMES_HOME` can point at a home while the binary lives elsewhere (container,
different user, PM-managed install). The home dir is the durable signal; the binary is not.

## Install methods and where they land

**CONFIRMED (doc)** `website/docs/getting-started/installation.md:110-120`:

| Method                | Code                                  | CLI entry                         | User data                |
| --------------------- | ------------------------------------- | --------------------------------- | ------------------------ |
| POSIX source script   | `~/.hermes/hermes-agent/`             | `~/.local/bin/hermes`             | `~/.hermes/`             |
| Windows source script | `%LOCALAPPDATA%\hermes\hermes-agent\` | `%LOCALAPPDATA%\hermes\bin\`      | `%LOCALAPPDATA%\hermes\` |
| Desktop bundle        | inside app package                    | packaged launchers / exec aliases | platform default         |
| Docker                | `/opt/hermes/`                        | entrypoint + `hermes` shim        | `/opt/data/`             |
| Termux APT            | `$PREFIX/lib/hermes-agent/`           | symlinks in `$PREFIX/bin/`        | `~/.hermes/`             |

**CONFIRMED (source)** `hermes_cli/config.py:266-290` — `detect_install_method()` order:
code-scoped `<install tree>/.install_method` stamp → legacy `$HERMES_HOME/.install_method` →
managed marker → `/nix/store` path → `.git` dir → `unknown`.

**CONFIRMED (local)** — stamp at `/usr/local/lib/hermes-agent/install-stamp.json`:

```json
{
  "source": "git",
  "updateMechanism": "self",
  "baseVersion": "0.23.4",
  "commit": "8fc0374447313e276f6b9a2764bfc750190c966a",
  "dirty": false
}
```

Note this box's layout deviates from the doc table (code in `/usr/local/lib/hermes-agent`, not
`~/.hermes/hermes-agent`). Detection must not assume the doc's paths — use `hermes config path`.

## What is NOT a Hermes config signal

| Signal                          | Why it misleads                                                                                                                             |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `~/.hermes/config.toml`         | **Inert.** Hermes reads YAML + `.env` only. See `config_paths.md`.                                                                          |
| A `hermes` process on a port    | That's the **gateway/dashboard**, not inference. Inference is outbound.                                                                     |
| `~/.hermes/sessions/`, `webui/` | Runtime data, not config.                                                                                                                   |
| `OPENAI_BASE_URL` in the shell  | Only affects `provider: openai-api`. Not the custom route.                                                                                  |
| `~/.hermes/auth.json`           | OAuth/pool state, not routing. It _records_ the resolved `base_url` per pool row, which is useful evidence, but it is downstream of config. |

## Pre-flight checklist

- [ ] `hermes --version` prints a version (record it — behaviour differs across releases)
- [ ] `hermes config path` and `hermes config env-path` both resolve
- [ ] `hermes status` → note `Model:` and `Provider:` (the current route, for rollback)
- [ ] `hermes config get model --json` → record the full resolved block
- [ ] `ls /etc/hermes` → if present, a **managed layer** may override your change
- [ ] `hermes auth list` → note any `custom:*` pool rows and their status
- [ ] Count profiles: `ls ~/.hermes/profiles` — each needs its own change
- [ ] `hermes doctor` → note pre-existing warnings so you can tell yours apart later
