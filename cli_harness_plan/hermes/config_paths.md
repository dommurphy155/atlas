# Config paths: Hermes

## Resolution order (source of truth)

**CONFIRMED (source)** — `hermes_constants.py:207-214`:

```python
def get_hermes_home() -> Path:
    """Hermes home: context-local override → ``HERMES_HOME`` env var → platform default."""
```

**CONFIRMED (source)** — `hermes_constants.py:66-80`:

```python
def _platform_default_hermes_home(environ, user_home):
    suffix = environ.get("HERMES_DATA_DIR_SUFFIX", "")
    if sys.platform == "win32":
        local_appdata = environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_appdata) if local_appdata else user_home() / "AppData" / "Local"
        return base / ("hermes" + suffix)
    return user_home() / (".hermes" + suffix)
```

**CONFIRMED (source)** — `hermes_cli/config.py:435-437, 475-477`:

```python
def get_config_path() -> Path:  return get_hermes_home() / "config.yaml"
def get_env_path() -> Path:     return get_hermes_home() / ".env"
```

So: **only two files matter**, both directly under the Hermes home.

| Platform         | Hermes home             | Config                              | Secrets                      |
| ---------------- | ----------------------- | ----------------------------------- | ---------------------------- |
| Linux / macOS    | `~/.hermes`             | `~/.hermes/config.yaml`             | `~/.hermes/.env`             |
| Windows (native) | `%LOCALAPPDATA%\hermes` | `%LOCALAPPDATA%\hermes\config.yaml` | `%LOCALAPPDATA%\hermes\.env` |
| Docker           | `/opt/data`             | `/opt/data/config.yaml`             | `/opt/data/.env`             |
| Termux           | `~/.hermes`             | `~/.hermes/config.yaml`             | `~/.hermes/.env`             |
| **This box**     | `/root/.hermes`         | `/root/.hermes/config.yaml`         | `/root/.hermes/.env`         |

Windows/POSIX/Docker defaults: **CONFIRMED (doc)** `website/docs/reference/environment-variables.md:121`
and `website/docs/getting-started/installation.md:117`.
This box: **CONFIRMED (local)** — `hermes config path` → `/root/.hermes/config.yaml`;
`hermes config env-path` → `/root/.hermes/.env`.

## Every path involved

| Path                                                     | Role                                       | Evidence                                                 |
| -------------------------------------------------------- | ------------------------------------------ | -------------------------------------------------------- |
| `/root/.hermes/config.yaml`                              | main config (model, provider, base_url)    | CONFIRMED local                                          |
| `/root/.hermes/.env`                                     | secrets (`HERMES_CUSTOM_*_API_KEY`)        | CONFIRMED local                                          |
| `/root/.hermes/auth.json`                                | OAuth + credential pool state              | CONFIRMED local                                          |
| `/root/.hermes/profiles/<name>/config.yaml`              | per-profile config                         | CONFIRMED local (9 profiles)                             |
| `/root/.hermes/profiles/<name>/.env`                     | per-profile secrets                        | CONFIRMED local                                          |
| `/root/.hermes/backups/config/config.yaml.<reason>.<ts>` | auto config backups                        | CONFIRMED local + doc (`configuration.md:257`)           |
| `/root/.hermes/state-snapshots/`                         | pre-update snapshots                       | CONFIRMED local                                          |
| `/etc/hermes/config.yaml`, `/etc/hermes/.env`            | **managed scope** (absent here)            | CONFIRMED doc `managed-scope.md`; CONFIRMED local absent |
| `$HERMES_MANAGED_DIR`                                    | relocates managed scope                    | CONFIRMED doc `managed-scope.md:56`                      |
| `/usr/local/lib/hermes-agent/`                           | code checkout (not config)                 | CONFIRMED local                                          |
| `/usr/local/lib/hermes-agent/cli-config.yaml.example`    | annotated schema reference                 | CONFIRMED local                                          |
| `/root/.hermes/config.toml`                              | **not read by Hermes** — see warning below | CONFIRMED local + source                                 |

## ⚠ The `config.toml` decoy

**CONFIRMED (local)** — `/root/.hermes/config.toml` exists and contains:

```toml
[proxy]
base_url = "http://127.0.0.1:8788/v1"
api_key = "atlas"

[model]
default = "anthropic/claude-sonnet-4"

[atlas]
proxy_url = "http://127.0.0.1:8788"
enabled = true
```

**This file is inert.** Hermes reads `config.yaml` and `.env` only
(**CONFIRMED (source)** `get_config_path()` / `get_env_path()` above; no TOML reader in the
config path). It is residue from some other tool. **Do not edit it expecting an effect, and do not
treat it as evidence of how Hermes is configured.**

Evidence it is inert: `hermes config get model --json` returns `claude-opus-5` /
`provider: custom`, i.e. the YAML values — not `anthropic/claude-sonnet-4` from the TOML.

## Project-level config

**There is no project-level `config.yaml`.** Hermes has no per-directory config file.

**CONFIRMED (doc)** — what _is_ project-scoped is **context files**, not config
(`website/docs/user-guide/configuration.md:3355-3370`):

| File                       | Role                                    |
| -------------------------- | --------------------------------------- |
| `.hermes.md` / `HERMES.md` | project instructions (highest priority) |
| `AGENTS.md`                | project instructions                    |
| `CLAUDE.md`                | fallback                                |
| `.cursorrules`             | fallback                                |

Only one is loaded (first match wins); `SOUL.md` loads independently.

**CONFIRMED (source)** — a _project_ `.env` is read as a dev fallback only:
`hermes_cli/main.py:550` → `load_hermes_dotenv(project_env=PROJECT_ROOT / ".env")`, and
`hermes_cli/env_loader.py:901-903` loads it with `override=not has_user_env` — i.e. it only fills
gaps when `~/.hermes/.env` is absent. On this box `~/.hermes/.env` exists, so a project `.env`
**cannot override it**. Treat project `.env` as unreliable for routing.

## Profiles multiply the paths

**CONFIRMED (local)** — 9 profiles, **all** pointed at the same proxy:

```
/root/.hermes/profiles/{alt,atlas,coder,debugger,ops,product,quinn,researcher,sentinel}/config.yaml
```

All 9 contain `base_url: http://127.0.0.1:8788/v1`. So a change to the default profile does
**not** cover the others — each profile is a separate config file.

## Launch-only env vars (cannot be set from `.env`)

**CONFIRMED (source)** — `hermes_cli/config.py:128-136` lists names refused by the env writer,
including `HERMES_HOME`, `HERMES_PROFILE`, `HERMES_CONFIG`, `HERMES_ENV`, `HERMES_CONFIG_PATH`,
`HERMES_ENV_PATH`. These must be set in the launch environment (service unit, shell), not in
`.env`. `HERMES_MANAGED_DIR` is likewise launch-only (**CONFIRMED (doc)** `managed-scope.md:56-70`).

**ASSUMED / NEEDS TESTING** — whether `HERMES_CONFIG_PATH` / `HERMES_ENV_PATH` actually _redirect_
the config file. They appear only in the denylist and in approval-detection regexes; no reader was
found. Assume **no effect** until tested.
