# Plan: Route Codex CLI through http://127.0.0.1:8788

## Goal

Codex sends inference requests to the local proxy with dummy key
`sk-or-v1-atlas-dummy-key`. No Atlas files touched. Config only.

## Target file

`~/.codex/config.toml` (user layer — the only layer allowed to set provider keys).

## Minimal change set

### Required (3 edits)

1. Top-level `model_provider = "<id>"` → id of the proxy provider (e.g. `myprovider`).
2. `[model_providers.<id>]` table with:
   - `name` — display string
   - `base_url = "http://127.0.0.1:8788/v1"` ← note `/v1` suffix
   - `env_key = "OPENAI_API_KEY"`
   - `wire_api = "responses"` ← only accepted value
   - `requires_openai_auth = false`
3. Export the key: `OPENAI_API_KEY=sk-or-v1-atlas-dummy-key`
   (or persist via `codex login --with-api-key`).

### Leave untouched

- `model`, `model_reasoning_effort`, `approval_policy`, `sandbox_mode`,
  `service_tier`, `[projects.*]`, `[tui*]`, `[notice.*]`, `[mcp_servers.*]`,
  any other `[model_providers.*]` blocks, `[profiles.*]`.

## Target end state (shape)

```toml
model = "<existing model>"
model_provider = "myprovider"

[model_providers.myprovider]
name = "Local Proxy"
base_url = "http://127.0.0.1:8788/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"
requires_openai_auth = false
```

## Steps

1. Read `~/.codex/config.toml`; record existing provider id + model.
2. Back up (see `backup_and_rollback.md`).
3. Apply edits with a TOML-preserving, surgical text edit — no full reformat.
4. `export OPENAI_API_KEY=sk-or-v1-atlas-dummy-key`.
5. Verify: `codex doctor` then `codex exec --skip-git-repo-check "say hi"`.
6. Confirm doctor shows the proxy base_url + `wire API responses` + reachable.
7. Report. Stop.

## Fallback if `responses` unsupported by proxy

Switch to `openai_base_url = "http://127.0.0.1:8788/v1"` + `model_provider = "openai"`
— still Responses API, but fewer knobs. If the proxy only speaks Chat Completions,
Codex 0.172.0 cannot use it (`wire_api="chat"` rejected). Proxy must be fixed.

## Rollback

Restore backup file, unset `OPENAI_API_KEY` if newly added. See rollback doc.
