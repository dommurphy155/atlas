# Research: Hermes Agent (Nous Research) — proxy routing

**Scope:** research + documentation only. No Atlas files touched, no code written.
**Target:** route Hermes inference through `http://127.0.0.1:8788` with dummy key
`sk-or-v1-atlas-dummy-key`.

Evidence legend used throughout this directory:

| Tag                         | Meaning                                                                                                                                                     |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **CONFIRMED (doc)**         | Stated in official Hermes documentation shipped in the installed tree (`/usr/local/lib/hermes-agent/website/docs/…`) or on the public docs site. URL cited. |
| **CONFIRMED (local)**       | Observed directly on this box (file contents, command output). Path cited.                                                                                  |
| **CONFIRMED (source)**      | Read in the installed Python source. File:line cited.                                                                                                       |
| **ASSUMED / NEEDS TESTING** | Not verified. Do not rely on it without testing.                                                                                                            |

---

## 1. What Hermes is

**CONFIRMED (doc)** — Hermes Agent is Nous Research's agentic harness: "AI assistant with
tool-calling capabilities", with a CLI, TUI, gateway (Telegram/Discord/Slack/…), kanban,
cron, skills, plugins, MCP, and a local OpenAI-compatible proxy mode.
Public site: `https://hermes-agent.nousresearch.com`. Docs: `https://hermes-agent.nousresearch.com/docs/`.
GitHub: `https://github.com/NousResearch/hermes-agent`.

**CONFIRMED (local)** — on this box:

```
$ hermes --version
Hermes Agent v0.23.4 (2026.9.24) · stable · local 8fc037444731
Install directory: /usr/local/lib/hermes-agent
Install method: git
Python: 3.14.9
OpenAI SDK: 2.54.0
```

- Launcher: `/root/.local/bin/hermes` → `exec /usr/local/lib/hermes-agent/.hermes/bin/hermes "$@"` (**CONFIRMED local**).
- Install stamp `/usr/local/lib/hermes-agent/install-stamp.json`: `"source": "git"`,
  `"updateMechanism": "self"`, `"baseVersion": "0.23.4"`, commit `8fc0374447313e…` (**CONFIRMED local**).
- Git remote: `git@github.com:NousResearch/hermes-agent.git` (**CONFIRMED local**).
- It is **not** an npm package on this box: `package.json` says `"name": "hermes-agent"`,
  `"version": "1.0.0"` (a private build manifest, not a published CLI), and `npm ls -g` shows no
  `hermes-agent`. Distribution is the **source installer** (`curl …/install.sh | bash`).

**CONFIRMED (doc)** — install methods and layouts
(`website/docs/getting-started/installation.md`, public:
`https://hermes-agent.nousresearch.com/docs/getting-started/installation`):

| Method                | Code                                  | CLI entry                     | Default user data        |
| --------------------- | ------------------------------------- | ----------------------------- | ------------------------ |
| POSIX source script   | `~/.hermes/hermes-agent/`             | `~/.local/bin/hermes` wrapper | `~/.hermes/`             |
| Windows source script | `%LOCALAPPDATA%\hermes\hermes-agent\` | `%LOCALAPPDATA%\hermes\bin\`  | `%LOCALAPPDATA%\hermes\` |
| Desktop bundle        | inside app package                    | packaged launchers            | platform default         |
| Docker                | `/opt/hermes/`                        | entrypoint + `hermes` shim    | `/opt/data/`             |
| Termux APT            | `$PREFIX/lib/hermes-agent/`           | symlinks in `$PREFIX/bin/`    | `~/.hermes/`             |

Note: this box deviates from the table — code lives in `/usr/local/lib/hermes-agent`, data in
`/root/.hermes`. Both are still "source install" semantics.

The `hermes` process seen listening on `0.0.0.0:8644` / `127.0.0.1:8080` is the **gateway**
(messaging platforms) and **dashboard**, not the inference path. Inference is outbound HTTP to
whatever `model.base_url` names. **CONFIRMED (local)** — `ss -ltn` shows `127.0.0.1:8080`
(dashboard), `127.0.0.1:8644` (gateway), `127.0.0.1:8788` (the Atlas proxy, a separate
`python -m dashboard.api.main` process, pid 781294).

---

## 2. The crux: how the API base URL is configured

This is the part that is genuinely well documented, and the answer is **not** an env var.

**CONFIRMED (doc)** — `config.yaml` is the single source of truth for model + endpoint:

> `LLM_MODEL` in `.env` is **removed** — `config.yaml` is the single source of truth for model
> and endpoint configuration. `OPENAI_BASE_URL` is still honored, but **only** for the
> `openai-api` provider (it overrides the OpenAI endpoint for direct API-key access). For other
> providers and custom endpoints, use `hermes model` or set `model.base_url` in `config.yaml`
> directly.
> — `website/docs/integrations/providers.md:732`

**CONFIRMED (doc)** — the canonical custom-endpoint shape
(`website/docs/integrations/providers.md:711-740`):

```yaml
# ~/.hermes/config.yaml
model:
  default: your-model-name
  provider: custom
  base_url: http://localhost:8000/v1
  api_key: your-key-or-leave-empty-for-local
  # key_env: MY_PROVIDER_API_KEY  # env var holding the key (alternative to api_key)
