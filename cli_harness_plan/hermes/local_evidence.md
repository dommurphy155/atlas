# Local evidence: Hermes on this box

Everything here is **CONFIRMED (local)** — read directly off the filesystem or command output.
No official doc involved. Paths cited so you can re-verify.

## Identity

```
$ hermes --version
Hermes Agent v0.23.4 (2026.9.24) · stable · local 8fc037444731
Install directory: /usr/local/lib/hermes-agent
Install method: git
Python: 3.14.9
OpenAI SDK: 2.54.0
```

```
$ cat /root/.local/bin/hermes
#!/bin/sh
exec /usr/local/lib/hermes-agent/.hermes/bin/hermes "$@"
```

```
$ git -C /usr/local/lib/hermes-agent remote -v
origin  git@github.com:NousResearch/hermes-agent.git (fetch/push)

$ cat /usr/local/lib/hermes-agent/install-stamp.json
{ "schemaVersion": 2, "commit": "8fc037444731…", "source": "git",
  "updateMechanism": "self", "baseVersion": "0.23.4", "dirty": false }
```

Not npm: `npm ls -g` lists `@openai/codex`, `openclaw`, `opencode-ai`, `atlas-proxy@0.0.7`, … —
no `hermes-agent`. The repo's `package.json` is a private build manifest
(`"name": "hermes-agent"`, `"version": "1.0.0"`).

## The routing config (already live)

`/root/.hermes/config.yaml:1-7`

```yaml
model:
  default: claude-opus-5
  provider: custom
  base_url: http://127.0.0.1:8788/v1
  api_key: ${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}
  context_length: 300000
```

`/root/.hermes/config.yaml:434-445` (legacy list form)

```yaml
custom_providers:
  - name: Local (127.0.0.1:8788)
    base_url: http://127.0.0.1:8788/v1
    key_env: HERMES_CUSTOM_127_0_0_1_8788_API_KEY
    model: claude-opus-5
    models:
      claude-opus-5: {}
      claude-opus-5[1m]: {}
      claude-sonnet-5: {}
      claude-sonnet-5[1m]: {}
      claude-haiku-4-5: {}
      nvidia/nemotron-3-ultra-550b-a55b:free: {}
    models_discovered: true
```

`/root/.hermes/.env:496`

```
HERMES_CUSTOM_127_0_0_1_8788_API_KEY=sk-atlas-dummy
```

(also `:495` → `HERMES_CUSTOM_127_0_0_1_18788_API_KEY`, a second endpoint on port 18788 that
**nothing is listening on** — `ss -ltn` shows no 18788.)

Resolved:

```
$ hermes config get model --json
{"default": "claude-opus-5", "provider": "custom",
 "base_url": "http://127.0.0.1:8788/v1",
 "api_key": "sk-a...ummy", "context_length": 300000}

$ hermes status
  Model:        claude-opus-5
  Provider:     custom
  Providers:    Nous Portal, OpenAI API, NVIDIA NIM, xAI, Local (127.0.0.1:8788)
  Gateway:      ✓ running
  Platforms:    Telegram, webhook
```

## The inert decoy

`/root/.hermes/config.toml` (171 bytes):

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

It says `anthropic/claude-sonnet-4`. Hermes resolves `claude-opus-5`. Therefore it is not read.
`/root/.hermes/config.toml.bk` is the same size — also inert.

## Credential pool state

```
$ hermes auth list
anthropic (1 credentials):
  #1  ANTHROPIC_API_KEY    api_key id=597ed7 priority=0 env:ANTHROPIC_API_KEY

custom:local-(127.0.0.1:8788) (1 credentials):
  #1  model_config         api_key id=a0d7c5 priority=0 model_config auth failed (401) (re-auth may be required) ←

nvidia (1 credentials):
  #1  NVIDIA_API_KEY       api_key id=bbdb78 priority=0 env:NVIDIA_API_KEY ←

openai-api (1 credentials):
  #1  OPENAI_API_KEY       api_key id=1cb9d1 priority=0 env:OPENAI_API_KEY ←

xai (1 credentials):
  #1  XAI_API_KEY          api_key id=ca97ac priority=0 env:XAI_API_KEY ←
```

`/root/.hermes/auth.json` → `credential_pool["custom:local-(127.0.0.1:8788)"][0]`:

```
base_url: http://127.0.0.1:8788/v1
last_status: exhausted
last_error_code: 401
last_error_message: User not found.
failure_reason: auth
request_count: 17
secret_fingerprint: <23 chars>
```

Also `providers.nous.inference_base_url = https://inference-api.nousresearch.com/v1`,
`last_auth_error.reason = credential_pool_refresh_failure`, `relogin_required: true`,
`active_provider: None`.

## Profiles — 9, all on the proxy

```
$ ls /root/.hermes/profiles
alt  atlas  coder  debugger  ops  product  quinn  researcher  sentinel
```

