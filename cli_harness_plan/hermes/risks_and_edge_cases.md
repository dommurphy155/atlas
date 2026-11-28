# Risks and edge cases: Hermes

## The one-line summary

This is a **live, populated, running** Hermes install — 9 profiles, gateway up, 2.2 GB `state.db`,
cron jobs, kanban board, Telegram bot. A "small config edit" here is surgery on a running agent,
not a scratch file.

---

## CRITICAL

### C1 — The credential pool poisons itself on a bad key

**CONFIRMED (local)** — `/root/.hermes/auth.json`:

```
credential_pool/custom:local-(127.0.0.1:8788)[0]:
  last_status: exhausted
  last_error_code: 401
  last_error_message: User not found.
  failure_reason: auth
  request_count: 17
```

A wrong key does not fail once and stop. It creates a pool row, marks it `exhausted`, and the
route can stay benched after you fix the key. Recovery is `hermes auth reset custom:local-(127.0.0.1:8788)`
— **not** obvious, and not something a "just edit the key" plan would include.

### C2 — Nine profiles, three key styles, one shared `.env`

**CONFIRMED (local)**:

| Style                                     | Profiles                             |
| ----------------------------------------- | ------------------------------------ |
| `${HERMES_CUSTOM_127_0_0_1_8788_API_KEY}` | atlas, ops, product, quinn, sentinel |
| literal `sk-atlas-dummy`                  | alt                                  |
| literal `atlas-local`                     | coder, debugger, researcher          |

Editing the default `.env` fixes 5 profiles and silently leaves 4 on the old key. Editing the
default `config.yaml` fixes **zero** profiles other than the default. There is no global switch.

Worse: the `${VAR}` profiles resolve against the **default** `.env` (their own `.env` files hold
only the commented template), so changing that one line changes 5 agents at once — including
agents you did not intend to touch.

### C3 — A running gateway does not re-read everything

**CONFIRMED (doc)** `configuration.md:86` — a running gateway re-reads `.env` at the start of
every turn, so a new key applies to its next message. But a process that read `.env` only at
startup picks it up after `/reload` or a restart.

**CONFIRMED (doc)** `configuration.md:198` — a session restored after a gateway restart keeps its
creation-time routing.

So: the CLI may use the new key immediately while the gateway keeps the old one, and the two will
disagree. There is no single "reload everything".

### C4 — `hermes update` rewrites the config

**CONFIRMED (doc)** — `hermes update` runs config migrations (the v12 migration moves
`custom_providers:` list → `providers:` dict) and takes a `config.yaml` backup first
(`cli-commands.md:115, 638-650`).

This box is on the **legacy list form** and `hermes doctor` already warns about it. The next
`hermes update` will migrate it — possibly while you are mid-change. Not destructive, but it will
move the lines you edited.

---

## HIGH

### H1 — The dummy key is one edit away from being "unset"

**CONFIRMED (source)** `hermes_cli/auth.py:280-312`. `has_usable_secret()` rejects:

- exact strings: `*`, `**`, `***`, `changeme`, `your_api_key`, `your_api_key_here`,
  `your-api-key`, `placeholder`, `example`, `dummy`, `null`, `none`
- `sk-`/`ghp_`/`hf_` followed by all `x`
- anything that reduces to all `x` after stripping spaces/`-`/`_`
- anything shorter than 4 characters

`sk-or-v1-atlas-dummy-key` passes. But `sk-xxxxxxxx`, `dummy`, or a truncated paste would be
treated as **no credential**, and the runtime would fall through to another candidate or send the
literal `no-key-required` on loopback (`runtime_provider_custom.py:52,156-162`). The failure mode
is a confusing 401, not a clear "your key is a placeholder".

### H2 — `OPENAI_API_KEY` in the shell can be misrouted

**CONFIRMED (local)** — the process environment has `OPENAI_API_KEY` set (value redacted) and
`ANTHROPIC_BASE_URL=http://127.0.0.1:8788`, `ANTHROPIC_AUTH_TOKEN=atlas_sk-or`.

**CONFIRMED (source)** — `OPENAI_API_KEY` is sent to OpenAI hosts, or to the exact origin paired
with `OPENAI_BASE_URL` (`runtime_provider.py:443-449`). With `OPENAI_BASE_URL` unset, it will not
reach 8788. But if anyone exports `OPENAI_BASE_URL=http://127.0.0.1:8788/v1`, the shell's
`OPENAI_API_KEY` becomes a _candidate_ for the route and can shadow the config key
(`runtime_provider.py:1524-1531` candidate order: explicit → config `api_key` → `key_env` →
host-gated env). The dummy key is not guaranteed to win.

### H3 — Managed scope would silently win

**CONFIRMED (doc)** `managed-scope.md:80-105` — `/etc/hermes/config.yaml` (or `$HERMES_MANAGED_DIR`)
wins over the user config, the user `.env`, **and the shell environment**, leaf-level, for the keys
it pins. `hermes config set` refuses with "managed by your administrator".

