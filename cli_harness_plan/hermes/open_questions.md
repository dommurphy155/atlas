# Open questions

Ranked by how much they'd change the plan.

## 1. Does the `providers:` dict form work on this box, and is migrating worth it?

**Status: ASSUMED / NEEDS TESTING**

Documented (`providers.md:1355-1380`) and the doctor warning explicitly recommends it, but this box
has never exercised it — it is on the legacy `custom_providers:` list.

What to test:

```bash
hermes config set providers.local-8788.api http://127.0.0.1:8788/v1
hermes config set providers.local-8788.key_env HERMES_CUSTOM_127_0_0_1_8788_API_KEY
hermes config get providers --json
hermes doctor          # legacy warning gone?
hermes -z "Reply PONG" # then check the log line
```

Risk if it goes wrong: the model picker and Custom Endpoints page dual-read the legacy list, so a
half-migration could leave the route resolvable but invisible in the UI. Reversible by deleting the
`providers:` block.

**Why it matters:** the legacy warning will keep growing, and `hermes update` will migrate it
anyway (config v12). Doing it deliberately beats having it done to you.

## 2. Does the proxy validate the API key at all?

**Status: ASSUMED (it does not) / NEEDS TESTING**

`curl` with **no** Authorization header returns 200 from `/v1/models`. If the proxy ignores the
key entirely, then:

- the "dummy key" is decorative;
- no test in `testing.md` can prove the _right_ key was sent;
- the real risk is silently reaching the wrong upstream.

To answer: inspect the proxy's own config/logs (it is `python -m dashboard.api.main` from
`/root/.hermes/cache/scratch/atlas-v7/.atlas/install/0.0.7/`), or send a deliberately wrong key and
diff the response.

## 3. What are the 5 non-default profiles for, and who owns them?

**Status: unknown**

`alt`, `coder`, `debugger`, `ops`, `product`, `quinn`, `researcher`, `sentinel` all point at the
same proxy with three different key styles. That inconsistency suggests hand-editing by different
people at different times.

Changing the shared `/root/.hermes/.env` line changes **5 agents at once**. Before doing that,
confirm nobody is mid-task. `hermes status` shows job counts; `hermes kanban` shows the board.

## 4. What is `HERMES_CUSTOM_127_0_0_1_18788_API_KEY` for?

**Status: unknown**

`/root/.hermes/.env:495` defines it; nothing listens on 18788. Dead config from a previous proxy
port, or a fallback for a service that is currently down. Harmless, but it means the `.env` has
more than one endpoint-shaped key and a careless `sed` could hit the wrong line.

## 5. Do `HERMES_CONFIG_PATH` / `HERMES_ENV_PATH` actually redirect anything?

**Status: ASSUMED (no effect) / NEEDS TESTING**

They appear in the env-writer denylist (`hermes_cli/config.py:128-129`) and in approval-detection
regexes, but no reader was found. If they _do_ work, they'd be a much cleaner way to point a
one-off run at a scratch config without touching the live one.

Test:

```bash
HERMES_CONFIG_PATH=/tmp/hc.yaml hermes config path
```

If it prints `/root/.hermes/config.yaml`, they are inert.

## 6. Is there a supported way to run Hermes against a throwaway config?

**Status: partially answered**

`--ignore-user-config` and `--safe-mode` exist (**CONFIRMED doc** `cli-commands.md:145-146`), and
`--safe-mode` explicitly supports `--provider custom --base-url <url> --api-key <key>` for "a fully
explicit endpoint". That is the cleanest **zero-persistence** test of a proxy route:

```bash
hermes --safe-mode --model claude-opus-5 \
  --provider custom --base-url http://127.0.0.1:8788/v1 \
  --api-key sk-or-v1-atlas-dummy-key \
  -z "Reply PONG"
```

**ASSUMED / NEEDS TESTING** — whether `--safe-mode` (which "never reads the profile") still honours
the flags, and whether it needs an explicit `--model` (docs say yes).

If that works, it is the preferred verification path: no config touched, no rollback needed.

## 7. Windows behaviour

**Status: untested**

`%LOCALAPPDATA%\hermes\config.yaml` is doc-confirmed. Everything else here is POSIX. Any script
that hardcodes `~/.hermes` breaks silently on Windows.

## 8. Does `hermes config set model.base_url` preserve `context_length`?

**Status: ASSUMED / NEEDS TESTING**

**CONFIRMED (doc)** — `model.context_length` is dropped when you switch model, provider, or base
URL (`providers.md:1310-1320`). Setting `base_url` to the _same_ value may or may not trip that.
The plan avoids the question by not touching `base_url` at all — keep it that way.

## 9. Why is the pool row `exhausted` when the proxy returns 200?

**Status: unknown**

`request_count: 17`, `last_status: exhausted`, `last_error_message: User not found.` — but the
proxy accepts everything. So either the 401 came from a _different_ upstream behind the proxy, or
the pool recorded a failure from an earlier key. Understanding this determines whether
`hermes auth reset` is sufficient or the row needs removing.

## 10. Is `atlas_sk-or` (the `ANTHROPIC_AUTH_TOKEN` in the shell) relevant?

**Status: unknown**

`ANTHROPIC_BASE_URL=http://127.0.0.1:8788` + `ANTHROPIC_AUTH_TOKEN=atlas_sk-or` in the process
environment is a _second_ route to the same proxy, using the Anthropic wire. If anything reads
those (a subprocess, a plugin, an MCP server), it bypasses `model.base_url` entirely and the
`HERMES_CUSTOM_*` key.

**CONFIRMED (doc)** — Hermes strips provider keys from subprocess environments
(`security.md:781`), so this should not leak into tools. But the shell that launched the gateway
had it, and the gateway is still running.

---

## Meta-question

**Is Hermes even the right harness to add to Atlas?**

It is by far the best documented of the three (bundled docs, `hermes doctor`, `hermes config get`,
`--safe-mode`), and it is _already_ pointed at the proxy. The hard part is not configuration — it is
that this is a **shared, live, multi-profile** install where one line in `.env` moves five agents.

If Atlas needs an isolated Hermes, the answer is a **new profile** (`hermes profile create atlas-test`),
not an edit to the default. That is the one recommendation here that would change the plan
materially.
