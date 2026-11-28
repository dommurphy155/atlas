# Claude Code → Atlas proxy: research findings

Scope: how `@anthropic-ai/claude-code` (native installer, v2.1.332 on this box) is detected, configured, and pointed at a local proxy at `http://127.0.0.1:8788` with a dummy key.

Legend: **CONFIRMED** = verified against official docs (URL cited) or against the live install on this machine. **ASSUMED** = inference, not yet tested.

Primary sources (all CONFIRMED):

- https://code.claude.com/docs/en/settings
- https://code.claude.com/docs/en/settings-reference
- https://code.claude.com/docs/en/env-vars
- https://code.claude.com/docs/en/claude-directory
- https://code.claude.com/docs/en/authentication
- https://code.claude.com/docs/en/managed-settings
- https://code.claude.com/docs/en/llm-gateway-connect
- https://code.claude.com/docs/en/llm-gateway
- https://code.claude.com/docs/en/debug-your-config
- https://code.claude.com/docs/en/cli-reference

Note: `docs.claude.com/en/docs/claude-code/*` now 301-redirects to `code.claude.com/docs/en/*`. Use the new URLs.

---

## 1. The whole answer in one block

**CONFIRMED.** The minimal, sufficient configuration is exactly two env vars in the `env` block of `~/.claude/settings.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8788",
    "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-atlas-dummy-key"
  }
}
```

That is the entire change. Nothing else in the file needs to move.