**CONFIRMED (local)** — `/etc/hermes` does not exist here, so this is currently moot. But it is
the first thing to check on any other machine, and the failure is silent (your edit appears to
work, `config get` shows the old value, no error).

### H4 — The proxy is a permissive oracle

**CONFIRMED (local)** — `curl` to `http://127.0.0.1:8788/v1/models` returns **200 with no
Authorization header at all**, and 200 with the dummy key.

So "it works" cannot be proven by the proxy accepting the request. Every positive test is
ambiguous. The only trustworthy signal is Hermes' own log line
(`provider=custom base_url=http://127.0.0.1:8788/v1`) plus a real turn.

---

## MEDIUM

### M1 — `~/.hermes/config.toml` is a decoy

**CONFIRMED (local + source)** — it exists, it names `[proxy] base_url = …:8788`, and Hermes never
reads it. Anyone (including a future you) inspecting the box will see two "proxy configs" and may
edit the wrong one. Consider deleting it — but it is not yours to delete, so at minimum document it.

### M2 — `hermes config set model.api_key` creates a _second_ variable

**CONFIRMED (doc)** `configuration.md:74-84` — `config set model.api_key` writes
`HERMES_MODEL_API_KEY` and rewrites `model.api_key` to `${HERMES_MODEL_API_KEY}`. The box already
uses `HERMES_CUSTOM_127_0_0_1_8788_API_KEY`. Running the "obvious" command leaves **two** variables
for one endpoint, and the resolution order between them is not something to guess at.

### M3 — Auxiliary tasks can bypass the proxy

**CONFIRMED (doc)** `configuration.md:1210, 1738, 1978` — every auxiliary task
(`.env` compression, vision, title generation, approval, review, MoA, curator, MCP routing)
defaults to `provider: auto` = main model, so it follows the proxy. But any task with its own
`base_url` goes direct. `auxiliary.compression.base_url` is the classic one.

Not audited on this box. If a task bypasses the proxy, its traffic (and its key) goes elsewhere
with no error.

### M4 — `model.context_length: 300000` is a pin

**CONFIRMED (doc)** `providers.md:1310-1320` — an explicit `context_length` beats provider
metadata and is **dropped automatically when you switch model, provider, or base URL**.

If the change involves touching `base_url` (even to the same value via a different route), the pin
can vanish and compression thresholds shift. Keep `base_url` byte-identical.

### M5 — Secret redaction will fight your verification

**CONFIRMED (doc)** `cli-commands.md:1411` — `hermes config get` masks credential-shaped values
(`sk-o...7890`); `--raw` prints the real value. **CONFIRMED (local)** — `config get model --json`
already returns `"api_key": "sk-a...ummy"`.

So you cannot verify the key value with `config get` alone. Use `--raw`, or read `.env` directly.

---

## LOW

### L1 — `HERMES_HOME` is launch-only

**CONFIRMED (source)** `hermes_cli/config.py:128-136` — `HERMES_HOME` is on the env-writer
denylist. Setting it in `.env` does nothing; it must be in the service unit or shell. The gateway
unit already sets `Environment="HERMES_HOME=/root/.hermes"`
(**CONFIRMED local** `/root/.config/systemd/user/hermes-gateway.service`).

### L2 — Windows paths differ

**CONFIRMED (doc)** — `%LOCALAPPDATA%\hermes\config.yaml`. Untested here. Any script using
`~/.hermes` will silently target the wrong place on Windows.

### L3 — `hermes doctor` warnings are noisy

**CONFIRMED (local)** — 5 pre-existing warnings (4 × not-logged-in, 1 × legacy providers). A
change that adds a 6th is easy to miss. Diff against a baseline, do not eyeball.

---

## What must not be touched

| Thing                                               | Why                                                     |
| --------------------------------------------------- | ------------------------------------------------------- |
| `/root/.hermes/state.db` (2.2 GB)                   | agent memory + history; unrelated to routing            |
| `/root/.hermes/sessions/`, `cron/`, `kanban.db`     | live scheduled work; a second writer corrupts state     |
| `/root/.hermes/auth.json` wholesale                 | holds OAuth logins for Nous/Anthropic/OpenAI/NVIDIA/xAI |
| `/root/.config/systemd/user/hermes-gateway.service` | restarting the gateway drops live sessions              |
| `/root/.hermes/config.toml`                         | inert, but not yours                                    |
| The 8 non-default profiles                          | separate agents with separate owners                    |
| `atlas-proxy` on :8788                              | the thing being pointed at                              |
| `~/.hermes/backups/`, `state-snapshots/`            | Hermes prunes these itself                              |

## What must not be assumed

1. That a Hermes-specific `*_BASE_URL` env var exists. **It does not.**
2. That `OPENAI_API_BASE` works. **It does not.**
3. That `config.toml` does anything. **It does not.**
4. That the proxy validates the key. **It does not appear to.**
5. That `providers:` dict form is safe on this box. **Documented, unexercised here.**
6. That one edit covers all profiles. **It covers 5 of 9, or 1 of 9, depending on the file.**
