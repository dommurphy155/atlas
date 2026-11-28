# Implementation plan — point Claude Code at Atlas

Goal: route Claude Code API traffic to `http://127.0.0.1:8788` with credential `sk-or-v1-atlas-dummy-key`, changing **two values** and nothing else.

Target file: `~/.claude/settings.json` (user scope, lowest precedence — the right place for a machine-wide default).

---

## Step 0 — Preconditions (verify, don't assume)

```bash
command -v claude && claude --version
claude doctor
claude auth status --text
( ss -ltnp 2>/dev/null || netstat -ltnp ) | grep 8788   # proxy must be listening
env | grep -E '^ANTHROPIC_(API_KEY|BASE_URL|AUTH_TOKEN|PROFILE)=' || echo "clean"
ls /etc/claude-code/managed-settings.json 2>/dev/null || echo "no managed policy"
```

Any `ANTHROPIC_API_KEY` in the environment is a blocker — it outranks the subscription and, interactively, needs a cached approval. Any `CLAUDE_CODE_USE_BEDROCK|_VERTEX|_FOUNDRY` outranks everything.

## Step 1 — Back up

See `backup_and_rollback.md`. Minimum:

```bash
ts=$(date +%s)
cp -a ~/.claude/settings.json ~/.claude/settings.json.bak-atlas-$ts
cp -a ~/.claude.json          ~/.claude.json.bak-atlas-$ts
```

## Step 2 — Patch only `env`

Read-modify-write, preserving every other key and the key order:

```python
import json, os, pathlib, shutil, time
p = pathlib.Path(os.path.expanduser("~/.claude/settings.json"))
d = json.loads(p.read_text())                    # strict JSON; fails loudly
env = d.get("env", {})                           # create if absent
before = dict(env)
env["ANTHROPIC_BASE_URL"]  = "http://127.0.0.1:8788"
env["ANTHROPIC_AUTH_TOKEN"] = "sk-or-v1-atlas-dummy-key"
d["env"] = env
p.write_text(json.dumps(d, indent=2) + "\n")     # no comments, no trailing commas
print("changed:", {k: (before.get(k), v) for k, v in env.items() if before.get(k) != v})
print("top-level keys preserved:", len(d))
```

Expected diff on this machine: two value changes inside `env`, nothing else.
`ANTHROPIC_AUTH_TOKEN`: `atlas_sk-or` → `sk-or-v1-atlas-dummy-key`.
`ANTHROPIC_BASE_URL`: unchanged.

**Do not** add `model`, `apiKeyHelper`, `permissions`, `hooks`, or anything else. **Do not** write the token into any project `.claude/settings.json` — those are committed (the official doc carries a WARNING to that effect).

## Step 3 — Verify

```bash
claude auth status --text     # must print the base URL + "Auth token: ANTHROPIC_AUTH_TOKEN"
claude doctor                 # must print "API (custom host): answered HTTP <code>"
```

Then the independent curl (proves URL + credential without Claude Code in the loop):

```bash
curl -sS -w '\n%{http_code}\n' -X POST "$ANTHROPIC_BASE_URL/v1/messages" \
  -H "Authorization: Bearer sk-or-v1-atlas-dummy-key" \
  -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-4-6","max_tokens":1,"messages":[{"role":"user","content":"."}]}'
```

`{"id":"msg_…` = good. An error naming an unknown model = also good (auth passed). `401` = wrong header; switch to `ANTHROPIC_API_KEY` + `x-api-key`.

Full matrix in `testing.md`.

## Step 4 — Restart

Shell env vars are read **at startup only**. Settings-file `env` values are re-applied to a running session when the file changes, but a feature that reads its variables once at startup keeps the old value until relaunch. Simplest correct move: restart `claude`.

## Optional / per-run variants

**Isolated, zero-risk, no touching the real config** — preferred for a harness:

```bash
CLAUDE_CONFIG_DIR=/root/atlas/cli_harness_plan/claude/config \
  claude --setting-sources user
```

First launch runs first-run setup again; that is the signal the clean dir took effect. Copy `~/.claude.json` in if you want to skip onboarding.

**One session, nothing persisted:**

```bash
claude --settings '{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:8788","ANTHROPIC_AUTH_TOKEN":"sk-or-v1-atlas-dummy-key"}}'
```

`--settings` sits at precedence 2 (above project local, below managed). Cannot set `Managed` or `Global config` keys.

**Shell-only, one terminal:**

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8788
export ANTHROPIC_AUTH_TOKEN=sk-or-v1-atlas-dummy-key
claude
```

Loses to a settings-file `env` value in most sessions, and does not reliably reach supervisor-hosted background agents. Fine for a smoke test.

## Rollback

See `backup_and_rollback.md`. One-liner: restore the two `.bak-atlas-*` files, restart `claude`.

## Field-by-field: what changes, what must not

| Field                                                                                                                     | Action                                      |
| ------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------- |
| `env.ANTHROPIC_BASE_URL`                                                                                                  | **SET** to `http://127.0.0.1:8788`          |
| `env.ANTHROPIC_AUTH_TOKEN`                                                                                                | **SET** to `sk-or-v1-atlas-dummy-key`       |
| `env.ANTHROPIC_API_KEY`                                                                                                   | leave absent; if present anywhere, unset it |
| `model`, `ANTHROPIC_MODEL`, `availableModels`, `enforceAvailableModels`, `modelSettings`, `effortLevel`, `maxEffortLevel` | **DO NOT TOUCH**                            |
| `permissions`, `hooks`, `disableAllHooks`, `allowManagedHooksOnly`, `allowedHttpHookUrls`                                 | **DO NOT TOUCH**                            |
| `enabledPlugins`, `extraKnownMarketplaces`, `pluginConfigs`, `disableCommandPluginSources`                                | **DO NOT TOUCH**                            |
| `sandbox`                                                                                                                 | **DO NOT TOUCH**                            |
| `outputStyle`, `theme`, `editorMode`, `verbose`, `language`                                                               | **DO NOT TOUCH**                            |
| `~/.claude.json` (MCP servers, trust, account)                                                                            | **DO NOT TOUCH**                            |
| `CLAUDE.md`, `~/.claude/CLAUDE.md`, `rules/`, `agents/`, `skills/`                                                        | **DO NOT TOUCH**                            |
| `.mcp.json`, `~/.claude/plugins/`                                                                                         | **DO NOT TOUCH**                            |