```

**CONFIRMED (local)** — this exact shape is already live on this box
(`/root/.hermes/config.yaml:1-7`):

```yaml
model:
  default: claude-opus-5
  provider: custom
  base_url: http://127.0.0.1:8788/v1
  api_key: ${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}
  context_length: 300000
```

and resolving correctly:

```
$ hermes config get model --json
{"default": "claude-opus-5", "provider": "custom",
 "base_url": "http://127.0.0.1:8788/v1",
 "api_key": "sk-a...ummy", "context_length": 300000}
```

### Env vars: what works, what does not

| Variable                                       | Verdict                                                                                                  | Evidence                                                                                   |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `OPENAI_BASE_URL`                              | **Only** for `provider: openai-api`. Not for `provider: custom`.                                         | CONFIRMED (doc) providers.md:732; env-vars ref line 25                                     |
| `OPENAI_API_BASE`                              | **Not a Hermes variable.** Appears only in tests and as an example of a _managed_ env value. Do not use. | CONFIRMED (source) `grep -rn OPENAI_API_BASE` → only `tests/`, plus `managed-scope.md:145` |
| `ANTHROPIC_BASE_URL`                           | Real, but only for the `anthropic` provider / Anthropic-wire routes.                                     | CONFIRMED (doc) env-vars ref line 76                                                       |
| `HERMES_CODEX_BASE_URL`                        | Real, only for `openai-codex` (ChatGPT subscription).                                                    | CONFIRMED (doc) env-vars ref line 26                                                       |
| `NOUS_BASE_URL`, `NOUS_INFERENCE_BASE_URL`     | Real, Nous Portal only.                                                                                  | CONFIRMED (doc) env-vars ref lines 20-21                                                   |
| `<VENDOR>_BASE_URL` (e.g. `DEEPSEEK_BASE_URL`) | Per-provider overrides for built-in providers.                                                           | CONFIRMED (doc) env-vars ref                                                               |
| Hermes-specific `*_BASE_URL` for custom        | **Does not exist.** Use `model.base_url` / `providers.<n>.api`.                                          | CONFIRMED (doc) + absence in env-vars ref                                                  |

**CONFIRMED (source)** — `OPENAI_API_KEY` is only sent to OpenAI hosts or the exact origin paired
with `OPENAI_BASE_URL` (`hermes_cli/runtime_provider.py:443-449`,
`agent/auxiliary_client.py:4328-4340`). So pointing `OPENAI_BASE_URL` at 8788 _would_ bind an
`OPENAI_API_KEY` to it — but only under `provider: openai-api`, which is the wrong route for a
named custom endpoint and loses `transport`, `discover_models`, `extra_headers`, etc.

### Named custom providers (the cleaner route)

**CONFIRMED (doc)** — `website/docs/integrations/providers.md:1355-1380`:

```yaml
providers:
  local:
    api: http://localhost:8080/v1
    # api_key omitted — Hermes uses "no-key-required" for keyless local servers
  work:
    api: https://gpu-server.internal.corp/v1
    key_env: CORP_API_KEY
    transport: chat_completions
```

Accepted per entry: `api` (aliases `base_url`, `url`), `name`, `key_env` / `api_key` / `key_cmd`,
`transport` (`chat_completions` / `anthropic_messages` / `codex_responses`), `default_model`,
`models`, `context_length`, `discover_models`, `extra_body`, `extra_headers`,
`session_affinity_header`, `ssl_ca_cert` / `ssl_verify`, `catalog_provider`, `enabled`.

Then select with `--provider <name>` or `/model custom:<name>:<model>`.

**CONFIRMED (doc)** — the legacy top-level `custom_providers:` **list** still works and is
auto-migrated to the `providers:` dict on `hermes update` (config v12). Field renames:
legacy `model` → `default_model`, legacy `api_mode` → `transport`.
(`website/docs/integrations/providers.md:1419`, `website/docs/reference/faq.md:373`)

**CONFIRMED (local)** — this box is on the legacy list form, and `hermes doctor` flags it:

```
⚠ Legacy custom_providers entry 'Local (127.0.0.1:8788)' has no providers: twin
  (still read from the retired list store; every other surface edits providers:)
