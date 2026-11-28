# Open Questions / Needs Testing

Items I could not confirm from official docs or from this Linux box.

## 1. Mixed-credential precedence — HIGH

When a custom provider has `env_key = "OPENAI_API_KEY"` **and** `~/.codex/auth.json`
exists (ChatGPT login), which wins?

- Observed: doctor says "auth is provided by the active model provider" and
  "provider auth env var OPENAI_API_KEY (present)".
- No published ordered rule for the mixed case.
- Test: create `auth.json` via `codex login`, then run with a wrong `OPENAI_API_KEY`
  and see whether the request still succeeds.

## 2. Windows paths — MEDIUM

`%USERPROFILE%\.codex\config.toml` assumed. Is there a system layer on Windows?
Is `CODEX_HOME` with backslashes handled? Untested.

## 3. Does the proxy speak Responses API? — RESOLVED

`POST /v1/responses` → **200**; bogus path `/v1/nonexistent-xyz` → **404**.
So the Responses route genuinely exists (not a catch-all).
`POST /v1/chat/completions` also 200 — proxy serves both; Codex uses `responses`.
A minimal `{model,input,stream}` body returned 500 (incomplete request shape).
`codex doctor` reports `route probe ... route exists (HTTP 200)`.
**Conclusion: proxy is Responses-capable. Blocker cleared.**

## 4. `wire_api` historical values

Docs say `responses` only. Older codex versions accepted `"chat"`. Which version
removed it? Matters if the fleet is not uniformly 0.172.0.

## 5. app-server daemon staleness — LOW

Daemon runs 0.160.1 vs CLI 0.172.0. Does a config change propagate to the
running daemon without restart?

## 6. `openai_base_url` + custom provider interaction

Can both be set? Which wins for the built-in vs custom path? Untested.

## 7. Keyring behaviour on macOS/Linux

`cli_auth_credentials_store = keyring` — does `env_key` bypass the keyring
entirely, or is the keyring still consulted?

## 8. Model id mapping

Does the proxy require a specific `model` string, or does it accept anything?
Config-time validation does not check this — only a live request reveals it.

## 9. TOML round-trip fidelity of any automated editor

If the harness edits config programmatically, does the chosen TOML library
preserve comments and key order? Needs a spike before automating.
