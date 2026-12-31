# Parity harness: how the coordinator proves Rust == Python

Golden captured from Python at `df7b456`: **72/72 cases pass**,
`tests/rust_proxy_parity/golden/python-df7b456.json` (142 KB). Each case
pins status, selected headers, normalized body/SSE event sequence, and
the exact upstream requests the mock received (provider prefix path,
redacted auth shape, translated body). Normalization removes only
timestamps, generated ids and key-pool counters.

## Run it

```bash
# Python baseline (spawned on a free port, mock upstream, fake keys;
# live proxy on 8788 untouched)
python -m tests.rust_proxy_parity.harness --spawn-python \
  --capture tests/rust_proxy_parity/golden/python-df7b456.json

# Rust candidate, same contract
python -m tests.rust_proxy_parity.harness \
  --rust-bin rust/bin/atlas-proxy \
  --compare tests/rust_proxy_parity/golden/python-df7b456.json

# Rust with flags instead of env-only
python -m tests.rust_proxy_parity.harness \
  --rust-cmd 'rust/bin/atlas-proxy --port {port} --data-dir {data_dir}' \
  --compare tests/rust_proxy_parity/golden/python-df7b456.json

# Subset / already-running instance
python -m tests.rust_proxy_parity.harness --spawn-python --only 'messages_.*'
python -m tests.rust_proxy_parity.harness \
  --base-url http://127.0.0.1:18788 --mock-url http://127.0.0.1:18901
```

Spawned targets get: `ATLAS_DATA_DIR` temp tree with fake keys for every
provider (32 each), `runtime_provider.json` openrouter/mock-model, every
provider base URL pointed at the mock under a distinct prefix
(`/or/v1`, `/nv/v1`, `/kilo/v1`, `/dahl/v1`, `/anthropic/v1`,
`/local/v1`, ...), `FORCE_DEFAULT_MODEL=0`,
`SYSTEM_PROMPT_OVERRIDE_ENABLED=false`, empty-retry backoff 0.01s.
Use the repo venv python so `proxy.main` imports resolve in a worktree
without its own `.venv`: `/root/atlas/.venv/bin/python -m ...`.

Assumption under test: the Rust binary honours the same env contract
(`LISTEN_HOST/PORT`, `ATLAS_DATA_DIR`, provider env, runtime file).
If it needs flags, `--rust-cmd` covers it, env is still passed.

## Coverage (72 cases)

Meta: root/health/health-keys/stats/models(+alias)/404/405/CORS.
Chat: ok/alias/stream/tool/tool-stream/reasoning/split-frames,
invalid JSON, non-object, empty-then-ok (stream+non-stream),
429-then-ok, 400-repair, duplicate-reasoning self-heal, mid-stream
error, no-finish, prompt-fault 400.
Messages native: ok/alias/stream/tool/tool-stream/reasoning/beta header.
Routing: nvidia chat, nvidia translated messages (non-stream/stream/
tool/tool-stream), kilo keyless (asserts no Authorization upstream),
local, anthropic paid (x-api-key), dahl capacity 429 routed-exact,
null/unknown/empty/malformed/whitespace route, `nv` alias.
Responses: ok/stream/instructions+history+tool-output/tool/tool-stream/
custom tool/invalid/error passthrough/route-ignored gap.
Errors exhausted: 400/404/422/403-permission/401 (single attempt),
402/403-auth/empty/stream-empty/translated-empty/429/500 (6 attempts =
1 + MAX_RETRIES/EMPTY budget, final status preserved).

Mock scenarios (`mock_upstream.py`, trigger `MOCK:<scenario>` in message
text): ok, tool, reasoning, empty, empty-then-ok, error-400/401/402/
403-auth/403-permission/404/422/429/429-then-ok/500/503, capacity-429
(real Dahl `model_concurrency` shape), duplicate-reasoning, repair-400,
stream-error-mid, stream-empty, stream-no-finish, stream-prompt-fault,
malformed-sse, split-frames, slow-first-byte, bench.

## Second-instance cases (not in default golden)

These need a differently-configured instance; run with `--only` and
eyeball/`--out`, or capture separate goldens per configuration:

```bash
# Force-default model (default ON in prod; harness turns it off)
... --spawn-python --extra-env FORCE_DEFAULT_MODEL=1 --only 'chat_ok|models|root'
# Dahl sibling fallback + capacity cycling (unrouted global dahl)
... --spawn-python --runtime-provider dahl --only 'chat_ok'
#   + a capacity case: model must be a Dahl free model; use --out and
#     check upstream model sequence in the mock log
# Kilo/local/nvidia as global provider (keyless pool, local endpoint
#   error wording, strict compat as global)
... --spawn-python --runtime-provider kilo --only 'chat_ok|health|messages_native_ok'
... --spawn-python --runtime-provider local --only 'chat_ok|health'
... --spawn-python --runtime-provider nvidia --only 'messages_native_ok|chat_repair_400'
# Request body cap (413) and response cap
... --spawn-python --extra-env ATLAS_MAX_REQUEST_BYTES=1024 --only 'chat_ok'
# Auth gate: bind wider + token, then curl from a non-loopback address;
#   loopback harness cannot prove the 401 path. Unit tests cover
#   AuthGateMiddleware; Rust needs an equivalent test.
# Hot switch: start spawned, rewrite runtime_provider.json in its
#   ATLAS_DATA_DIR, assert / and next chat use the new provider within
#   ~6s with no restart and no wrong-provider key upstream.
# Key reload/shuffle/prewarm: timing/filesystem behaviours, see
#   INVENTORY.md section 3; verify manually against the temp data dir.
```

## Intentional differences the coordinator must ratify

Golden pins Python bugs too. Fixing them in Rust will show as DIFF;
each needs an explicit decision, then re-capture golden from Python
with the fix or accept-list the diff:

1. `responses_route_ignored_gap`: `/v1/responses` ignores
   `_atlas_route`. Fixing = routing support + attribution fix.
2. `chat_repair_400_parallel_gap`: 3rd repair field unreachable,
   duplicate resend. Fixing = attempts/field order change.
3. Missing `x-request-id` on Responses stream / root / health / stats.
4. Rust SSE shadow tap deleted (Python-only overhead + log lines).
5. prettylog fidelity: colour/glyph completion lines vs plain
   structured lines. `req=` grep lines should survive either way.
6. Dead config (`HEALTH_CHECK_INTERVAL`, `LOG_REQUEST_ID`, dead-key
   files) dropped or kept for env compat.
7. `/` endpoints list, version string `0.6.0`, FastAPI 404/405
   `{"detail": ...}` shape (axum defaults differ; golden pins it).

## Existing test suite

The repo's `tests/test_*.py` suite tests Python internals (translation,
keypool, classify, routing...). It cannot run against the Rust binary.
Coordinator options: keep it as the spec for porting unit tests into
Rust, and use this harness as the black-box gate. Do not delete Python
tests until Rust equivalents exist per area (translation long tail is
the risk: images, cache_control, hook context, trim, reasoning hints).