```

`/root/.hermes/config.yaml:434-445`:

```yaml
custom_providers:
  - name: Local (127.0.0.1:8788)
    base_url: http://127.0.0.1:8788/v1
    key_env: HERMES_CUSTOM_127_0_0_1_8788_API_KEY
    model: claude-opus-5
    models: { claude-opus-5: {}, … }
    models_discovered: true
```

---

## 3. How the API key is configured

**CONFIRMED (doc)** — secrets live in `~/.hermes/.env`; `config.yaml` holds a `${VAR}`
reference. Hermes writes the pair itself when you use `hermes config set` /
`hermes model` / the dashboard pickers
(`website/docs/user-guide/configuration.md:62-88`):

| Field                                                 | Saved in `.env` as                                      | `config.yaml` stores      |
| ----------------------------------------------------- | ------------------------------------------------------- | ------------------------- |
| `model.api_key` (`hermes config set`)                 | `HERMES_MODEL_API_KEY`                                  | `${HERMES_MODEL_API_KEY}` |
| `model.api_key` (custom endpoint picked in dashboard) | `HERMES_CUSTOM_<HOST>[_<PORT>][_<PATH>]_<HASH>_API_KEY` | `${...}`                  |
| new `custom_providers` entry                          | `HERMES_CUSTOM_<HOST>…_<HASH>_API_KEY`                  | `key_env: <that name>`    |
| `providers.<name>.api_key`                            | `HERMES_PROVIDER_<NAME>_<HASH>_API_KEY`                 | `${...}`                  |

`<HASH>` = 8 hex chars derived from the exact endpoint URL. The `_<PATH>` segment is omitted when
the path is `/v1` — which is why 8788 yields `HERMES_CUSTOM_127_0_0_1_8788_API_KEY`.

**CONFIRMED (local)** — `/root/.hermes/.env:496`:

```
HERMES_CUSTOM_127_0_0_1_8788_API_KEY=sk-atlas-dummy
```

**CONFIRMED (source)** — `${VAR}` / `${env:VAR}` expansion is recursive over the whole config
(`hermes_cli/config.py:1449-1457`), and the reference is resolved against the profile's `.env`
first, then the process environment.

### Dummy-key gotcha (important)

**CONFIRMED (source)** — `hermes_cli/auth.py:280-312`:

```python
_PLACEHOLDER_SECRET_VALUES = {"*", "**", "***", "changeme", "your_api_key",
    "your_api_key_here", "your-api-key", "placeholder", "example", "dummy",
    "null", "none"}
_PLACEHOLDER_KEY_PREFIXES = ("sk-", "ghp_", "hf_")

def has_usable_secret(value, *, min_length=4):
    cleaned = value.strip()
    return (len(cleaned) >= min_length
            and cleaned.lower() not in _PLACEHOLDER_SECRET_VALUES
            and not _is_placeholder_shape(cleaned))
```

`_is_placeholder_shape` rejects `sk-` followed by all-`x`, and any string that reduces to all `x`
after stripping spaces/`-`/`_`.

Consequences for `sk-or-v1-atlas-dummy-key`:

- Not in the placeholder set (the set contains the bare string `dummy`, not this). ✔
- `sk-` prefix, tail `or-v1-atlas-dummy-key` — not all `x`. ✔
- Length 24 ≥ 4. ✔
  → **usable**. But it is one edit away from being rejected: a key of `sk-xxxxxxxx` or `dummy` would
  be treated as _unset_, and the runtime would silently fall through to another candidate or send
  `no-key-required`. **CONFIRMED (source)**, consequence **ASSUMED / NEEDS TESTING** at runtime.

Also **CONFIRMED (source)**: for a **loopback** endpoint with no usable key, Hermes sends the
literal placeholder `no-key-required` rather than nothing
(`hermes_cli/runtime_provider_custom.py:52,108-109,156-162`).

### Credential pool side effect

**CONFIRMED (local)** — `hermes auth list` shows a pooled row materialised from the config:

```
custom:local-(127.0.0.1:8788) (1 credentials):
  #1  model_config  api_key id=a0d7c5 priority=0 model_config auth failed (401) (re-auth may be required) ←
```

with `auth.json` recording `base_url: http://127.0.0.1:8788/v1`, `request_count: 17`,
`last_status: exhausted`, `last_error_message: User not found.`
(`/root/.hermes/auth.json`, `credential_pool/custom:local-(127.0.0.1:8788)[0]`).

