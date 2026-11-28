# Testing: Hermes proxy routing

## Baseline (capture BEFORE any change)

```bash
{
  hermes --version
  hermes config path
  hermes config env-path
  hermes status
  hermes config get model --json
  hermes auth list
  ls /etc/hermes 2>&1
  ls ~/.hermes/profiles
} > /tmp/hermes-baseline.txt 2>&1
```

**CONFIRMED (local)** — expected baseline on this box:

```
Model:        claude-opus-5
Provider:     custom
Providers:    Nous Portal, OpenAI API, NVIDIA NIM, xAI, Local (127.0.0.1:8788)
Gateway:      ✓ running
```

`hermes doctor` baseline warnings to distinguish from new ones:

```
⚠ Legacy custom_providers entry 'Local (127.0.0.1:8788)' has no providers: twin
⚠ Nous Portal auth (not logged in)
⚠ OpenAI Codex auth (not logged in)
⚠ MiniMax OAuth (not logged in)
⚠ xAI OAuth (not logged in)
```

## Tier 1 — static resolution (no network, no tokens)

```bash
hermes config get model --json
```

**CONFIRMED (local)** current output:

```json
{
  "default": "claude-opus-5",
  "provider": "custom",
  "base_url": "http://127.0.0.1:8788/v1",
  "api_key": "sk-a...ummy",
  "context_length": 300000
}
```

Pass criteria after the change: `base_url` **unchanged**, `api_key` masked to a different tail
(`sk-o...-key`-ish). If `api_key` shows the literal `${HERMES_CUSTOM_…}` string, the variable did
not resolve — **fail**.

```bash
hermes config get model.base_url     # → http://127.0.0.1:8788/v1
hermes status                        # Provider: custom
```

## Tier 2 — is the proxy actually reachable and does it accept the key

**CONFIRMED (local)** — the proxy on 8788 is permissive; all three return 200:

```bash
curl -s -o /dev/null -w "models no-auth: %{http_code}\n" http://127.0.0.1:8788/v1/models
curl -s -o /dev/null -w "models dummy:  %{http_code}\n" \
  -H "Authorization: Bearer sk-or-v1-atlas-dummy-key" http://127.0.0.1:8788/v1/models
curl -s -o /dev/null -w "chat:          %{http_code}\n" -X POST \
  -H "Authorization: Bearer sk-or-v1-atlas-dummy-key" -H "Content-Type: application/json" \
  -d '{"model":"claude-opus-5","messages":[{"role":"user","content":"hi"}],"max_tokens":5}' \
  http://127.0.0.1:8788/v1/chat/completions
```

⚠ **This means the proxy is a weak oracle.** It returns 200 for _any_ key, so a 200 proves
reachability, not that Hermes sent the right key. Do not use the proxy as the pass/fail signal.

**ASSUMED / NEEDS TESTING** — whether the proxy validates the key at all. The 200 on no-auth
suggests not. If it does not, the "dummy key" is decorative and the real risk is _silently
routing to the wrong upstream_, which no test here will catch.

## Tier 3 — one real turn (the only true end-to-end test)

```bash
hermes -z "Reply with exactly: PONG" 2>&1 | tail -5
```

`-z` / `--oneshot` prints only the final response — scriptable, no banner.

Then check the log for the resolved route:

```bash
grep -E "provider=custom base_url=" ~/.hermes/logs/agent.log | tail -3
```

**CONFIRMED (local)** — that log line exists and prints both fields per API attempt:

```
agent.conversation_loop: API call failed … provider=custom base_url=http://127.0.0.1:8788/v1
```

Pass criteria: `provider=custom` **and** `base_url=http://127.0.0.1:8788/v1`. Any other
`base_url` in the newest line = the turn went elsewhere = **fail**.

## Tier 4 — negative tests (prove the key is the one being sent)

The proxy's permissiveness makes positive tests weak, so test the _rejection_ path:

```bash
# 4a. a key Hermes must treat as UNSET (placeholder shape)
hermes config set model.api_key 'sk-xxxxxxxx'    # rejected by has_usable_secret
hermes config get model --json                   # key should fall through / show no-key-required
# revert
hermes config set model.api_key '${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}'
```

**CONFIRMED (source)** — `sk-` + all-`x` is a placeholder shape (`hermes_cli/auth.py:288-302`), so
this is a real negative control. **ASSUMED / NEEDS TESTING** at runtime.

```bash
# 4b. prove the config, not the shell, is authoritative
OPENAI_BASE_URL=http://127.0.0.1:9999/v1 hermes config get model --json
# base_url must still be :8788 — OPENAI_BASE_URL does not apply to provider: custom
```

**CONFIRMED (doc)** — `OPENAI_BASE_URL` is honoured only for `provider: openai-api`
(`providers.md:732`).

## Tier 5 — pool health

```bash
hermes auth list | grep -A2 "custom:local"
```

Pass: the row is **not** `exhausted` / `auth failed`. Fail → `hermes auth reset custom:local-(127.0.0.1:8788)`.

## Tier 6 — profile coverage (only if you changed profiles)

```bash
for p in ~/.hermes/profiles/*/config.yaml; do
  printf "%-12s " "$(basename $(dirname $p))"
  grep -m1 "base_url:" "$p"
done
```

**CONFIRMED (local)** — all 9 currently say `http://127.0.0.1:8788/v1`.

## Tier 7 — regression: nothing else moved

```bash
hermes doctor 2>&1 | diff - <(hermes doctor 2>&1)   # sanity: stable
hermes doctor 2>&1 | grep -c "⚠"                    # compare to baseline count
```

Pass: warning count and set unchanged from baseline (plus possibly the legacy-providers warning
disappearing if you migrated to `providers:`).

## What these tests cannot prove

1. **That the right key reached the proxy** — the proxy accepts anything (Tier 2).
2. **That the proxy forwarded to the intended upstream** — that is the proxy's business, not
   Hermes'.
3. **Auxiliary-task routing** — compression/vision/titles default to `auto` (main model) and so
   follow the proxy, but any `auxiliary.<task>.base_url` override would bypass it. **CONFIRMED
   (doc)**, unaudited here. Check with `hermes config get auxiliary --json` if it matters.
4. **Windows behaviour** — untested (POSIX box).
