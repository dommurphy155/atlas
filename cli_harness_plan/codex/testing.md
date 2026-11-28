# Testing & Verification

## 1. Config parses (fastest gate)

```bash
codex doctor 2>&1 | grep -iE "config.toml parse|config  |error"
```

Pass: `config.toml parse ok` and `✓ config loaded`.
Fail: `✗ config could not be loaded` / `error invalid data`
→ almost always a bad `wire_api` value or malformed TOML.

## 2. Provider actually selected

```bash
codex doctor 2>&1 | grep -iE "^      model|default model provider|wire API|provider name"
```

Expect: `model <m> · myprovider`, `default model provider myprovider`,
`wire API responses`, `provider name <display name>`.

## 3. Auth resolved from env

```bash
codex doctor 2>&1 | grep -iE "auth env vars present|provider auth env var|requires OpenAI auth"
```

Expect: `OPENAI_API_KEY (present)`, `model provider requires OpenAI auth false`.

## 4. Proxy reachable — proves base_url took effect

```bash
codex doctor 2>&1 | grep -iE "inference URL|route probe"
```

Expect (observed locally):

```
myprovider API inference URL http://127.0.0.1:8788/v1/<redacted> reachable (HTTP 405)
myprovider API route probe http://127.0.0.1:8788/v1/<redacted> route exists (HTTP 200)
```

**This is the definitive base_url confirmation** — the proxy URL is printed.
HTTP 405 on the inference probe is expected (GET vs POST), not an error.

## 5. End-to-end round trip

```bash
export OPENAI_API_KEY=sk-or-v1-atlas-dummy-key
codex exec --skip-git-repo-check "say hi"
```

Banner must read `provider: myprovider`. A real completion = full path works.
Observed locally: returned a normal assistant reply.

## 6. Confirm the proxy saw the traffic

Check the proxy's own request log for `POST /v1/responses` with
`Authorization: Bearer sk-or-v1-atlas-dummy-key`. Server-side proof beats client logs.

## 7. Negative tests

```bash
# wrong key → expect 401 from proxy
OPENAI_API_KEY=wrong codex exec --skip-git-repo-check "hi"

# unreachable base_url → expect connect error
codex doctor -c 'model_providers.myprovider.base_url="http://127.0.0.1:9/v1"'
```

## 8. Debug logging

```bash
RUST_LOG=debug codex doctor 2>&1 | grep -iE "base_url|wire|provider|auth"
```

Note: `~/.codex/log/` is missing locally; logs also land in `logs_2.sqlite`.

## Known-good baseline (this machine, 0.172.0)

```
model gpt-6.1-sol · myprovider
wire API responses
base_url http://127.0.0.1:8788/v1
auth env OPENAI_API_KEY present
reachability: route exists (HTTP 200)
codex exec: success
```

## Regression check after any change

Re-run steps 1–5. Any failure → restore backup (see backup_and_rollback.md).
