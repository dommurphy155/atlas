# Codex CLI → Local Proxy: Research

Target: route `codex` (official Rust CLI, openai/codex) through `http://127.0.0.1:8788`
with dummy key `sk-or-v1-atlas-dummy-key`.

Local ground truth: `codex-cli 0.172.0`, standalone install, `CODEX_HOME=~/.codex`.
**This machine already runs this exact configuration and it works end-to-end.**

## CONFIRMED — mechanism

### Provider definition (the crux)

`~/.codex/config.toml`:

```toml
model = "gpt-6.1-sol"
model_provider = "myprovider"

[model_providers.myprovider]
name = "My Custom Provider"
base_url = "http://127.0.0.1:8788/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"
requires_openai_auth = false
```

Source: https://developers.openai.com/codex/config-advanced (redirects to
https://learn.chatgpt.com/docs/config-file/config-advanced)

Verbatim from official advanced config:

> "base_url = \"http://proxy.example.com\""

```toml
model = "gpt-6.1-sol"
model_provider = "proxy"
[model_providers.proxy]
name = "OpenAI using LLM proxy"
base_url = "http://proxy.example.com"
env_key = "OPENAI_API_KEY"
```

### `model_providers.<id>` keys (CONFIRMED)

Source: https://learn.chatgpt.com/docs/config-file/config-reference

| Key                      | Meaning (verbatim)                                                |
| ------------------------ | ----------------------------------------------------------------- |
| `name`                   | "Display name for a custom model provider."                       |
| `base_url`               | "API base URL for the model provider."                            |
| `env_key`                | "Environment variable supplying the provider API key."            |
| `wire_api`               | "Protocol used by the provider."                                  |
| `query_params`           | "Extra query parameters appended to provider requests."           |
| `http_headers`           | "Static HTTP headers added to provider requests."                 |
| `env_http_headers`       | "HTTP headers populated from environment variables when present." |
| `request_max_retries`    | "Retry count for HTTP requests to the provider (default: 4)."     |
| `stream_max_retries`     | "Retry count for SSE streaming interruptions (default: 5)."       |
| `stream_idle_timeout_ms` | "Idle timeout for SSE streams in milliseconds (default: 300000)." |
| `requires_openai_auth`   | "The provider uses OpenAI authentication (defaults to false)."    |

Related top-level: `model` — "Model to use"; `model_provider` — "Provider id from `model_providers` (default: `openai`)."

### `wire_api` — IMPORTANT correction

Docs: "`responses` is the only supported value, and it is the default when omitted."

**Tested locally on 0.172.0 — `wire_api = "chat"` is REJECTED:**

```
$ codex doctor -c 'model_providers.myprovider.wire_api="chat"'
✗ config  config could not be loaded
  error   invalid data
```

Same for a bogus value. So: **use `wire_api = "responses"`.**
Your proxy MUST speak the OpenAI **Responses API** (`POST {base_url}/responses`),
not Chat Completions. This is the single biggest compatibility risk.

### Alternative: no new provider at all

> "set `openai_base_url` in `config.toml` instead of defining a new provider."

```toml
openai_base_url = "https://us.api.openai.com/v1"
```

> `openai_base_url` — "Base URL override for the built-in `openai` model provider."

Simpler (one line, no provider table), but keeps built-in `openai` semantics/auth.
Custom provider is preferred for control (`requires_openai_auth = false`).

### Reserved provider IDs (CONFIRMED)

`openai`, `ollama`, `lmstudio`, `amazon-bedrock`, `amazon-bedrock-runtime`, `gcp`
cannot be redefined. Use a custom id like `myprovider` / `proxy`.

### Config layers & precedence (CONFIRMED, highest first)

1. CLI flags and `-c` / `--config` overrides
2. Project `.codex/config.toml` (nearest to cwd wins, **trusted projects only**)
3. Profile file `~/.codex/<profile>.config.toml` via `--profile`
4. User `~/.codex/config.toml`
5. Cloud-managed defaults
6. System `/etc/codex/config.toml` (Unix)
7. Built-in defaults

Enforced org policy lives separately in `requirements.toml`
(`allow_managed_hooks_only = true` is only valid there).

### Project config CANNOT set provider keys (CONFIRMED)

> "Codex ignores the following keys in project-local" config — including
> `openai_base_url`, `model_provider`, `model_providers` — with a startup warning.

Verified locally: a project `.codex/config.toml` with `model_provider = "openai"`
was ignored; doctor still reported `myprovider`.
**Consequence: provider config must go in the USER layer (`~/.codex/config.toml`).**

### Auth (CONFIRMED)

- `env_key = "OPENAI_API_KEY"` → bearer token from that env var.
- `auth.json` at `$CODEX_HOME/auth.json` (file backend/fallback); keyring also supported.
  `cli_auth_credentials_store = file | keyring | auto | ephemeral`.
- `codex login --with-api-key` reads key from stdin:
  `printenv OPENAI_API_KEY | codex login --with-api-key`
- `requires_openai_auth = false` → provider auth comes from `env_key`, not ChatGPT login.
- Doctor confirms: "auth is provided by the active model provider".
- `[model_providers.<id>.auth]` (command-backed token) is **mutually exclusive** with
  `env_key`, `experimental_bearer_token`, `requires_openai_auth`.

Precedence when both exist: provider `env_key` is used for a custom provider;
`auth.json`/ChatGPT login applies to the built-in `openai` provider. Not documented
as a single ordered rule — **ASSUMED / NEEDS TESTING** for the mixed case.

### CODEX_HOME (CONFIRMED)

> "Codex stores its local state under `CODEX_HOME` (defaults to `~/.codex`)."

### Verification (CONFIRMED working)

```bash
codex doctor          # shows model, provider, wire API, auth env, reachability
codex exec --skip-git-repo-check "say hi"
```

Local doctor output proving routing:

```
model                 gpt-6.1-sol · myprovider
wire API              responses
provider auth env var OPENAI_API_KEY (present)
myprovider API inference URL http://127.0.0.1:8788/v1/<redacted> reachable (HTTP 405)
myprovider API route probe http://127.0.0.1:8788/v1/<redacted> route exists (HTTP 200)
```

`codex exec` returned a real completion → full round trip through the proxy works.

## Complications

1. **`responses` only** — proxy must implement the Responses API shape.
2. `base_url` should include the `/v1` suffix; requests append `/responses`.
3. Project-level config is useless for provider routing (ignored by design).
4. Docs restructured: `docs/config.md` in the repo is now a stub; real docs at
   `developers.openai.com/codex/*` → `learn.chatgpt.com/docs/config-file/*`.
5. `wire_api` "chat" no longer exists — older blog posts are wrong.

## Sources

- https://developers.openai.com/codex/config-advanced
- https://developers.openai.com/codex/config-reference
- https://developers.openai.com/codex/config-basic
- https://learn.chatgpt.com/docs/config-file/config-reference
- Local empirical testing on codex-cli 0.172.0
