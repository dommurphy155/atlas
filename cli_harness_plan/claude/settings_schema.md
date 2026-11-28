# Settings schema — the keys that matter here

Full reference: https://code.claude.com/docs/en/settings-reference (463 KB; the published JSON schema is `https://json.schemastore.org/claude-code-settings.json`, which can lag the newest CLI releases).

## Minimal Atlas-relevant file

```json
{
  "$schema": "https://json.schemastore.org/claude-code-settings.json",
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8788",
    "ANTHROPIC_AUTH_TOKEN": "sk-or-v1-atlas-dummy-key"
  }
}
```

`$schema` is optional and only affects editor autocomplete.

## `env` — CONFIRMED verbatim

> Set environment variables for every session and for the subprocesses Claude Code starts from it. Most variables in the environment variables reference can go here…
>
> - **Scope**: Any file
> - **Type**: object mapping variable names to string values
> - **Default**: unset

Interaction with the shell:

- A value here **overwrites** the same variable exported in your shell; across settings files the highest-precedence one wins.
- Claude Desktop / self-hosted runner launch environments take precedence instead — Claude Code ignores the `env` value for a variable that environment already sets.
- To cancel a shell export, set `""`. Empty is treated as unset for provider selection; subprocesses inherit the empty value.
- `NO_COLOR` / `FORCE_COLOR` here reach only subprocesses.
- Values are plain text and reach every subprocess. No shell expansion: `~` and `$HOME` stay literal. Absolute paths only.

When applied:

- user settings, `--settings`, managed: at startup, and again in a running session when a saved change alters the merged `env`.
- project/local: after workspace trust (or at startup under `-p`, which never prompts).
- "safe" variables (model selection, timeouts, feature toggles): at startup from every file.

**Ignored in project and local settings** (partial list, CONFIRMED): `CLAUDE_CONFIG_DIR`, `CLAUDE_CODE_TMPDIR`, `HOME`, `TMPDIR`, `TMP`, `TEMP`, `XDG_*`, Windows `SystemRoot`/`ComSpec`/`ProgramData`/`LOCALAPPDATA`/`PATHEXT`/`PSModulePath`/`ProgramFiles*`, `OTEL_*` exporter/content vars, `CLAUDE_CODE_ENABLE_TELEMETRY`, `CLAUDE_CODE_OAUTH_TOKEN` and the OAuth pair, `CLAUDE_AX_*`, `CLAUDE_CODE_MESSAGING_SOCKET`/`_TOKEN`, `CLAUDE_CODE_PROCESS_WRAPPER`, `CLAUDE_CODE_SYNC_SKILLS`/`_PLUGINS`.

`ANTHROPIC_BASE_URL` and `ANTHROPIC_AUTH_TOKEN` are **not** in that list — they work from any file. (ASSUMED for `ANTHROPIC_AUTH_TOKEN` specifically; the doc only enumerates exclusions, and it is absent from them.)

## `apiKeyHelper` — CONFIRMED verbatim

> Run your own command to produce the credential Claude Code sends with model requests. Claude Code runs the command through the system shell, `/bin/sh` on macOS and Linux and `cmd` on Windows, and sends its output as both the `X-Api-Key` and `Authorization: Bearer` headers.
>
> - **Scope**: Any file · **Type**: string, a shell command line · **Default**: unset

Re-runs after the cache lifetime (`CLAUDE_CODE_API_KEY_HELPER_TTL_MS`, default 5 min), on a `401`/`403`, and before a request when the cached value is an expired JWT. From project/local settings it does not run until workspace trust is accepted. **Not needed for Atlas** — a static dummy key is fine.

## `model` and friends — CONFIRMED

