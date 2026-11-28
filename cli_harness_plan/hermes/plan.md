# Plan: route Hermes through `http://127.0.0.1:8788`

## Goal

Hermes sends inference requests to `http://127.0.0.1:8788/v1` with the dummy key
`sk-or-v1-atlas-dummy-key`. Config only. No Atlas files. No code.

## What is already true (do not redo)

**CONFIRMED (local)** — the default profile is _already_ routed:

```yaml
# /root/.hermes/config.yaml:1-7
model:
  default: claude-opus-5
  provider: custom
  base_url: http://127.0.0.1:8788/v1
  api_key: ${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}
  context_length: 300000
```

and `/root/.hermes/.env:496` holds `HERMES_CUSTOM_127_0_0_1_8788_API_KEY=sk-atlas-dummy`.

So the **only delta** for the default profile is the key value:
`sk-atlas-dummy` → `sk-or-v1-atlas-dummy-key`.

Everything below is about doing that without waking the rest of the install.

## The change set

### Required (default profile)

1. `/root/.hermes/.env` line 496 — set
   `HERMES_CUSTOM_127_0_0_1_8788_API_KEY=sk-or-v1-atlas-dummy-key`
2. Nothing else. `model.base_url` is already correct; `provider: custom` is already correct.

### Optional but recommended (consistency)

3. Add a `providers:` twin and move off the legacy list, clearing the `hermes doctor` warning:

```yaml
providers:
  local-8788:
    api: http://127.0.0.1:8788/v1
    key_env: HERMES_CUSTOM_127_0_0_1_8788_API_KEY
    transport: chat_completions
    default_model: claude-opus-5
    discover_models: true
```

then `model.provider: custom:local-8788` (or keep `custom` — the bare route still resolves via
`model.base_url`). **ASSUMED / NEEDS TESTING** — see `open_questions.md` §1.

### Per-profile (only if the other 8 must also change)

Each of `alt, atlas, coder, debugger, ops, product, quinn, researcher, sentinel` has its own
`config.yaml` with `base_url: http://127.0.0.1:8788/v1` but **three different key styles**:

| Style                                     | Profiles                             | Action                                                             |
| ----------------------------------------- | ------------------------------------ | ------------------------------------------------------------------ |
| `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` | atlas, ops, product, quinn, sentinel | change the **default** `.env` (shared) or add a per-profile `.env` |
| literal `sk-atlas-dummy`                  | alt                                  | edit that profile's `config.yaml`                                  |
| literal `atlas-local`                     | coder, debugger, researcher          | edit that profile's `config.yaml`                                  |

**CONFIRMED (local)** — per-profile `.env` files exist but contain only the commented
`.env.example` template (no active assignments), so the `${VAR}` profiles resolve against the
**default** `/root/.hermes/.env`.

## Steps

1. **Record state** — `hermes status`, `hermes config get model --json`, `hermes auth list`,
   `cp /root/.hermes/config.yaml` and `.env` aside (see `backup_and_rollback.md`).
2. **Check for a managed layer** — `ls /etc/hermes`. If present, stop: a pinned `model.*` would
   override the change and `hermes config set` would refuse.
3. **Edit `.env` line 496 only** — one-line replacement, no reformatting, no reordering.
4. **Verify resolution** — `hermes config get model --json` must show the new key masked
   (`sk-o...-key` shape) and `base_url` unchanged.
5. **Verify routing** — `hermes doctor` (no _new_ warnings) + one real turn, then check
   `~/.hermes/logs/agent.log` for `provider=custom base_url=http://127.0.0.1:8788/v1`.
6. **Clear pool poisoning if it appears** — `hermes auth list` must not show
   `custom:local-(127.0.0.1:8788)` as `exhausted`; if it does,
   `hermes auth reset custom:local-(127.0.0.1:8788)`.
7. **Stop.** Do not touch the other 8 profiles, `config.toml`, the gateway, or the proxy.

## Target end state

```yaml
# /root/.hermes/config.yaml (unchanged)
model:
  default: claude-opus-5
  provider: custom
  base_url: http://127.0.0.1:8788/v1
  api_key: ${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}
  context_length: 300000
```

```
# /root/.hermes/.env:496 (changed)
HERMES_CUSTOM_127_0_0_1_8788_API_KEY=sk-or-v1-atlas-dummy-key
```

## Why not the alternatives

| Alternative                                   | Verdict                                                                                                                                                                                                                                   |
| --------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `OPENAI_BASE_URL=…:8788` + `OPENAI_API_KEY=…` | **CONFIRMED (doc)** only honoured for `provider: openai-api`. Would also lose `transport` / `discover_models` / `extra_headers`. Wrong route.                                                                                             |
| `OPENAI_API_BASE`                             | **Not a Hermes variable.** Only in tests.                                                                                                                                                                                                 |
| `ANTHROPIC_BASE_URL`                          | Real, but Anthropic-wire only; would flip `api_mode` to `anthropic_messages`.                                                                                                                                                             |
| `~/.hermes/config.toml`                       | **Inert.** Not read.                                                                                                                                                                                                                      |
| `hermes config set model.api_key sk-or-…`     | Writes `HERMES_MODEL_API_KEY` into `.env` and rewrites `model.api_key` to `${HERMES_MODEL_API_KEY}` — a **different variable name** than the one already wired. Two variables, one endpoint, confusing. Prefer editing the existing line. |
| `hermes model` wizard                         | Interactive; **CONFIRMED (doc)** it prompts for base URL, key, model and rewrites the block. Fine, but non-scriptable and it may re-discover models.                                                                                      |

## Rollback

One line. See `backup_and_rollback.md`.