This is verbatim the shape the official gateway doc gives (https://code.claude.com/docs/en/llm-gateway-connect, "Set in a settings file"):

> ```json
> {
>   "env": {
>     "ANTHROPIC_BASE_URL": "https://llm-gateway.example.com",
>     "ANTHROPIC_AUTH_TOKEN": "sk-gateway-key"
>   }
> }
> ```

And the settings reference uses a proxy base URL as its own canonical `env` example (https://code.claude.com/docs/en/settings-reference, `env`):

> This example turns off automatic compaction and routes API requests through a proxy:
>
> ```json
> {
>   "env": {
>     "DISABLE_AUTO_COMPACT": "1",
>     "ANTHROPIC_BASE_URL": "https://proxy.example.com"
>   }
> }
> ```

**This machine is already configured this way** (CONFIRMED, live): `/root/.claude/settings.json` `env` currently holds
`{"ANTHROPIC_BASE_URL": "http://127.0.0.1:8788", "ANTHROPIC_AUTH_TOKEN": "atlas_sk-or"}`, and `claude auth status --text` prints:

```
Auth token: ANTHROPIC_AUTH_TOKEN
Anthropic base URL: http://127.0.0.1:8788
```

The only delta for Atlas is the token value (`atlas_sk-or` → `sk-or-v1-atlas-dummy-key`).

---

## 2. Detection (CONFIRMED)

- Binary name: `claude`.
- Installed here as a **native** build: `/root/.local/bin/claude` is a symlink to `/root/.local/share/claude/versions/2.1.332` (an ELF, ~402 MB). `~/.claude.json` has `"installMethod": "native"`. `claude doctor` reports `Running: native (2.1.332)`.
- `claude --version` → `2.1.332 (Claude Code)`.
- npm global on this box does **not** ship `@anthropic-ai/claude-code` (`npm ls -g` shows codex, atlas-proxy, etc. but no claude-code). So an npm-based detection check alone would produce a false negative here.
- `claude doctor` is the authoritative health check: prints install method, path, settings validation, API connectivity, Remote Control eligibility. Read-only, no session. **CONFIRMED working.**

Full detail in `detection.md`.

## 3. Config file locations (CONFIRMED)

Four settings files plus one state file:

| Scope                | Path                                                                                                                                                                                         | Notes                                                      |
| -------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| Managed              | `/etc/claude-code/managed-settings.json` (Linux/WSL), `/Library/Application Support/ClaudeCode/managed-settings.json` (macOS), `C:\Program Files\ClaudeCode\managed-settings.json` (Windows) | highest precedence; **absent on this box**                 |
| User                 | `~/.claude/settings.json`                                                                                                                                                                    | `%USERPROFILE%\.claude\settings.json` on Windows           |
| Shared project       | `<cwd>/.claude/settings.json`                                                                                                                                                                | committed                                                  |
| Project local        | `<cwd>/.claude/settings.local.json`                                                                                                                                                          | personal, gitignored                                       |
| State (not settings) | `~/.claude.json`                                                                                                                                                                             | account, MCP servers, trust, UI toggles — do not hand-edit |

`CLAUDE_CONFIG_DIR` relocates `~/.claude` **and** `~/.claude.json`. Full matrix in `config_paths.md`.

## 4. Base URL (CONFIRMED)

`ANTHROPIC_BASE_URL` — "Override the API endpoint to route requests through a proxy or gateway." (https://code.claude.com/docs/en/env-vars)

There is **no dedicated settings.json key** for the base URL. The only in-settings route is the `env` block. The endpoint Claude Code hits is `<ANTHROPIC_BASE_URL>/v1/messages` (CONFIRMED by the gateway doc's own verification curl).

Side effect, CONFIRMED: as of v2.1.196 Remote Control is disabled whenever `ANTHROPIC_BASE_URL` is not `api.anthropic.com`. Also: server-managed settings and org policy are not fetched (`claude doctor` on this box literally prints `Managed settings (remote): not fetched — not available with a custom ANTHROPIC_BASE_URL`).

## 5. Auth (CONFIRMED)

Precedence, highest first (https://code.claude.com/docs/en/authentication, "Authentication precedence"):

1. Cloud provider creds (`CLAUDE_CODE_USE_BEDROCK` / `_VERTEX` / `_FOUNDRY`)
2. `ANTHROPIC_AUTH_TOKEN` → `Authorization: Bearer <value>`
3. `ANTHROPIC_API_KEY` → `X-Api-Key: <value>` (interactive: one-time approval prompt; `-p`: always used)
4. `apiKeyHelper` script output (sent in **both** headers)
5. `CLAUDE_CODE_OAUTH_TOKEN`
6. Anthropic profile / WIF federation creds
7. Subscription OAuth from `/login` (`~/.claude/.credentials.json`, or macOS Keychain)

Header mapping is the practical gotcha (CONFIRMED): a credential in the wrong variable lands in a header the proxy doesn't read → `401`. If unsure, use `ANTHROPIC_AUTH_TOKEN`; the doc says so explicitly.

`ANTHROPIC_API_KEY` **beats an existing subscription login** once approved — so a stray exported key silently redirects billing. `unset ANTHROPIC_API_KEY` is the documented escape.

On this box: no `~/.claude/.credentials.json` claude.ai login (only `mcpOAuth` + `designOauth` keys), no `ANTHROPIC_API_KEY` in env, no managed settings. So `ANTHROPIC_AUTH_TOKEN` wins uncontested.

## 6. Precedence (CONFIRMED, and it is not the order people assume)

Highest → lowest:

1. Managed settings
2. Command line (`--settings <file-or-json>`)
3. Project local (`.claude/settings.local.json`)
4. Shared project (`.claude/settings.json`)
5. User (`~/.claude/settings.json`)

Env vars are **not a level in that stack**. Per-pair rules: `ANTHROPIC_MODEL` beats the `model` key from any file; `ANTHROPIC_DEFAULT_MODEL` applies only when no file sets `model`. An `env` block _is_ an ordinary key and follows the five levels — so a **project** `.claude/settings.json` `env` block outranks the **user** one.

Consequence for Atlas (CONFIRMED and important): if any project you cd into sets `ANTHROPIC_BASE_URL` in its own `.claude/settings.json`, it wins over `~/.claude/settings.json`. Currently `/root/atlas/.claude/settings.local.json` sets only `permissions`, so no conflict — but this is the #1 override hazard.

Also CONFIRMED: settings-file `env` beats a shell export of the same variable in most sessions. Lists (e.g. `permissions.allow`) **merge** across files rather than overriding.

## 7. Model selection (CONFIRMED)

- `ANTHROPIC_MODEL` env → overrides `model` setting from any file; `--model` and `/model` override both.
- `ANTHROPIC_DEFAULT_MODEL` (v2.1.236+) → only when nothing else selects a model. The `model` key outranks it.
- `ANTHROPIC_DEFAULT_OPUS_MODEL` / `_SONNET_MODEL` / `_HAIKU_MODEL` → what the aliases resolve to. `_HAIKU_MODEL` also covers background work (session titles etc.).
- `availableModels` in this box's user settings is an allowlist; `enforceAvailableModels` makes **Default** resolve inside it. A proxy serving non-Anthropic model IDs will collide with these — see `risks_and_edge_cases.md`.
- Gateway model discovery: `CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1` populates `/model` from the proxy's `/v1/models`.

## 8. Verification (CONFIRMED)

Three independent checks, cheapest first:

1. `claude auth status --text` → prints `Anthropic base URL: …` and which credential source. **Exit 0.** Verified live.
2. `claude doctor` → prints `API (custom host): answered HTTP 404 in 76 ms` and `ANTHROPIC_BASE_URL: set to a custom host`. Verified live. (404 is the expected answer from a proxy that doesn't implement `/` — it proves reachability.)
3. Direct curl to `<base>/v1/messages` with the bearer header. A `{"id":"msg_…` response, **or** an error naming an unknown model, both prove URL + credential work (the doc says so). A `401` means wrong header/variable.

In-session: `/status` shows an `Anthropic base URL` line only when the variable is set, plus `Auth token` / `API key` naming the active source. Detail in `testing.md`.

## 9. Risks (summary; full version in `risks_and_edge_cases.md`)

- Do **not** touch `permissions`, `hooks`, `enabledPlugins`, `extraKnownMarketplaces`, `pluginConfigs`, `sandbox`, `modelSettings`, `availableModels`, `effortLevel`, `outputStyle`, or `~/.claude.json`. Only `env.ANTHROPIC_BASE_URL` and `env.ANTHROPIC_AUTH_TOKEN` change.
- Never put the token in a project `.claude/settings.json` — it is committed (doc's own WARNING).
- Project-level `env` outranks user-level. Check cwd before blaming the user file.
- `ANTHROPIC_API_KEY` set anywhere in the shell silently outranks the subscription and, in interactive mode, needs a one-time approval that may have been declined and cached in `~/.claude.json.customApiKeyResponses.approved`.
- Remote Control, voice dictation, fast mode checks, `/feedback` delivery, and server-managed policy all degrade behind a custom base URL. Expected, not a fault.
- Settings files are strict JSON — no comments, no trailing commas. A broken user file is skipped (or, in `-p`, skipped with a stderr note); `~/.claude.json` corruption is fatal for `-p`.
