# Risks & Edge Cases

## CRITICAL

**1. `wire_api = "chat"` no longer exists.**
Tested on 0.172.0 — rejected with `error: invalid data`, config fails to load.
Docs: "`responses` is the only supported value."
→ The proxy **must** implement the OpenAI **Responses API** (`POST {base_url}/responses`
with `input`/`instructions` shape), not Chat Completions. Any guide mentioning
`wire_api = "chat"` or `"codex_responses"` is stale. **Highest-probability failure.**

**2. Provider keys are ignored in project config.**
`model_provider`, `model_providers`, `openai_base_url` in `.codex/config.toml`
are silently dropped (startup warning). Verified locally.
→ Edit `~/.codex/config.toml` only. A "project-scoped" fix will appear to work
and then not route.

**3. `base_url` must include `/v1`.**
Codex appends `/responses`. `http://127.0.0.1:8788` → wrong path, 404.
Local working value: `http://127.0.0.1:8788/v1`.

## HIGH

**4. TOML reformatting destroys user config.**
`~/.codex/config.toml` holds `[projects.*]` trust, `[tui*]`, `[notice.*]`,
possibly MCP servers and other providers. A naive "load → dump" rewrite drops
comments, reorders keys, and can lose tables. → Surgical text edits only.

**5. Reserved provider IDs.** `openai`, `ollama`, `lmstudio`, `amazon-bedrock`,
`amazon-bedrock-runtime`, `gcp` cannot be redefined. Use a custom id.

**6. Auth precedence is under-documented.** `env_key` vs `auth.json` vs ChatGPT
login for a _custom_ provider: doctor says "auth is provided by the active model
provider", but no single ordered rule is published. **ASSUMED / NEEDS TESTING**
in the mixed-credential case.

## MEDIUM

**7. `[model_providers.<id>.auth]` is mutually exclusive** with `env_key`,
`experimental_bearer_token`, `requires_openai_auth`. Don't mix.

**8. Docs moved.** `github.com/openai/codex/blob/main/docs/config.md` is now a
stub pointing at `developers.openai.com/codex/config-*`, which 308-redirects to
`learn.chatgpt.com/docs/config-file/*`. Old pinned doc links 404.

**9. `model` must be served by the proxy.** A model id the proxy doesn't know
yields 404/400 at request time, not config time. Config validation won't catch it.

**10. Windows paths unverified.** `%USERPROFILE%\.codex\config.toml` assumed;
no `/etc/codex` layer. **NEEDS TESTING** on Windows.

## LOW

**11. Existing broken state.** Local doctor reports duplicate rollout thread ids and
missing rollout files — pre-existing, unrelated to provider config. Don't "fix" it.

**12. `~/.codex/config.json` exists locally** but is not the provider config source
for 0.172.0. Don't edit it expecting effect.

**13. `app-server` daemon runs 0.160.1** while CLI is 0.172.0. A long-lived
daemon may hold stale config; restart it if routing seems not to apply to
IDE/app-server paths.

## Fields: change vs leave alone

| Change                         | Leave alone                            |
| ------------------------------ | -------------------------------------- |
| `model_provider` (top level)   | `model` (unless proxy needs different) |
| `[model_providers.<id>]` block | other `[model_providers.*]`            |
| `OPENAI_API_KEY` env           | `auth.json`                            |
| —                              | `[projects.*]` trust                   |
| —                              | `[tui*]`, `[notice.*]`                 |
| —                              | `approval_policy`, `sandbox_mode`      |
| —                              | `[mcp_servers.*]`, skills, hooks       |
| —                              | `requirements.toml` (managed policy)   |