| Profile    | `model.default`                     | `model.api_key`                           |
| ---------- | ----------------------------------- | ----------------------------------------- |
| alt        | `nemotron-3-ultra-550b-a55b:free`   | `sk-atlas-dummy` (literal)                |
| atlas      | `nvidia/nemotron-3.5-super-vl:free` | `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` |
| coder      | `nemotron-3-ultra-550b-a55b:free`   | `atlas-local` (literal)                   |
| debugger   | `nemotron-3-ultra-550b-a55b:free`   | `atlas-local` (literal)                   |
| ops        | `nvidia/nemotron-3.5-super-vl:free` | `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` |
| product    | `nvidia/nemotron-3.5-super-vl:free` | `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` |
| quinn      | `nvidia/nemotron-3.5-super-vl:free` | `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` |
| researcher | `nemotron-3-ultra-550b-a55b:free`   | `atlas-local` (literal)                   |
| sentinel   | `nvidia/nemotron-3.5-super-vl:free` | `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` |

All 9: `provider: custom`, `base_url: http://127.0.0.1:8788/v1`, `context_length: 300000`,
`_config_version: 54`.

Per-profile `.env` files exist but contain only the commented `.env.example` template — no active
assignments. So the `${VAR}` profiles read the **default** `/root/.hermes/.env`.

## Ports and processes

```
$ ss -ltn | grep -E "8788|8644|8080"
LISTEN 127.0.0.1:8080   (dashboard)
LISTEN 127.0.0.1:8644   (gateway)
LISTEN 127.0.0.1:8788   (atlas-proxy — python, pid 781663)
```

```
$ ps aux | grep 781294
/root/.hermes/cache/scratch/atlas-v7/.atlas/install/0.0.7/.venv/bin/python -m dashboard.api.main
```

The 8788 listener is a separate Python process from the Hermes gateway — Hermes is a **client** of
it, not the host.

## Proxy behaviour (permissive)

```
$ curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8788/v1/models
200
$ curl -s -o /dev/null -w "%{http_code}" -H "Authorization: Bearer sk-or-v1-atlas-dummy-key" \
    http://127.0.0.1:8788/v1/models
200
$ curl -s -o /dev/null -w "%{http_code}" -X POST \
    -H "Authorization: Bearer sk-or-v1-atlas-dummy-key" -H "Content-Type: application/json" \
    -d '{"model":"claude-opus-5","messages":[{"role":"user","content":"hi"}],"max_tokens":5}' \
    http://127.0.0.1:8788/v1/chat/completions
200
```

`/v1/models` returns a real listing (`claude-opus-5`, `claude-opus-5[1m]`, …) with no auth at all.

## Log evidence of the live route

`~/.hermes/logs/errors.log` (tail):

```
agent.conversation_loop: API call failed (attempt 1/3) error_type=RateLimitError
  thread=bg-review:… provider=custom base_url=http…
agent.conversation_loop: API call failed (attempt 1/3) error_type=APIConnectionError
  thread=hermes-gateway_1165:… provider=cust…
agent.conversation_loop: API call failed (attempt 2/3, not retryable) error_type=AuthenticationError
  thread=hermes-gateway_1165:…
```

`provider=custom` + a `base_url` on 8788 is printed per attempt. This is the ground-truth signal
for "which route did this turn actually use".

## Environment

```
OPENAI_API_KEY=<set, redacted>
ANTHROPIC_BASE_URL=http://127.0.0.1:8788
ANTHROPIC_AUTH_TOKEN=atlas_sk-or
```

No `OPENAI_BASE_URL`, no `HERMES_HOME` in the shell. The gateway unit sets
`Environment="HERMES_HOME=/root/.hermes"` itself.

## Doctor output (baseline warnings)

```
⚠ Legacy custom_providers entry 'Local (127.0.0.1:8788)' has no providers: twin
⚠ Nous Portal auth (not logged in)
⚠ OpenAI Codex auth (not logged in)
⚠ MiniMax OAuth (not logged in)
⚠ xAI OAuth (not logged in)
✓ Config version up to date (v54)
✓ No deprecated config keys or env vars
```

## Not present

- `/etc/hermes` — **absent**, so no managed scope.
- `~/.hermes/hermes-agent` — absent (code is in `/usr/local/lib/hermes-agent`).
- Any `hermes.yaml` / `.hermes.yaml` project config anywhere under `/root` (searched, none).

## Directory size note

`/root/.hermes` is ~2.3 GB (`state.db` 2.2 GB, WAL mode). `state-snapshots/` holds one entry
(`20260821-050801-pre-update`). `backups/config/` holds many `config.yaml.<reason>.<timestamp>`
copies. `backups/` also holds `config.yaml.bak.<epoch>.bak` files and `settings.json.bak`.