So a bad key does not just fail — it **poisons a pool row** that can be marked `exhausted` and
bench the route. `hermes auth reset custom:local-(127.0.0.1:8788)` is the documented remedy
(`hermes auth reset` — "Clear exhaustion status for a provider's credentials").

---

## 4. Model selection

**CONFIRMED (doc)** — `model.default` (alias `model.model`) + `model.provider` in `config.yaml`;
`hermes model` is the interactive wizard; `/model` switches mid-session; `--model` /
`--provider` / `--base-url` / `--api-key` are per-invocation CLI overrides
(`website/docs/user-guide/configuring-models.md:333-430`,
`https://hermes-agent.nousresearch.com/docs/user-guide/configuring-models`).

**CONFIRMED (local)** — `hermes chat --help` exposes `--provider`, `--base-url`, `--api-key`
(launch-only, not persisted).

**CONFIRMED (doc)** — an explicit `--base-url` with no `--provider` resolves to the openrouter
route; `--provider custom` keeps the `custom` label
(`hermes_cli/auth.py:1534-1540`, CONFIRMED source).

**CONFIRMED (doc)** — `model.context_length` is an explicit pin that beats provider metadata and
is dropped when you switch model/provider/base URL (`website/docs/integrations/providers.md:1310-1320`).

---

## 5. Precedence

**CONFIRMED (doc)** — `website/docs/user-guide/configuration.md:58-70`:

1. CLI arguments
2. `~/.hermes/config.yaml`
3. `~/.hermes/.env`
4. built-in defaults

With the inversion: **managed scope** (`/etc/hermes/config.yaml`, `/etc/hermes/.env`, or
`$HERMES_MANAGED_DIR`) wins over everything for the keys it pins — including the shell
environment. Leaf-level merge. **CONFIRMED (doc)** `website/docs/user-guide/managed-scope.md:80-105`.
**CONFIRMED (local)** — `/etc/hermes` does not exist on this box, so no managed layer is active.

Env-vs-config nuance, **CONFIRMED (doc)** env-vars ref preamble: for keys the platform YAML bridge
copies into the environment, an explicit `config.yaml` key beats an inherited process env value,
but a value in `.env` (user or managed) still beats `config.yaml`.

**CONFIRMED (doc)** — profiles are separate Hermes homes under `~/.hermes/profiles/<name>/`, each
with its own `config.yaml` / `.env`, selected with `-p <name>` or the generated `<name>` command.
`HERMES_HOME` relocates the whole home. (`website/docs/user-guide/profiles.md`)

---

## 6. Verification

**CONFIRMED (local)** — three independent checks, all cheap:

```bash
hermes config get model --json      # resolved model block, key masked
hermes status                       # Model / Provider / Providers list
hermes doctor                       # config + provider health, warns on legacy entries
```

Live proof the route is actually used — **CONFIRMED (local)**, `agent.log` / `errors.log`:

```
agent.conversation_loop: API call failed … provider=custom base_url=http://127.0.0.1:8788/v1
```

That log line is the ground truth: it prints the resolved `provider` and `base_url` per attempt.

---

## 7. Risks

See `risks_and_edge_cases.md`. Headline: this is a **live, populated, running** Hermes install
(9 profiles, gateway up, 2.2 GB `state.db`, cron, kanban). The blast radius of a careless edit is
the whole agent, not a scratch config.

---

## 8. What is NOT confirmed

Honest gaps — do not fabricate around these:

1. **No public doc states a Hermes-specific env var for a custom base URL.** None exists in the
   env-vars reference. If someone tells you `HERMES_BASE_URL` works, it does not.
2. **`OPENAI_API_BASE` is not supported.** It appears only in tests and as a managed-scope example.
3. **Windows `%LOCALAPPDATA%\hermes` layout is doc-confirmed but untested here** (POSIX box).
4. **The `providers:` dict form is documented but not exercised on this box** — the box is on the
   legacy `custom_providers:` list. Migrating is a real change with a real (if small) risk.
5. **Whether the dummy key survives `has_usable_secret` at runtime** is source-confirmed, not
   runtime-confirmed. Test with `hermes config get model --json` (it prints `sk-a...ummy`, which
   means it resolved) plus one real turn.
6. **Auxiliary tasks** (compression, vision, titles, approval, review, MoA) default to `auto` =
   main model, so they follow the proxy — but each can be overridden independently and any
   override with its own `base_url` would **bypass** the proxy. **CONFIRMED (doc)**, not audited
   on this box.
