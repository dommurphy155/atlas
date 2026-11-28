# Testing — prove Claude Code is routing through Atlas

Five checks, cheapest and most decisive first. All **CONFIRMED** against https://code.claude.com/docs/en/llm-gateway-connect and https://code.claude.com/docs/en/debug-your-config, several verified live on this box.

---

## Level 1 — the credential/base-URL probe (no session, no network to Anthropic)

```bash
claude auth status --text
```

Live output here:

```
Auth token: ANTHROPIC_AUTH_TOKEN
Anthropic base URL: http://127.0.0.1:8788
```

Pass criteria: the base URL line shows `http://127.0.0.1:8788`, and the credential line names `ANTHROPIC_AUTH_TOKEN` (or `API key: ANTHROPIC_API_KEY`, or an `apiKeyHelper`). A `Login method: claude.ai` line instead means the gateway credential is **not** active.

Machine-readable: `claude auth status` (JSON) also gives `configDirectory` and `authMethod` ∈ `none|claude.ai|oauth_token|api_key|api_key_helper|third_party`. Exit 0 = credentialed, 1 = not.

## Level 2 — install + connectivity

```bash
claude doctor
```

Live pass signal:

```
API connectivity
- API (custom host): answered HTTP 404 in 76 ms
- ANTHROPIC_BASE_URL: set to a custom host
```

`answered HTTP <anything>` means the proxy answered. `404` is the normal result — Atlas doesn't serve `/`. Failure looks like `Connection refused (ConnectionRefused)` (nothing listening) or `ENOTFOUND` (bad host).

`claude doctor` also lists any settings entries it rejected, and states plainly that Remote Control / server-managed policy are unavailable with a custom base URL. That is expected, not a failure.

## Level 3 — direct request, Claude Code out of the loop

This isolates "is the proxy + key good" from "is my Claude Code config good".

```bash
curl -sS -w '\n%{http_code}\n' -X POST "http://127.0.0.1:8788/v1/messages" \
  -H "Authorization: Bearer sk-or-v1-atlas-dummy-key" \
  -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-4-6","max_tokens":1,"messages":[{"role":"user","content":"."}]}'
```

| Result                                | Meaning                                                                                                                      |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `{"id":"msg_…` with `"content":[...]` | proxy reachable, credential accepted. **PASS**                                                                               |
| error naming an unknown/invalid model | auth passed, model name rejected. **Still a PASS** for routing purposes                                                      |
| `401`                                 | credential reached the proxy in a header it doesn't read. Switch variable (see below)                                        |
| `Connection refused`                  | nothing listening on 8788                                                                                                    |
| HTML / login page, `HTTP 200`         | something answered that isn't the API. Claude Code surfaces this as `API returned an empty or malformed response (HTTP 200)` |

Header mapping (CONFIRMED): `ANTHROPIC_AUTH_TOKEN` → `Authorization: Bearer`, `ANTHROPIC_API_KEY` → `x-api-key`, `apiKeyHelper` → **both**. Wrong variable = `401`. If `401`, retry with `-H "x-api-key: sk-or-v1-atlas-dummy-key"`.

## Level 4 — in-session confirmation

Start `claude` from the shell that has the config, then:

- `/status` → **Status** tab. Look for `Anthropic base URL: http://127.0.0.1:8788`. This line **only appears when the variable is set**, so its absence is itself the diagnosis. Also check `Auth token` / `API key` names the source you expect, and `Setting sources` lists the files you think loaded.
- Send any prompt. A normal reply with no error is the end-to-end proof.
- `/doctor` → full checkup that can propose fixes (interactive counterpart of `claude doctor`).
- `/context` → what actually loaded into the context window (memory, skills, MCP tools). Not routing, but the right tool when a config file seems ignored.

## Level 5 — debug log / traffic proof

```bash
claude --debug 'startup' -p "hi"
grep -iE 'base.?url|anthropic|gateway|401|refused' ~/.claude/debug/<session-id>.txt
```

`--debug=<categories>` filters (`--debug='mcp,startup'`, negation `--debug='!mcp'`); a space-separated filter enables debug without filtering. `--debug-file <path>` redirects. `CLAUDE_CODE_DEBUG_LOGS_DIR` relocates the directory but does not enable logging.

`CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1` adds `[gatewayDiscovery]` lines showing whether the proxy's `/v1/models` was queried successfully.

Server-side proof (the only truly unambiguous one) — watch the Atlas access log while sending one prompt:

```bash
tail -f /root/atlas/proxy/logs/*.log     # path per Atlas layout
# expect: POST /v1/messages 200
```

If the request appears in Atlas's log, routing is proven regardless of what any client-side indicator says.

## Negative / falsification tests

Worth running once, so a later "it works" means something:

```bash
# 1. wrong port must fail
ANTHROPIC_BASE_URL=http://127.0.0.1:9999 claude auth status --text
ANTHROPIC_BASE_URL=http://127.0.0.1:9999 claude doctor    # expect ConnectionRefused

# 2. clean-room: no user config at all
mkdir -p ~/claude-clean/empty && cd ~/claude-clean/empty
CLAUDE_CONFIG_DIR=~/claude-clean/config claude --setting-sources user
# first-run setup reappears => clean dir is in effect.
# Then set the two vars in ~/claude-clean/config/settings.json and retest.

# 3. safe mode: customizations off, auth/model/tools normal
claude --safe-mode
```

`--safe-mode` disables CLAUDE.md, skills, plugins, hooks, MCP servers, custom commands/agents, output styles, keybindings, auto memory — but keeps authentication, model selection, built-in tools, permissions. Managed policy still applies. Use it to separate "routing broken" from "a customization broke".

## Known-benign failures behind a custom base URL

Do not chase these; they are documented consequences, not misconfiguration (CONFIRMED):

- Remote Control unavailable (disabled for any non-`api.anthropic.com` base URL since v2.1.196).
- Voice dictation unavailable while `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY` / `apiKeyHelper` is active.
- `/fast` reports unavailable — its availability check goes **directly** to `api.anthropic.com` and ignores `ANTHROPIC_BASE_URL`. Workarounds: `CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS=1` (blocked check) or `CLAUDE_CODE_SKIP_FAST_MODE_ORG_CHECK=1` (intercepted check).
- `/feedback` writes to `~/.claude/feedback-bundles/` instead of sending.
- Server-managed settings and org policy not fetched.
- `claude purge`, `/restart`, `/ship`, `claude import` may be unavailable depending on flags.

## Checklist

- [ ] `claude auth status --text` shows the Atlas base URL + `ANTHROPIC_AUTH_TOKEN`
- [ ] `claude doctor` shows `API (custom host): answered HTTP <code>`
- [ ] direct `curl /v1/messages` returns `msg_…` or a model-name error (not 401)
- [ ] in-session `/status` shows the `Anthropic base URL` line
- [ ] one real prompt answered
- [ ] `POST /v1/messages` visible in Atlas proxy log
- [ ] negative test: bad port fails
- [ ] `env | grep ANTHROPIC_API_KEY` empty (no silent override)
