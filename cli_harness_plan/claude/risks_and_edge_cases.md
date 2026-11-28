# Risks & edge cases

## Critical

**1. Project-level `env` outranks user-level.** (CONFIRMED)
Precedence is managed > `--settings` > `.claude/settings.local.json` > `.claude/settings.json` > `~/.claude/settings.json`. An `env` block is an ordinary key, so a project file that sets `ANTHROPIC_BASE_URL` beats your user file. On this box `/root/atlas/.claude/settings.local.json` sets only `permissions`, so no conflict today — but any cloned repo could silently redirect the harness. Mitigation: run the harness with `CLAUDE_CONFIG_DIR=<isolated>` and/or `--setting-sources user`.

**2. A stray `ANTHROPIC_API_KEY` silently wins over the subscription.** (CONFIRMED)
It outranks `apiKeyHelper`, OAuth token, profiles, and the `/login` subscription once approved. In interactive mode it needs a one-time approval; **if that approval was previously declined, the key is ignored with no prompt at all**, and the cached decision lives in `~/.claude.json.customApiKeyResponses.approved` (live here: `{"approved":[],"rejected":["xample999999999999AA"]}`). Fix: `unset ANTHROPIC_API_KEY`, or `/config` → "Use custom API key". Note the toggle only appears while the variable is set.