| Key                      | Meaning                                                                                                                                                                                          |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `model`                  | model every new session uses. Any file. `--model` > `ANTHROPIC_MODEL` > this key. Outranks `ANTHROPIC_DEFAULT_MODEL`.                                                                            |
| `availableModels`        | allowlist constraining `/model`, `--model`, and `model`. Prefix matching by default, so `"claude-opus-5"` also permits later 5.x.                                                                |
| `enforceAvailableModels` | makes **Default** resolve inside `availableModels` (v2.1.175+). Read from managed alone when any managed settings exist.                                                                         |
| `modelSettings`          | per-model `effortLevel`, `maxEffortLevel`, `autoCompactWindow`. Resolved one model at a time; highest-precedence file that sets either the per-model or a matching top-level `effortLevel` wins. |
| `fallbackModel`          | ordered chain; whole value taken from the highest-precedence file that defines it (no merging).                                                                                                  |
| `modelPicker`            | ordered rows + replace flag; never merged; ignored in project/local (v2.1.242+).                                                                                                                 |

Env counterparts: `ANTHROPIC_MODEL` (beats `model` from any file), `ANTHROPIC_DEFAULT_MODEL` (v2.1.236+, only when nothing else selects), `ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL` (alias resolution; HAIKU also covers background work), `ANTHROPIC_CUSTOM_MODEL_OPTION{,_NAME,_DESCRIPTION,_SUPPORTED_CAPABILITIES}`.

## Auth-related keys

| Key / var                                                       | Header                  | Notes                                                                                                                                    |
| --------------------------------------------------------------- | ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `ANTHROPIC_AUTH_TOKEN`                                          | `Authorization: Bearer` | precedence 2                                                                                                                             |
| `ANTHROPIC_API_KEY`                                             | `X-Api-Key`             | precedence 3; interactive one-time approval, cached in `~/.claude.json.customApiKeyResponses`                                            |
| `apiKeyHelper`                                                  | both                    | precedence 4                                                                                                                             |
| `CLAUDE_CODE_OAUTH_TOKEN`                                       | OAuth                   | precedence 5; ignored in project/local `env`                                                                                             |
| `forceLoginMethod`, `forceLoginOrgUUID`, `forceLoginGatewayUrl` | —                       | **managed only**; cannot coexist with `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN`/`apiKeyHelper` — such sessions are refused at startup   |
| `allowedProviders`                                              | —                       | managed; `["customEndpoint"]` + a managed `env` pin of `ANTHROPIC_BASE_URL` makes the gateway the only permitted destination (v2.1.285+) |

## Behavioural keys present on this box — leave alone

`permissions`, `hooks`, `disableAllHooks`, `allowManagedHooksOnly`, `allowedHttpHookUrls`, `httpHookAllowedEnvVars`, `enabledPlugins`, `extraKnownMarketplaces`, `pluginConfigs`, `disableCommandPluginSources`, `disableSideloadFlags`, `sandbox`, `outputStyle`, `theme`, `editorMode`, `verbose`, `language`, `effortLevel`, `maxEffortLevel`, `modelSettings`, `availableModels`, `enforceAvailableModels`, `autoMemoryEnabled`, `autoCompactEnabled`, `fileCheckpointingEnabled`, `skipDangerousModePermissionPrompt`, `prUrlTemplate`, `plansDirectory`, `autoUpdatesChannel`, `disableRemoteControl`, `disableWorkflows`/`enableWorkflows`, `ultracode`, `fastMode`, `switchModelsOnFlag`, `isolatePeerMachines`, `disableDesktopLocalSessions`, `respectGitignore`, `cleanupPeriodDays`, `attribution`, `includeGitInstructions`, plus ~30 UI toggles.

Atlas touches exactly two: `env.ANTHROPIC_BASE_URL`, `env.ANTHROPIC_AUTH_TOKEN`.

## Scopes cheat sheet — CONFIRMED

| Scope label in docs       | Meaning                                                |
| ------------------------- | ------------------------------------------------------ |
| `Any file`                | user, project, local, managed, `--settings`            |
| `User, local, or managed` | never applies from a committed `.claude/settings.json` |
| `User or managed`         | ditto, narrower                                        |
| `User`                    | user settings only                                     |
| `Managed`                 | managed only                                           |
| `Global config`           | `~/.claude.json` only                                  |

`permissions.defaultMode` values `auto` and `bypassPermissions` do not take effect from project/local (v2.1.257+). Telemetry export vars likewise.
