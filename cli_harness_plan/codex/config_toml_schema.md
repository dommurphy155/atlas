# `model_providers` — Exact TOML Reference

CONFIRMED from https://learn.chatgpt.com/docs/config-file/config-reference and
`/config-advanced`, plus empirical tests on 0.172.0.

## Minimal working block (verified locally)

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

## Full key set

```toml
[model_providers.<id>]
name = "Display Name"
base_url = "https://host/v1"
env_key = "OPENAI_API_KEY"
wire_api = "responses"            # ONLY accepted value
requires_openai_auth = false
query_params = { key = "value" }
http_headers = { "X-Example-Header" = "example-value" }
env_http_headers = { "X-Example-Features" = "EXAMPLE_FEATURES" }
request_max_retries = 4
stream_max_retries = 5
stream_idle_timeout_ms = 300000
supports_standalone_web_search = false
```

## Auth variants (mutually exclusive)

```toml
# A. env var (use this)
env_key = "OPENAI_API_KEY"

# B. command-backed bearer
[model_providers.proxy.auth]
command = "/usr/local/bin/fetch-codex-token"
args = ["--audience", "codex"]
timeout_ms = 5000
refresh_interval_ms = 300000
```

> "Don't combine `[model_providers.<id>.auth]` with `env_key`" —
> exclusion list: `env_key`, `experimental_bearer_token`, `requires_openai_auth`.
> Auth command "receives no `stdin`", "must print the token to stdout".

## Built-in provider override (no new table)

```toml
openai_base_url = "http://127.0.0.1:8788/v1"
model_provider = "openai"
```

## Profiles

```toml
# ~/.codex/config.toml  (base)
# ~/.codex/edge.config.toml  (overlay, used via --profile edge)
```

## Gateway OAuth

```toml
[model_providers.<id>.gateway_oauth]
# authorization + token URLs + public client ID
# device_authorization_url for device-code over SSH
```

## Azure-style full tuning (docs example shape)

```toml
[model_providers.azure]
name = "Azure"
base_url = "https://<res>.openai.azure.com/openai"
query_params = { "api-version" = "2025-04-01-preview" }
wire_api = "responses"
request_max_retries = 4
stream_max_retries = 5
stream_idle_timeout_ms = 300000
```

## Reserved IDs — cannot redefine

`openai`, `ollama`, `lmstudio`, `amazon-bedrock`, `amazon-bedrock-runtime`, `gcp`

## Local/OSS selection

`--oss --local-provider <id>`, or `oss_provider = "ollama"` / `"lmstudio"`.

## Validation behaviour

Bad key or bad `wire_api` → `codex doctor` fails with
`✗ config could not be loaded · error invalid data`. The whole config is refused,
so a typo takes down Codex entirely — hence the backup step.