**3. Never put the token in a committed settings file.** (CONFIRMED, the doc's own WARNING)
`.claude/settings.json` is checked in. Use `~/.claude/settings.json` or `.claude/settings.local.json`.

**4. `~/.claude.json` corruption is fatal for `-p`.** (CONFIRMED)
An unparseable `~/.claude.json` makes `claude -p` exit. Atlas harness runs are non-interactive — back this file up before anything else.

## High

**5. Credential-in-wrong-header → `401`.** (CONFIRMED)
`ANTHROPIC_AUTH_TOKEN` → `Authorization: Bearer`; `ANTHROPIC_API_KEY` → `x-api-key`; `apiKeyHelper` → both. The doc's default when unsure is `ANTHROPIC_AUTH_TOKEN`. Atlas must accept whichever header the harness sends — verify the proxy reads `Authorization: Bearer`.

**6. Provider variables outrank everything.** (CONFIRMED)
`CLAUDE_CODE_USE_BEDROCK` / `_VERTEX` / `_FOUNDRY` sit at position 1 of the auth precedence, above the auth token. A stale export from a shell profile will route around Atlas entirely. You cannot _unset_ a variable from a settings file — set it to `""` in the `env` block; Claude Code treats empty as unset for provider selection (subprocesses still inherit the empty string).

**7. Shell env is read at startup only.** (CONFIRMED)
Exporting the vars and then editing settings won't retro-apply. Settings-file `env` re-applies on save for user/managed/`--settings`, and after workspace trust for project/local. A feature that reads its variables once at startup (OpenTelemetry, etc.) keeps the old value until relaunch. Always restart to be unambiguous.

**8. Settings files are strict JSON.** (CONFIRMED)
No `//` comments, no trailing commas. A schema-rejected value produces a `Settings Error` dialog interactively, or a silent skip with a stderr note under `-p`. `permissions`/`hooks`/`env` written into `~/.claude.json` are **ignored** — a classic wrong-file mistake.

## Medium

**9. Remote Control, voice dictation, fast mode, `/feedback`, server-managed policy all degrade.** (CONFIRMED) Expected behind a custom base URL. `claude doctor` names what blocks Remote Control.

**10. `availableModels` + `enforceAvailableModels` are set in this box's user settings.** (CONFIRMED, live) If Atlas serves model IDs outside that allowlist, selection is constrained and **Default** is remapped to the first available entry. Check `availableModels` before assuming a model failure is the proxy's fault.

**11. Model IDs the client doesn't recognise.** (ASSUMED) Unknown IDs can disable effort levels / extended thinking, and `CLAUDE_CODE_MAX_OUTPUT_TOKENS` defaults to 32000 with a 128000 cap for unresolvable IDs. `CLAUDE_CODE_ALWAYS_ENABLE_EFFORT=1` forces the effort parameter through.

**12. Request fields the upstream rejects.** (CONFIRMED) `400 … Extra inputs are not permitted` / `context_management` → `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`. `400 … Input tag 'adaptive' found` → upstream too old for adaptive reasoning; `CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING=1` on Opus/Sonnet 4.6. `CLAUDE_CODE_DISABLE_THINKING=1` omits `thinking` entirely for proxy compatibility.

**13. Gateway's own context limit.** (CONFIRMED) If Atlas enforces a smaller window and rewrites the error, Claude Code won't auto-compact. Set `CLAUDE_CODE_AUTO_COMPACT_WINDOW` (clamped to ≥100000) and `CLAUDE_CODE_MAX_OUTPUT_TOKENS`.

**14. WAF / body inspection.** (CONFIRMED) Prompts contain XML-ish tags and code that trip XSS body rules — a short curl passes while a real session 403s. Relevant only if Atlas sits behind a proxy.

**15. TLS.** (CONFIRMED) If the proxy uses a self-signed cert, `NODE_EXTRA_CA_CERTS=<bundle>`; `CLAUDE_CODE_CERT_STORE` selects `bundled`/`system` CAs. Plain `http://127.0.0.1:8788` sidesteps this.

## Low / platform

**16. Windows paths.** (CONFIRMED) `~/.claude` = `%USERPROFILE%\.claude`; managed = `C:\Program Files\ClaudeCode\managed-settings.json`; the legacy `C:\ProgramData\ClaudeCode\...` is **not** read. `apiKeyHelper` runs through `cmd`. In a settings `env` block, escape backslashes (`C:\\scripts\\x.ps1`). PowerShell sets `$env:VAR`; that persists for the window.

**17. macOS.** (CONFIRMED) Credentials live in the Keychain; a locked Keychain over SSH falls back to `~/.claude/.credentials.json` `0600`. Managed path is `/Library/Application Support/ClaudeCode/`.

**18. WSL.** (CONFIRMED) `/etc/claude-code` is user-writable; Windows policy can stand above it depending on `wslInheritsWindowsSettings`.

**19. `CLAUDE_CONFIG_DIR` is ignored in project/local settings.** (CONFIRMED) Set it in the shell, user settings, or managed settings; absolute path only inside a settings file.

**20. Background agents don't reliably inherit shell exports.** (CONFIRMED) Supervisor-hosted background sessions need the settings-file `env` route. Relevant if the harness spawns background agents.

**21. Concurrent sessions.** (ASSUMED) Multiple `claude` processes editing `~/.claude/settings.json` / `~/.claude.json` can clobber each other; `~/.claude/sessions/` holds per-session lock files. Serialize config writes in the harness.

**22. Auto-updates can change behaviour under you.** (CONFIRMED) `DISABLE_AUTOUPDATER=1` stops background updates (`claude update` still works); `DISABLE_UPDATES` blocks both. `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` disables auto-updates plus telemetry, error reporting, `/feedback`, release notes, PR badges, availability checks and feature-flag fetching — note **any** non-empty value counts, including `0`.

## Do-not-touch list

`permissions`, `hooks`, `disableAllHooks`, `allowManagedHooksOnly`, `allowedHttpHookUrls`, `httpHookAllowedEnvVars`, `enabledPlugins`, `extraKnownMarketplaces`, `pluginConfigs`, `disableCommandPluginSources`, `sandbox`, `modelSettings`, `effortLevel`, `maxEffortLevel`, `availableModels`, `enforceAvailableModels`, `outputStyle`, `theme`, `editorMode`, `language`, `sandbox.*`, `~/.claude.json` (MCP servers, trust, account), `.mcp.json`, `CLAUDE.md` / `~/.claude/CLAUDE.md` / `rules/`, `~/.claude/plugins/`, `~/.claude/agents|skills|commands/`.

Only `env.ANTHROPIC_BASE_URL` and `env.ANTHROPIC_AUTH_TOKEN` change.
