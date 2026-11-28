# Backup and rollback: Hermes

## What must be backed up

| File                        | Why                                                      | Size on this box |
| --------------------------- | -------------------------------------------------------- | ---------------- |
| `/root/.hermes/config.yaml` | the routing config                                       | 9.2 KB           |
| `/root/.hermes/.env`        | the key                                                  | 24 KB, 208 lines |
| `/root/.hermes/auth.json`   | credential pool state (a bad key marks rows `exhausted`) | 3.5 KB           |

That is the whole blast radius for a routing change. `state.db` (2.2 GB), `sessions/`, `cron/`,
`kanban.db` are **not** touched by a config edit and must not be copied around.

## Backup

### Option A — Hermes' own (preferred)

**CONFIRMED (doc)** `website/docs/reference/cli-commands.md:1141-1162`:

```bash
hermes backup --quick          # config.yaml, state.db, .env, auth, cron jobs
hermes backup                  # full zip, excludes the code checkout
```

`--quick` is the right size for this change. SQLite is copied via `backup()` so it is WAL-safe
while Hermes runs. Exit `0` only when every selected file landed.

### Option B — manual, minimal, sufficient

```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p /root/atlas-backups/hermes-$TS
cp -a /root/.hermes/config.yaml /root/.hermes/.env /root/.hermes/auth.json \
      /root/atlas-backups/hermes-$TS/
```

Outside `~/.hermes` on purpose — Hermes prunes its own `backups/` and `state-snapshots/`.

### Option C — Hermes already does it for you

**CONFIRMED (doc)** `website/docs/user-guide/configuration.md:257` — point-in-time copies of
`config.yaml` go to `~/.hermes/backups/config/config.yaml.<reason>.<timestamp>` on every
successful parse, before `setup`/`migrate` rewrites, and on parse failure. Newest five per reason
are kept.

**CONFIRMED (local)** — that directory exists and is populated
(`/root/.hermes/backups/config/`).

⚠ This covers `config.yaml` only — **not `.env`**. The key change has no automatic undo.

## Rollback

### Key change (the actual plan)

```bash
# one line, exact
sed -i 's|^HERMES_CUSTOM_127_0_0_1_8788_API_KEY=.*|HERMES_CUSTOM_127_0_0_1_8788_API_KEY=sk-atlas-dummy|' \
  /root/.hermes/.env
```

Or restore the whole file from the backup taken above.

### Config change

```bash
cp /root/atlas-backups/hermes-<TS>/config.yaml /root/.hermes/config.yaml
```

or, for a single key:

```bash
hermes config unset model.base_url      # reverts to built-in default
hermes config set model.provider <old>  # e.g. nous / openrouter
```

### Clear a poisoned credential pool

**CONFIRMED (local)** — a wrong key produces:

```
custom:local-(127.0.0.1:8788)  #1 model_config  auth failed (401)  ←
last_status: exhausted, failure_reason: auth
```

**CONFIRMED (doc)** — `hermes auth reset` "Clear exhaustion status for a provider's credentials
(all, or one target)":

```bash
hermes auth reset custom:local-(127.0.0.1:8788)
hermes auth list        # verify the row is no longer exhausted
```

If the row is beyond reset, `hermes auth remove <index|id|label>` drops it; it is rebuilt from
config on the next turn.

## What NOT to restore

- **`~/.hermes/config.toml`** — inert decoy. Restoring it changes nothing.
- **`state.db` / `sessions/`** — unrelated to routing; restoring them would roll back the agent's
  memory and history for no benefit.
- **`auth.json` wholesale** — it holds OAuth logins for other providers. Restore only if you
  actually broke the pool, and prefer `hermes auth reset` first.

## Verification after rollback

```bash
hermes config get model --json     # base_url + key shape back to the old values
hermes status                      # Provider: custom
hermes doctor                      # no new warnings vs. the pre-change baseline
```

Compare against the baseline captured in `testing.md` — that is why you capture it first.

## Risk of the backup itself

Low. `hermes backup` reads a live 2.2 GB `state.db` (WAL-safe) and writes a zip outside the home.
The only real hazard is **disk space** — check `df -h /root` before a full (non-`--quick`) backup.
